#!/usr/bin/env python3
"""Dewy 零写盘 SD 卡与供电健康快照脚本。

设计目标：
- 只读采集块设备写入量（/proc/diskstats）、zram 写回（/sys/block/zram0/bd_stat）、
  欠压/节流（vcgencmd）、内核 I/O 报错（dmesg）、进程净写入排行（/proc/*/io）
  及近 24 小时 UPS 电压/电流统计（SQLite 只读查询）。
- 全程不对 SD 卡产生写入：单行紧凑汇总输出到 stdout（由 systemd-journald 记入
  /run/log/journal tmpfs），跨次增量对比状态仅存在 /run（tmpfs）内。
- 发现异常阈值（欠压/节流、dmesg 块/MMC 错误、UPS 低压 <3.5V、日均写入 >2 GiB、
  zram 写回 >100 MiB/天）时以 WARNING 级别输出，便于 `journalctl -p warning` 检索。
"""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

DEFAULT_BLOCK_DEV = os.environ.get("DEWY_SD_BLOCK_DEV", "mmcblk0").strip() or "mmcblk0"
DEFAULT_STATE_FILE = os.environ.get("DEWY_SD_HEALTH_STATE", "/run/dewy-sd-health.state")
DEFAULT_DB_PATH = os.environ.get(
    "DEWY_DB_FILE",
    str(Path(__file__).resolve().parent.parent / "data" / "plant_history.db"),
)
DEFAULT_UPS_NODE = os.environ.get("DEWY_UPS_NODE", "main").strip() or "main"

# 告警阈值（可通过环境变量覆盖）
WARN_WRITE_MIB_PER_DAY = float(os.environ.get("DEWY_SD_WARN_MIB_DAY", "2048"))
WARN_ZRAM_WB_MIB_PER_DAY = float(os.environ.get("DEWY_ZRAM_WARN_MIB_DAY", "100"))
WARN_UPS_LOW_VOLT = float(os.environ.get("DEWY_UPS_LOW_VOLT", "3.5"))

DMESG_ERR_RE = re.compile(
    r"i/o error|blk_update_request|mmc\d+:.*(?:error|timeout|crc)|ext4-fs error|under.?volt|throttl|out of memory|killed process",
    re.IGNORECASE,
)


def _read_text(path: str) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _run_cmd(cmd: list[str], timeout: float = 5.0) -> str | None:
    try:
        res = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout,
            check=False,
        )
        return res.stdout.strip() if res.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def read_diskstats(block_dev: str = DEFAULT_BLOCK_DEV, path: str = "/proc/diskstats") -> dict | None:
    """读取指定块设备的累计读写统计（每扇区 512 字节）。"""
    text = _read_text(path)
    if not text:
        return None
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 14 and parts[2] == block_dev:
            try:
                return {
                    "dev": block_dev,
                    "rd_ios": int(parts[3]),
                    "rd_sec": int(parts[5]),
                    "wr_ios": int(parts[7]),
                    "wr_sec": int(parts[9]),
                    "wr_ms": int(parts[10]),
                }
            except ValueError:
                return None
    return None


def read_zram_stats(zram_dir: str = "/sys/block/zram0") -> dict | None:
    """读取 zram0 写回块设备页数（4 KiB/页）与内存压缩状态。"""
    bd_raw = _read_text(os.path.join(zram_dir, "bd_stat"))
    mm_raw = _read_text(os.path.join(zram_dir, "mm_stat"))
    if bd_raw is None and mm_raw is None:
        return None
    out: dict[str, int] = {}
    if bd_raw:
        parts = bd_raw.split()
        if len(parts) >= 3:
            try:
                out["bd_count_pages"] = int(parts[0])
                out["bd_reads_pages"] = int(parts[1])
                out["bd_writes_pages"] = int(parts[2])
            except ValueError:
                pass
    if mm_raw:
        parts = mm_raw.split()
        if len(parts) >= 3:
            try:
                out["orig_bytes"] = int(parts[0])
                out["compr_bytes"] = int(parts[1])
                out["mem_used_bytes"] = int(parts[2])
            except ValueError:
                pass
    return out or None


def read_vcgencmd() -> dict:
    """读取树莓派固件欠压/节流标志、核心电压与 SoC 温度；非树莓派返回空字段。"""
    info: dict[str, str | None] = {"throttled": None, "volt": None, "temp": None}
    vc = shutil.which("vcgencmd")
    if vc:
        thr = _run_cmd([vc, "get_throttled"])
        if thr and "=" in thr:
            info["throttled"] = thr.split("=", 1)[1].strip()
        v = _run_cmd([vc, "measure_volts", "core"])
        if v and "=" in v:
            info["volt"] = v.split("=", 1)[1].strip()
        t = _run_cmd([vc, "measure_temp"])
        if t and "=" in t:
            info["temp"] = t.split("=", 1)[1].strip()
    if info["throttled"] is None:
        sys_thr = _read_text("/sys/devices/platform/soc/soc:firmware/get_throttled")
        if sys_thr:
            info["throttled"] = f"0x{sys_thr}" if not sys_thr.startswith("0x") else sys_thr
    if info["temp"] is None:
        raw_t = _read_text("/sys/class/thermal/thermal_zone0/temp")
        if raw_t and raw_t.isdigit():
            info["temp"] = f"{int(raw_t) / 1000.0:.1f}C"
    return info


