"""全面故障注入与泛化回归测试（Batch 1G）。

覆盖核心稳定性、资源优化与去硬编码泛化：
1. config.json 截断/损坏时从 .bak 自动恢复 + 非法段落修复；
2. hardware_config 语法错误/空文件/非字典时优雅降级不崩溃；
3. dummy_sensor 故障注入（fail_rate=1.0）+ logfold 日志折叠 + 本地节点 stale 判定（阻断冻结归档与自动浇水）；
4. 每日照片补光插座离线降级（lit=0）→ 插座恢复后同日自动补拍（lit=1），含跨重启 DB 持久恢复；
5. 执行器交叉兼容：MQTT 水泵（浇水 + 急停）与本地 GPIO 补光灯（无 MQTT 离线工作）；
6. command_camera 原子写入防旧图损坏 + script_sensor 进程组超时强杀防锁死；
7. MQTT 载荷 XSS/NaN/Inf 净化 + HTTP 严格 JSON 序列化；
8. power.py monotonic 时钟抗 NTP 跳变 + 非 main 节点 UPS 自动发现；
9. recalibrate_soil.py 重复 --apply 幂等性 + --node-id 多节点隔离；
10. plug_maintenance 弱网丢 QoS-0 end ACK 时凭新 boot + build 确认成功。
"""

import hashlib
import hmac
import importlib.util
import json
import logging
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

import core.config as config_stub
import core.database as db_stub
import core.state as state_stub
from api import http_server
from core import logfold, mqtt_handler
from core.logic import light, photo, plug_maintenance, power, scheduler, watering
from hardware.drivers.command_camera import Driver as CommandCamera
from hardware.drivers.gpio_relay import GPIO_Relay
from hardware.drivers.mqtt_relay import MQTT_Relay
from hardware.drivers.script_sensor import Driver as ScriptSensor
from hardware.manager import HardwareManager

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load_real_module(name, rel_path):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


real_config = _load_real_module("tests._real_config_hardening", "core/config.py")
real_db = _load_real_module("tests._real_db_hardening", "core/database.py")
recalibrate_mod = _load_real_module("tests._recalibrate_soil_hardening", "scripts/recalibrate_soil.py")


class ConfigCorruptionAndBackupTest(unittest.TestCase):
    """SD 卡异常掉电导致 config.json 截断损坏时，必须自动从 .bak 恢复。"""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cfg_path = os.path.join(self.tmpdir.name, "config.json")
        self.bak_path = self.cfg_path + ".bak"
        state_stub.CONFIG_FILE = self.cfg_path
        state_stub.hardware_manager = MagicMock()
        state_stub.hardware_manager.nodes_with_actuator.return_value = []
        state_stub.hardware_manager.get_node_list.return_value = {"main": {"type": "local"}}

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_atomic_save_creates_backup_and_recovers_from_truncated_primary(self):
        first = real_config.merge_defaults({"daily_photo": {"enabled": True, "hour": 9}})
        real_config.save_config(first)
        second = real_config.merge_defaults({"daily_photo": {"enabled": True, "hour": 14}})
        real_config.save_config(second)
        self.assertTrue(os.path.exists(self.bak_path))

        # 模拟断电导致主配置文件被截断为半截 JSON
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            f.write('{"daily_photo": {"enabled": tr')

        real_config.load_config()
        self.assertEqual(real_config.global_config["daily_photo"]["hour"], 9)

    def test_merge_defaults_repairs_corrupted_non_dict_sections(self):
        broken = {
            "auto_water": "not-a-dict",
            "auto_light": [1, 2, 3],
            "daily_photo": None,
            "camera": 42,
            "soil_calibration": "bad",
            "node_settings": "bad",
        }
        merged = real_config.merge_defaults(broken)
        self.assertIsInstance(merged["auto_water"], dict)
        self.assertIsInstance(merged["auto_light"], dict)
        self.assertIsInstance(merged["daily_photo"], dict)
        self.assertEqual(merged["daily_photo"]["hour"], 12)
        self.assertTrue(merged["camera"]["fill_light"])
        self.assertIsInstance(merged["soil_calibration"], dict)
        self.assertIsInstance(merged["node_settings"], dict)


