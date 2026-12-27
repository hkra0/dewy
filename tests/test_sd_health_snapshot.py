"""测试 scripts/sd_health_snapshot.py 零写盘健康快照采集与阈值告警逻辑。"""

import importlib.util
import json
import os
import pathlib
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load_snapshot_module():
    spec = importlib.util.spec_from_file_location(
        "tests._sd_health_snapshot",
        REPO_ROOT / "scripts" / "sd_health_snapshot.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sd_health = _load_snapshot_module()


class SdHealthSnapshotTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "plant_history.db")
        self.state_path = os.path.join(self.tmpdir.name, "state.json")
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            """
            CREATE TABLE node_data (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                node_id TEXT NOT NULL,
                voltage REAL,
                current REAL
            )
            """
        )
        conn.execute(
            "INSERT INTO node_data (timestamp, node_id, voltage, current) VALUES (datetime('now', '-1 hour'), 'main', 3.92, 110.0)"
        )
        conn.execute(
            "INSERT INTO node_data (timestamp, node_id, voltage, current) VALUES (datetime('now', '-30 minutes'), 'main', 3.88, -80.0)"
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_read_diskstats_parses_mmcblk0(self):
        ds = os.path.join(self.tmpdir.name, "diskstats")
        with open(ds, "w", encoding="utf-8") as f:
            f.write(" 179       0 mmcblk0 100 0 200 10 500 0 4096 250 0 100 260 0 0 0 0\n")
        res = sd_health.read_diskstats("mmcblk0", path=ds)
        self.assertIsNotNone(res)
        self.assertEqual(res["wr_ios"], 500)
        self.assertEqual(res["wr_sec"], 4096)

    def test_collect_snapshot_healthy_and_delta_rate(self):
        # 写入同一次 boot 的前序快照（12 小时前，wr_sec=2048）
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({"ts": 1000.0, "boot_id": "boot-1", "wr_sec": 2048, "bd_writes_pages": 0}, f)

        fake_disk = {"dev": "mmcblk0", "rd_ios": 10, "rd_sec": 20, "wr_ios": 600, "wr_sec": 2048 + 204800, "wr_ms": 50}
        fake_zram = {"bd_count_pages": 0, "bd_reads_pages": 0, "bd_writes_pages": 0}
        fake_vc = {"throttled": "0x0", "volt": "1.2563V", "temp": "31.0'C"}

        with (
            patch.object(sd_health, "read_diskstats", return_value=fake_disk),
            patch.object(sd_health, "read_zram_stats", return_value=fake_zram),
            patch.object(sd_health, "read_vcgencmd", return_value=fake_vc),
            patch.object(sd_health, "count_dmesg_errors", return_value=0),
            patch.object(sd_health, "read_top_writers", return_value=[("python3", 1.2)]),
            patch.object(sd_health, "_read_boot_id", return_value="boot-1"),
            patch.object(sd_health.time, "time", return_value=1000.0 + 43200.0),
        ):
            line, warnings = sd_health.collect_snapshot(
                block_dev="mmcblk0",
                db_path=self.db_path,
                ups_node="main",
                state_file=self.state_path,
                allow_any_state_fs=True,
            )

        self.assertEqual(warnings, [])
        self.assertIn("status=OK", line)
        self.assertIn("delta_mib=100.0", line)
        self.assertIn("rate_mib_day=200.0", line)
        self.assertIn("ups24h=n:2,vmin:3.88V,vavg:3.9V,imin:-80mA,lowv:0", line)
        self.assertIn("top_wr=python3:1.2M", line)

    def test_collect_snapshot_triggers_warnings_on_anomalies(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO node_data (timestamp, node_id, voltage, current) VALUES (datetime('now', '-10 minutes'), 'main', 3.18, -190.0)"
        )
        conn.commit()
        conn.close()

        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({"ts": 1000.0, "boot_id": "boot-2", "wr_sec": 0, "bd_writes_pages": 0}, f)

        # 1 小时写 200 MiB -> 4800 MiB/天 (>2048); zram 写回 20 MiB/h -> 480 MiB/天 (>100)
        fake_disk = {"dev": "mmcblk0", "rd_ios": 10, "rd_sec": 20, "wr_ios": 900, "wr_sec": 200 * 2048, "wr_ms": 50}
        fake_zram = {"bd_count_pages": 0, "bd_reads_pages": 0, "bd_writes_pages": 20 * 256}
        fake_vc = {"throttled": "0x50000", "volt": "1.2000V", "temp": "55.0'C"}

        with (
            patch.object(sd_health, "read_diskstats", return_value=fake_disk),
            patch.object(sd_health, "read_zram_stats", return_value=fake_zram),
            patch.object(sd_health, "read_vcgencmd", return_value=fake_vc),
            patch.object(sd_health, "count_dmesg_errors", return_value=3),
            patch.object(sd_health, "read_top_writers", return_value=[]),
            patch.object(sd_health, "_read_boot_id", return_value="boot-2"),
            patch.object(sd_health.time, "time", return_value=1000.0 + 3600.0),
        ):
            line, warnings = sd_health.collect_snapshot(
                block_dev="mmcblk0",
                db_path=self.db_path,
                ups_node="main",
                state_file=self.state_path,
                allow_any_state_fs=True,
            )

        joined = " ".join(warnings)
        self.assertIn("HIGH_WRITE", joined)
        self.assertIn("ZRAM_WB", joined)
        self.assertIn("THROTTLED(0x50000)", joined)
        self.assertIn("DMESG_IO(3)", joined)
        self.assertIn("UPS_LOWV(1,min=3.18V)", joined)
        self.assertIn("WARN=", line)
        self.assertNotIn("status=OK", line)

    def test_save_state_skips_non_tmpfs_by_default(self):
        with patch.object(sd_health, "_is_tmpfs_path", return_value=False):
            ok = sd_health.save_state_if_tmpfs(self.state_path, {"ts": 1})
        self.assertFalse(ok)
        self.assertFalse(os.path.exists(self.state_path))

    def test_read_ups_24h_wal_creates_no_sidecar_files(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.commit()
        conn.close()
        self.assertFalse(os.path.exists(self.db_path + "-shm"))
        self.assertFalse(os.path.exists(self.db_path + "-wal"))

        ups = sd_health.read_ups_24h(db_path=self.db_path, node_id="main")
        self.assertIsNotNone(ups)
        self.assertEqual(ups["n"], 2)
        self.assertFalse(os.path.exists(self.db_path + "-shm"))
        self.assertFalse(os.path.exists(self.db_path + "-wal"))


if __name__ == "__main__":
    unittest.main()