def count_dmesg_errors() -> int | None:
    """统计内核环形缓冲区中的 MMC / 块设备 I/O / ext4 / 欠压 / OOM 关键错误数。"""
    dmesg_bin = shutil.which("dmesg")
    if not dmesg_bin:
        return None
    out = _run_cmd([dmesg_bin], timeout=5.0)
    if out is None:
        return None
    return sum(1 for line in out.splitlines() if DMESG_ERR_RE.search(line))


def read_top_writers(limit: int = 3, proc_root: str = "/proc") -> list[tuple[str, float]]:
    """按进程净磁盘写入（write_bytes - cancelled_write_bytes）汇总 Top N（MiB）。"""
    totals: dict[str, int] = {}
    for io_path in glob.glob(os.path.join(proc_root, "[0-9]*", "io")):
        pid_dir = os.path.dirname(io_path)
        try:
            kv: dict[str, int] = {}
            with open(io_path, "r", encoding="utf-8") as f:
                for line in f:
                    if ":" not in line:
                        continue
                    k, v = line.split(":", 1)
                    kv[k.strip()] = int(v.strip())
            net = max(0, kv.get("write_bytes", 0) - kv.get("cancelled_write_bytes", 0))
            if net <= 0:
                continue
            comm = Path(pid_dir, "comm").read_text(encoding="utf-8", errors="replace").strip() or "?"
            totals[comm] = totals.get(comm, 0) + net
        except (OSError, ValueError):
            continue
    ranked = sorted(totals.items(), key=lambda x: x[1], reverse=True)[:limit]
    return [(comm, round(b / 1048576.0, 1)) for comm, b in ranked]


def read_ups_24h(db_path: str = DEFAULT_DB_PATH, node_id: str = DEFAULT_UPS_NODE) -> dict | None:
    """只读查询近 24 小时 UPS 电压/电流统计（immutable=1 零写盘、不创建 root 属主 -shm/-wal）。"""
    if not db_path or not os.path.exists(db_path):
        return None
    uri = f"file:{quote(os.path.abspath(db_path), safe='/')}?mode=ro&immutable=1"
    for attempt in range(2):
        conn = None
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=3.0)
            conn.execute("PRAGMA query_only = ON")
            conn.execute("PRAGMA temp_store = MEMORY")
            row = conn.execute(
                """
                SELECT COUNT(*),
                       MIN(voltage), AVG(voltage),
                       MIN(current),
                       SUM(CASE WHEN voltage < ? AND voltage > 0 THEN 1 ELSE 0 END)
                FROM node_data
                WHERE node_id = ?
                  AND voltage IS NOT NULL
                  AND timestamp >= datetime('now', '-24 hours')
                """,
                (WARN_UPS_LOW_VOLT, node_id),
            ).fetchone()
            if not row or not row[0]:
                return {"n": 0}
            return {
                "n": int(row[0]),
                "vmin": round(float(row[1]), 2) if row[1] is not None else None,
                "vavg": round(float(row[2]), 2) if row[2] is not None else None,
                "imin": round(float(row[3]), 0) if row[3] is not None else None,
                "lowv": int(row[4] or 0),
            }
        except sqlite3.Error:
            if attempt == 0:
                time.sleep(0.3)
                continue
            return None
        finally:
            if conn is not None:
                conn.close()
    return None


def _is_tmpfs_path(path: str) -> bool:
    """确认状态文件所在目录位于 tmpfs/ramfs，避免意外落盘到 SD 卡。"""
    try:
        parent = os.path.dirname(os.path.abspath(path)) or "/"
        res = subprocess.run(
            ["stat", "-f", "-c", "%T", parent],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0,
            check=False,
        )
        if res.returncode == 0:
            fstype = res.stdout.strip().lower()
            return fstype in ("tmpfs", "ramfs")
    except (OSError, subprocess.SubprocessError):
        pass
    # 无 stat -f（如 macOS 测试环境）时仅允许 /run 或测试显式临时路径
    return os.path.abspath(path).startswith("/run/")