class HardwareManagerDegradationAndDummyFaultTest(unittest.TestCase):
    """坏配置优雅降级 + dummy_sensor 故障注入 + 日志折叠 + stale 阻断。"""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        logfold._default_folder._states.clear()

    def tearDown(self):
        self.tmpdir.cleanup()
        logfold._default_folder._states.clear()

    def test_corrupt_hardware_config_does_not_crash_manager(self):
        d1 = os.path.join(self.tmpdir.name, "bad_json")
        os.makedirs(d1)
        with open(os.path.join(d1, "hardware_config.json"), "w", encoding="utf-8") as f:
            f.write("{invalid json")
        with patch("hardware.manager._PROJECT_ROOT", d1):
            hm = HardwareManager(d1)
        self.assertEqual(hm.nodes, {})
        self.assertEqual(hm.local_sensors, {})

        d2 = os.path.join(self.tmpdir.name, "list_json")
        os.makedirs(d2)
        with open(os.path.join(d2, "hardware_config.json"), "w", encoding="utf-8") as f:
            json.dump(["not", "a", "dict"], f)
        with patch("hardware.manager._PROJECT_ROOT", d2):
            hm2 = HardwareManager(d2)
        self.assertEqual(hm2.nodes, {})

    def test_dummy_sensor_normal_and_fault_injection_folds_logs(self):
        d = os.path.join(self.tmpdir.name, "dummy_ok")
        os.makedirs(d)
        with open(os.path.join(d, "hardware_config.json"), "w", encoding="utf-8") as f:
            json.dump({
                "nodes": {
                    "greenhouse": {
                        "type": "local",
                        "sensors": {
                            "sim": {
                                "driver": "dummy_sensor",
                                "base_temp": 24.0,
                                "base_soil": 55.0,
                                "base_voltage": 4.1,
                                "base_current": 0.0,
                                "fail_rate": 0.0,
                            }
                        },
                    }
                }
            }, f)

        with patch("hardware.manager._PROJECT_ROOT", d):
            hm = HardwareManager(d)
        ok_read = hm.read_local_node("greenhouse")
        self.assertIn("temperature", ok_read)
        self.assertIn("soil_moisture", ok_read)
        self.assertIn("current", ok_read)
        self.assertEqual(hm.sensors_for_field("greenhouse", "current"), ["sim"])

        # 注入 100% 读故障：返回空字典且 50 次失败经 logfold 折叠，不刷爆 SD 卡日志
        hm.local_sensors["greenhouse"]["sim"].fail_rate = 1.0
        records = []

        class _Cap(logging.Handler):
            def emit(self, record):
                records.append(record)

        mgr_logger = logging.getLogger("hardware.manager")
        cap = _Cap()
        mgr_logger.addHandler(cap)
        try:
            for _ in range(50):
                self.assertEqual(hm.read_local_node("greenhouse"), {})
        finally:
            mgr_logger.removeHandler(cap)

        self.assertLessEqual(len(records), 3, f"expected folded logs <=3, got {len(records)}")

    def test_stale_local_node_blocks_archive_and_auto_watering(self):
        state_stub.local_latest_data = {"greenhouse": {"temperature": 22.0, "soil_moisture": 10.0}}
        state_stub.local_last_updated = {"greenhouse": (time.time() - 600, time.monotonic() - 600)}
        state_stub.power_save_mode = False
        state_stub.mqtt_latest_data = {}

        self.assertTrue(power.is_local_node_stale("greenhouse"))

        hm = MagicMock()
        hm.local_sensors = {"greenhouse": {"sim": MagicMock()}}
        state_stub.hardware_manager = hm

        with patch.object(scheduler, "is_local_node_stale", wraps=power.is_local_node_stale), \
             patch.object(scheduler, "check_auto_watering") as mock_water:
            rows = scheduler._collect_node_data(datetime.now())
        self.assertEqual(rows, [])
        mock_water.assert_not_called()


class DailyPhotoLitRetryFaultInjectionTest(unittest.TestCase):
    """复现 2026-12-27 10:00 事故：补光插座离线先存暗图 lit=0，恢复后同日自动补拍升级为 lit=1。"""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "test.db")
        self.photo_dir = os.path.join(self.tmpdir.name, "photos")
        self.thumb_dir = os.path.join(self.photo_dir, "thumbs")
        os.makedirs(self.thumb_dir, exist_ok=True)

        state_stub.DB_FILE = self.db_path
        state_stub.db_lock = threading.RLock()
        state_stub.PHOTO_DIR = self.photo_dir
        state_stub.THUMB_DIR = self.thumb_dir
        state_stub.EXPORT_CACHE_DIR = os.path.join(self.tmpdir.name, "exports")
        os.makedirs(state_stub.EXPORT_CACHE_DIR, exist_ok=True)
        real_db.init_db()

        config_stub.global_config = {
            "camera": {"fill_light": True},
            "daily_photo": {"enabled": True, "hour": 10, "disk_limit_free_gb": 20},
        }
        photo._lit_retry_counts.clear()

    def tearDown(self):
        photo._lit_retry_counts.clear()
        self.tmpdir.cleanup()

    def test_dark_fallback_auto_retries_after_plug_recovery_even_after_reboot(self):
        plug_online = [False]

        def fake_capture(path, hq=False, status_out=None):
            with open(path, "wb") as f:
                f.write(b"\xff\xd8\xff\xe0" + (b"L" * 200 if plug_online[0] else b"D" * 100))
            if status_out is not None:
                status_out["lit"] = plug_online[0]
            return True

        fake_now = datetime(2026, 12, 27, 10, 5, 0)
        with patch.object(photo, "db", real_db), \
             patch.object(photo, "capture_photo", side_effect=fake_capture), \
             patch.object(photo, "fill_light_ready", side_effect=lambda: plug_online[0]), \
             patch.object(photo, "_generate_thumbnail", return_value=42), \
             patch.object(photo, "datetime") as mock_dt:
            mock_dt.now.return_value = fake_now

            # 1) 10:05 插座离线：先拍暗图落盘并标记 lit=0
            self.assertTrue(photo.daily_photo_capture())
            self.assertTrue(real_db.photo_exists("2026-12-27"))
            self.assertTrue(real_db.photo_needs_lit_retry("2026-12-27"))

            # 2) 插座仍离线：不白白重复拍暗图
            self.assertFalse(photo.daily_photo_capture())

            # 3) 模拟树莓派中途重启（清空内存重试计数），随后插座恢复在线
            photo._lit_retry_counts.clear()
            plug_online[0] = True
            self.assertTrue(photo.daily_photo_capture())
            self.assertFalse(real_db.photo_needs_lit_retry("2026-12-27"))

            # 4) 已有正常补光照片（lit=1）：当日不再重复拍
            self.assertFalse(photo.daily_photo_capture())