def load_prev_state(state_file: str) -> dict | None:
    try:
        data = json.loads(Path(state_file).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def save_state_if_tmpfs(state_file: str, state: dict, allow_any_fs: bool = False) -> bool:
    if not state_file:
        return False
    if not allow_any_fs and not _is_tmpfs_path(state_file):
        return False
    try:
        tmp = f"{state_file}.tmp.{os.getpid()}"
        Path(tmp).write_text(json.dumps(state, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, state_file)
        return True
    except OSError:
        return False


def _read_boot_id() -> str:
    return _read_text("/proc/sys/kernel/random/boot_id") or ""


def collect_snapshot(
    block_dev: str = DEFAULT_BLOCK_DEV,
    db_path: str = DEFAULT_DB_PATH,
    ups_node: str = DEFAULT_UPS_NODE,
    state_file: str = DEFAULT_STATE_FILE,
    allow_any_state_fs: bool = False,
) -> tuple[str, list[str]]:
    """采集一次快照，返回 (单行摘要字符串, 触发的告警标签列表)。"""
    now_ts = time.time()
    boot_id = _read_boot_id()
    disk = read_diskstats(block_dev=block_dev)
    zram = read_zram_stats()
    vc = read_vcgencmd()
    dmesg_err = count_dmesg_errors()
    top = read_top_writers(limit=3)
    ups = read_ups_24h(db_path=db_path, node_id=ups_node)

    prev = load_prev_state(state_file) if state_file else None
    same_boot = bool(prev and prev.get("boot_id") == boot_id and now_ts > float(prev.get("ts", 0)))

    warnings: list[str] = []
    fields: list[str] = []

    if disk:
        wr_mib = disk["wr_sec"] / 2048.0
        fields.append(f"dev={disk['dev']}")
        fields.append(f"wr_mib={wr_mib:.1f}")
        fields.append(f"wr_ios={disk['wr_ios']}")
        if same_boot and isinstance(prev.get("wr_sec"), int) and disk["wr_sec"] >= prev["wr_sec"]:
            dt_sec = now_ts - float(prev["ts"])
            if dt_sec >= 60.0:
                d_mib = (disk["wr_sec"] - prev["wr_sec"]) / 2048.0
                rate_day = d_mib * (86400.0 / dt_sec)
                fields.append(f"delta_mib={d_mib:.1f}")
                fields.append(f"rate_mib_day={rate_day:.1f}")
                if rate_day > WARN_WRITE_MIB_PER_DAY:
                    warnings.append(f"HIGH_WRITE({rate_day:.0f}MiB/d)")
    else:
        fields.append(f"dev={block_dev}:missing")

    if zram and "bd_writes_pages" in zram:
        bd_mib = (zram["bd_writes_pages"] * 4096) / 1048576.0
        fields.append(f"zram_bd_mib={bd_mib:.1f}")
        if same_boot and isinstance(prev.get("bd_writes_pages"), int) and zram["bd_writes_pages"] >= prev["bd_writes_pages"]:
            dt_sec = now_ts - float(prev["ts"])
            if dt_sec >= 60.0:
                d_bd_mib = ((zram["bd_writes_pages"] - prev["bd_writes_pages"]) * 4096) / 1048576.0
                bd_rate_day = d_bd_mib * (86400.0 / dt_sec)
                if bd_rate_day > WARN_ZRAM_WB_MIB_PER_DAY:
                    warnings.append(f"ZRAM_WB({bd_rate_day:.0f}MiB/d)")

    thr = vc.get("throttled")
    if thr is not None:
        fields.append(f"throttled={thr}")
        try:
            if int(thr, 16) != 0:
                warnings.append(f"THROTTLED({thr})")
        except ValueError:
            pass
    if vc.get("volt"):
        fields.append(f"volt={vc['volt']}")
    if vc.get("temp"):
        fields.append(f"temp={vc['temp']}")

    if dmesg_err is not None:
        fields.append(f"dmesg_err={dmesg_err}")
        if dmesg_err > 0:
            warnings.append(f"DMESG_IO({dmesg_err})")

    if ups and ups.get("n", 0) > 0:
        fields.append(
            f"ups24h=n:{ups['n']},vmin:{ups['vmin']}V,vavg:{ups['vavg']}V,"
            f"imin:{int(ups['imin'])}mA,lowv:{ups['lowv']}"
        )
        if ups["lowv"] > 0:
            warnings.append(f"UPS_LOWV({ups['lowv']},min={ups['vmin']}V)")
    else:
        fields.append("ups24h=none")

    if top:
        fields.append("top_wr=" + ",".join(f"{name}:{mb:.1f}M" for name, mb in top))

    if warnings:
        fields.append("WARN=" + ";".join(warnings))
    else:
        fields.append("status=OK")

    # 仅在 tmpfs 路径下保存本次计数供下次计算 24h 增量
    new_state = {
        "ts": now_ts,
        "boot_id": boot_id,
        "wr_sec": disk["wr_sec"] if disk else None,
        "bd_writes_pages": zram.get("bd_writes_pages") if zram else None,
        "at": datetime.now().isoformat(timespec="seconds"),
    }
    save_state_if_tmpfs(state_file, new_state, allow_any_fs=allow_any_state_fs)

    return " ".join(fields), warnings


def main() -> int:
    line, warnings = collect_snapshot()
    # systemd SyslogLevelPrefix=true 识别 <4> (WARNING) / <6> (INFO)
    prefix = "<4>" if warnings else "<6>"
    if os.environ.get("JOURNAL_STREAM"):
        sys.stdout.write(f"{prefix}{line}\n")
    else:
        sys.stdout.write(f"{line}\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