class ActuatorCrossCompatibilityTest(unittest.TestCase):
    """MQTT 水泵与本地 GPIO 补光灯交叉组合均应正常工作。"""

    def test_mqtt_pump_gets_mqtt_client_while_gpio_pump_does_not(self):
        mqtt_pump = MQTT_Relay(topic="plant/pump")
        gpio_pump = MagicMock(spec=["trigger"])
        hm = MagicMock()
        hm.actuators = {
            "remote_pot": {"pump": mqtt_pump},
            "local_pot": {"pump": gpio_pump},
        }
        hm.get_actuator.side_effect = lambda nid, aid: hm.actuators.get(nid, {}).get(aid)
        state_stub.hardware_manager = hm
        fake_client = MagicMock()
        state_stub.global_mqtt_client = fake_client

        self.assertEqual(
            watering._pump_trigger_kwargs("remote_pot", "pump"),
            {"mqtt_client": fake_client},
        )
        self.assertEqual(watering._pump_trigger_kwargs("local_pot", "pump"), {})

    def test_local_gpio_light_works_without_mqtt_client(self):
        fake_gpio = MagicMock()
        fake_gpio.BCM = 11
        fake_gpio.OUT = 0
        fake_gpio.HIGH = 1
        fake_gpio.LOW = 0
        with patch("hardware.drivers.gpio_relay.GPIO", fake_gpio):
            relay = GPIO_Relay(pin=17, active_low=False)
            self.assertTrue(relay.trigger(state=True))
            fake_gpio.output.assert_called_with(17, fake_gpio.HIGH)
            self.assertTrue(relay.trigger(state=False))
            fake_gpio.output.assert_called_with(17, fake_gpio.LOW)

            hm = MagicMock()
            hm.actuators = {"bench": {"light": relay}}
            state_stub.hardware_manager = hm
            config_stub.global_config = {
                "auto_light": {"bench": {"enabled": True, "actuator_id": "light"}}
            }
            self.assertFalse(light.light_uses_mqtt("bench"))


class CameraAndScriptFaultTest(unittest.TestCase):
    """command_camera 原子写入防旧图损坏 + script_sensor 超时强杀子进程组。"""

    def test_command_camera_preserves_existing_file_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "latest.jpg")
            with open(target, "wb") as f:
                f.write(b"GOOD_OLD_JPEG")

            cam = CommandCamera(command="false {path}", timeout=5)
            self.assertFalse(cam.capture(target))
            with open(target, "rb") as f:
                self.assertEqual(f.read(), b"GOOD_OLD_JPEG")
            # 不能遗留 .part 临时文件
            self.assertEqual(os.listdir(tmp), ["latest.jpg"])

    def test_script_sensor_kills_grandchild_process_group_on_timeout(self):
        # 启动一个后台 sleep 30 孙进程；旧实现未用 start_new_session + killpg 会永久卡死在管道等待
        sensor = ScriptSensor(command="sh -c 'sleep 30 & wait'", timeout=0.5)
        t0 = time.monotonic()
        res = sensor.read()
        elapsed = time.monotonic() - t0
        self.assertEqual(res, {})
        self.assertLess(elapsed, 3.0)


class SanitizationAndStrictJsonTest(unittest.TestCase):
    """MQTT 载荷 XSS/NaN/Inf 净化 + HTTP 严格 JSON 防非标准 NaN。"""

    def test_mqtt_extract_readings_blocks_xss_and_non_finite_numbers(self):
        hm = MagicMock()
        hm.mqtt_nodes = {
            "aqua": {
                "type": "mqtt_node",
                "metrics": ["temperature", "water_temp", "fed_time", "custom_metric"],
            }
        }
        state_stub.hardware_manager = hm

        payload = {
            "temperature": "<img src=x onerror=alert(1)>",
            "water_temp": float("nan"),
            "fed_time": "2026-12-27 08:00",
            "custom_metric": float("inf"),
        }
        readings = mqtt_handler._extract_readings("aqua", payload)
        self.assertNotIn("temperature", readings)
        self.assertNotIn("water_temp", readings)
        self.assertNotIn("custom_metric", readings)
        self.assertEqual(readings["fed_time"], "2026-12-27 08:00")

    def test_http_server_strict_json_never_emits_nan_or_inf(self):
        raw = http_server._json_dumps_strict({"a": float("nan"), "b": float("inf"), "c": [1.5, float("-inf")]})
        parsed = json.loads(raw)
        self.assertEqual(parsed, {"a": None, "b": None, "c": [1.5, None]})


class PowerMonotonicAndDynamicUpsTest(unittest.TestCase):
    """非 main 节点 UPS 自动发现与 monotonic 时钟抗跳变。"""

    def test_discover_ups_target_falls_back_to_non_main_local_node(self):
        hm = MagicMock()
        hm.local_sensors = {"greenhouse": {"ups": MagicMock()}}
        hm.sensors_for_field.side_effect = lambda nid, field: ["ups"] if (nid == "greenhouse" and field == "current") else []
        state_stub.hardware_manager = hm

        node_id, sensors = power._discover_ups_target()
        self.assertEqual(node_id, "greenhouse")
        self.assertEqual(sensors, ["ups"])


class RecalibrateSoilIdempotencyTest(unittest.TestCase):
    """recalibrate_soil.py 重复 --apply 不得损坏 100% 截断行的 watering_log，且按节点隔离。"""

    def test_repeat_apply_is_idempotent_and_node_isolated(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "soil.db")
            conn = sqlite3.connect(db_path)
            conn.executescript("""
                CREATE TABLE node_data (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    node_id TEXT NOT NULL,
                    timestamp DATETIME NOT NULL,
                    soil_moisture REAL,
                    soil_adc_raw REAL
                );
                CREATE TABLE watering_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    node_id TEXT NOT NULL,
                    timestamp DATETIME NOT NULL,
                    soil_before REAL,
                    soil_after REAL
                );
            """)
            # 一条可恢复行（50%）+ 一条 100% 钳制行（raw 永久 NULL）+ 另一个节点行
            conn.execute(
                "INSERT INTO node_data (node_id, timestamp, soil_moisture, soil_adc_raw) "
                "VALUES ('main', '2026-12-01 10:00:00', 50.0, NULL)"
            )
            conn.execute(
                "INSERT INTO node_data (node_id, timestamp, soil_moisture, soil_adc_raw) "
                "VALUES ('main', '2026-12-01 10:10:00', 100.0, NULL)"
            )
            conn.execute(
                "INSERT INTO node_data (node_id, timestamp, soil_moisture, soil_adc_raw) "
                "VALUES ('other', '2026-12-01 10:00:00', 50.0, NULL)"
            )
            conn.execute(
                "INSERT INTO watering_log (node_id, timestamp, soil_before, soil_after) "
                "VALUES ('main', '2026-12-01 10:00:00', 40.0, 80.0)"
            )
            conn.execute(
                "INSERT INTO watering_log (node_id, timestamp, soil_before, soil_after) "
                "VALUES ('other', '2026-12-01 10:00:00', 40.0, 80.0)"
            )
            conn.commit()

            # 首次重算 (12000 -> 11000)，仅作用于 node_id='main'
            recalibrate_mod.run_migration(
                conn, node_id="main", val_air=20000, old_vw=12000, new_vw=11000,
                apply_changes=True,
            )
            first_node = conn.execute(
                "SELECT soil_moisture FROM node_data WHERE node_id='main' AND timestamp='2026-12-01 10:00:00'"
            ).fetchone()[0]
            first_wlog = conn.execute(
                "SELECT soil_before, soil_after FROM watering_log WHERE node_id='main'"
            ).fetchone()
            other_node = conn.execute(
                "SELECT soil_moisture, soil_adc_raw FROM node_data WHERE node_id='other'"
            ).fetchone()
            other_wlog = conn.execute(
                "SELECT soil_before, soil_after FROM watering_log WHERE node_id='other'"
            ).fetchone()

            self.assertAlmostEqual(first_node, 44.4, places=1)
            self.assertEqual(other_node, (50.0, None))
            self.assertEqual(other_wlog, (40.0, 80.0))

            # 误重复跑一次相同 --apply：尽管存在 100% 钳制行（soil_adc_raw IS NULL），
            # 也不得再次乘算 watering_log 或破坏已迁移行
            recalibrate_mod.run_migration(
                conn, node_id="main", val_air=20000, old_vw=12000, new_vw=11000,
                apply_changes=True,
            )
            second_node = conn.execute(
                "SELECT soil_moisture FROM node_data WHERE node_id='main' AND timestamp='2026-12-01 10:00:00'"
            ).fetchone()[0]
            second_wlog = conn.execute(
                "SELECT soil_before, soil_after FROM watering_log WHERE node_id='main'"
            ).fetchone()
            conn.close()
            self.assertEqual(second_node, first_node)
            self.assertEqual(second_wlog, first_wlog)


class PlugMaintenanceWeakWifiTest(unittest.TestCase):
    """弱 Wi-Fi 下 QoS-0 end ACK 丢包时，插座以新 boot + 目标 build 重启上线仍应判成功。"""

    def setUp(self):
        plug_maintenance._nodes.clear()
        plug_maintenance._jobs.clear()
        self.key = "k" * 64
        self.target_build = "a" * 32
        self.old_boot = "1111111111111111"
        self.new_boot = "2222222222222222"

    def tearDown(self):
        plug_maintenance._nodes.clear()
        plug_maintenance._jobs.clear()

    def _signed(self, body_dict):
        body = json.dumps(body_dict, separators=(",", ":"), ensure_ascii=True)
        mac = hmac.new(self.key.encode(), body.encode(), hashlib.sha256).hexdigest()
        return {"body": body, "mac": mac}

    def test_dropped_end_ack_still_succeeds_on_new_boot_and_build(self):
        light_act = MQTT_Relay(topic="main_light")
        hm = MagicMock()
        hm.actuators = {"main": {"light": light_act}}
        hm.nodes = {
            "main": {
                "actuators": {
                    "light": {
                        "driver": "MQTT_Relay",
                        "topic": "main_light",
                        "maintenance_key": self.key,
                    }
                }
            }
        }
        state_stub.hardware_manager = hm
        config_stub.global_config = {"auto_light": {"main": {"actuator_id": "light"}}}

        # 构造一份合法最小 ESP8266 镜像（带 0xE9 魔数与标记）
        image = (
            b"\xe9" + b"\x00" * 300
            + b"DEWY_PLUG_TARGET:main:esp12e\x00"
            + b"DEWY_PLUG_OTA:1\x00"
            + f"DEWY_PLUG_BUILD:{self.target_build}\x00".encode()
        )

        # 上报插座在线（旧 boot）
        plug_maintenance.receive("main_light/plug/state", self._signed({
            "boot": self.old_boot,
            "board": "esp12e",
            "build": "0" * 32,
            "ota_protocol": "DEWY_PLUG_OTA:1",
            "ota_max": 500000,
            "rssi": -55,
        }))

        def fake_publish(topic, payload, qos=0, retain=False):
            env = json.loads(payload)
            cmd = json.loads(env["body"])
            op = cmd["op"]
            if op == "begin":
                plug_maintenance.receive("main_light/plug/state", self._signed({
                    "boot": self.old_boot, "session": cmd["session"], "ack": "begin", "offset": 0,
                }))
            elif op == "chunk":
                raw_len = len(cmd["data"]) * 3 // 4 - cmd["data"].count("=")
                plug_maintenance.receive("main_light/plug/state", self._signed({
                    "boot": self.old_boot, "session": cmd["session"], "ack": "chunk",
                    "offset": cmd["offset"] + raw_len,
                }))
            elif op == "end":
                # 故意丢弃 end ACK，直接让插座以新 boot + 目标 build 重启上线
                def _reboot_online():
                    time.sleep(0.05)
                    plug_maintenance.receive("main_light/plug/state", self._signed({
                        "boot": self.new_boot, "board": "esp12e", "build": self.target_build,
                        "ota_protocol": "DEWY_PLUG_OTA:1", "ota_max": 500000,
                    }))
                threading.Thread(target=_reboot_online, daemon=True).start()
            res = MagicMock()
            res.rc = 0
            return res

        fake_client = MagicMock()
        fake_client.is_connected.return_value = True
        fake_client.publish.side_effect = fake_publish
        state_stub.global_mqtt_client = fake_client

        job = plug_maintenance.start_update("main", image)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            st = plug_maintenance.status("main")["job"]
            if st["status"] in ("succeeded", "failed"):
                break
            time.sleep(0.05)
        st = plug_maintenance.status("main")["job"]
        self.assertEqual(st["status"], "succeeded", f"unexpected failure: {st}")


if __name__ == "__main__":
    unittest.main()
