"""自研 ESP8266 补光灯插座维护通道、LWT 离线、日程下发与 OTA 校验单元测试。"""

import hashlib
import hmac
import json
import pathlib
import threading
import time
import unittest
from datetime import datetime
from unittest.mock import MagicMock

import core.config as config  # 桩
import core.state as state    # 桩
from core.logic import light, plug_maintenance
from core import mqtt_handler


KEY = "a" * 64


def sign(body_dict, key=KEY):
    body = json.dumps(body_dict, separators=(",", ":"), ensure_ascii=True)
    mac = hmac.new(key.encode(), body.encode(), hashlib.sha256).hexdigest()
    return {"body": body, "mac": mac}


def make_fake_image(node="main", board="esp12e", build="1" * 32):
    return (
        b"\xe9"
        + b"\x00" * 128
        + f"DEWY_PLUG_TARGET:{node}:{board}\x00".encode()
        + b"DEWY_PLUG_OTA:1\x00"
        + f"DEWY_PLUG_BUILD:{build}\x00".encode()
        + b"\x00" * 200
    )


class PlugMaintenanceTest(unittest.TestCase):
    def setUp(self):
        plug_maintenance._nodes.clear()
        plug_maintenance._jobs.clear()
        self.relay = MagicMock()
        self.relay.topic = "aqua_light"
        self.relay.parse_feedback.side_effect = (
            lambda info: "ON" if "n1" in info else ("OFF" if "f1" in info else None)
        )
        hm = MagicMock()
        hm.actuators = {"main": {"light": self.relay}}
        hm.nodes = {
            "main": {
                "actuators": {
                    "light": {
                        "driver": "MQTT_Relay",
                        "topic": "aqua_light",
                        "maintenance_key": KEY,
                    }
                }
            }
        }
        state.hardware_manager = hm
        state.lights = {}
        self.mqtt = MagicMock()
        self.mqtt.is_connected.return_value = True
        self.mqtt.publish.return_value = MagicMock(rc=0)
        state.global_mqtt_client = self.mqtt
        config.global_config = {
            "auto_light": {
                "main": {
                    "enabled": True,
                    "mode": "fixed",
                    "on_time": "07:48",
                    "off_time": "18:02",
                    "actuator_id": "light",
                }
            }
        }

    def tearDown(self):
        light.cancel_lwt_log_timers()
        plug_maintenance._nodes.clear()
        plug_maintenance._jobs.clear()
        config.global_config = {}

    def _emit_heartbeat(self, boot="boot1", build="0" * 32, extra=None):
        report = {
            "boot": boot,
            "target": "main",
            "board": "esp12e",
            "build": build,
            "fw": "dewy-plug-1.0.0",
            "ota_protocol": "DEWY_PLUG_OTA:1",
            "ota_max": 600000,
            "rssi": -65,
            "ip": "192.168.1.9",
            "state": "OFF",
            "mode": "online",
        }
        if extra:
            report.update(extra)
        plug_maintenance.receive("aqua_light/plug/state", sign(report))

    def test_hmac_verification_accepts_valid_and_rejects_tampered(self):
        self.assertTrue(plug_maintenance.has_plug_maintenance("main"))
        self.assertEqual(plug_maintenance.topics(), {"aqua_light/plug/state": "main"})

        # 伪造签名被静默丢弃
        plug_maintenance.receive("aqua_light/plug/state", sign({"boot": "bad"}, key="b" * 64))
        self.assertFalse(plug_maintenance.status("main")["online"])

        # 合法签名更新在线状态、GPIO 快照与日志
        self._emit_heartbeat(extra={"gpio": {"4": 1, "12": 0}, "log": "boot ok"})
        st = plug_maintenance.status("main")
        self.assertTrue(st["online"])
        self.assertEqual(st["device"]["gpio"], {"4": 1, "12": 0})
        self.assertEqual(len(st["logs"]), 1)
        self.assertEqual(st["logs"][0]["text"], "boot ok")

        # 后续不含 gpio 的心跳保留已有 gpio 快照
        self._emit_heartbeat()
        self.assertEqual(plug_maintenance.status("main")["device"]["gpio"], {"4": 1, "12": 0})

    def test_unsafe_gpio_rejected_before_publish(self):
        self._emit_heartbeat()
        for bad_pin in (1, 3, 6, 7, 11, 17):
            with self.assertRaises(ValueError):
                plug_maintenance.send_action("main", "gpio_pulse", {"pin": bad_pin, "high": True})
        with self.assertRaises(ValueError):
            plug_maintenance.send_action("main", "set_pins", {"relay_pin": 6})
        self.mqtt.publish.assert_not_called()

    def test_action_roundtrip_and_sync_schedule(self):
        self._emit_heartbeat(boot="b1")

        def auto_ack(topic, payload, qos=0, retain=False):
            env = json.loads(payload)
            cmd = json.loads(env["body"])
            threading.Timer(
                0.01,
                lambda: self._emit_heartbeat(
                    boot="b1",
                    extra={"ack": cmd["op"], "session": cmd["session"], "gpio": {"12": 1}},
                ),
            ).start()
            return MagicMock(rc=0)

        self.mqtt.publish.side_effect = auto_ack
        res = plug_maintenance.send_action("main", "gpio_pulse", {"pin": 12, "high": True, "ms": 2000})
        self.assertEqual(res["device"]["gpio"], {"12": 1})

        # sync_schedule 直接向 <topic>/schedule 发 retained JSON
        self.mqtt.publish.side_effect = None
        self.mqtt.publish.return_value = MagicMock(rc=0)
        plug_maintenance.send_action("main", "sync_schedule")
        topic, payload = self.mqtt.publish.call_args.args[:2]
        self.assertEqual(topic, "aqua_light/schedule")
        self.assertTrue(self.mqtt.publish.call_args.kwargs.get("retain"))
        sched = json.loads(payload)
        self.assertEqual((sched["on_min"], sched["off_min"], sched["enabled"]), (468, 1082, True))

    def test_lwt_status_immediately_marks_offline_and_recovers(self):
        msg_online = MagicMock(
            topic="aqua_light/status",
            payload=json.dumps({"online": True, "state": "OFF", "rssi": -66, "fw": "dewy-plug-1.0.0"}).encode(),
        )
        mqtt_handler.on_mqtt_message(None, None, msg_online)
        h = light.light_health("main")
        self.assertTrue(h["online"])
        self.assertEqual(h["meta"]["rssi"], -66)

        msg_lwt = MagicMock(
            topic="aqua_light/status",
            payload=json.dumps({"online": False}).encode(),
        )
        mqtt_handler.on_mqtt_message(None, None, msg_lwt)
        self.assertFalse(light.light_health("main")["online"])

    def test_validate_image_and_real_compiled_bin_if_present(self):
        build = "a" * 32
        img = make_fake_image("main", "esp12e", build)
        self.assertEqual(plug_maintenance.validate_image(img, "main", "esp12e"), build)

        with self.assertRaises(ValueError):
            plug_maintenance.validate_image(img, "aqua", "esp12e")
        with self.assertRaises(ValueError):
            plug_maintenance.validate_image(b"\x00" * 512, "main", "esp12e")

        real_bin = pathlib.Path(__file__).resolve().parent.parent / "firmware" / "light_plug" / ".pio" / "build" / "esp12e" / "firmware.bin"
        if real_bin.exists():
            data = real_bin.read_bytes()
            import re
            m = re.search(rb"DEWY_PLUG_TARGET:([^:]+):([^\x00]+)\x00", data)
            self.assertIsNotNone(m)
            parsed_build = plug_maintenance.validate_image(data, m.group(1).decode(), m.group(2).decode())
            self.assertEqual(len(parsed_build), 32)

    def test_ota_transfer_succeeds_with_chunk_acks_and_new_boot(self):
        old_build = "0" * 32
        new_build = "f" * 32
        image = make_fake_image("main", "esp12e", new_build)
        self._emit_heartbeat(boot="boot-old", build=old_build)

        def device_sim(topic, payload, qos=0, retain=False):
            env = json.loads(payload)
            cmd = json.loads(env["body"])
            op = cmd["op"]
            sess = cmd["session"]
            if op == "begin":
                threading.Timer(0.005, lambda: self._emit_heartbeat(
                    boot="boot-old", build=old_build, extra={"ack": "begin", "session": sess, "offset": 0}
                )).start()
            elif op == "chunk":
                raw_len = len(cmd["data"]) * 3 // 4 - cmd["data"].count("=")
                next_off = cmd["offset"] + raw_len
                threading.Timer(0.005, lambda o=next_off: self._emit_heartbeat(
                    boot="boot-old", build=old_build, extra={"ack": "chunk", "session": sess, "offset": o}
                )).start()
            elif op == "end":
                threading.Timer(0.005, lambda: self._emit_heartbeat(
                    boot="boot-old", build=old_build, extra={"ack": "end", "session": sess, "offset": len(image)}
                )).start()
                threading.Timer(0.02, lambda: self._emit_heartbeat(
                    boot="boot-new", build=new_build
                )).start()
            return MagicMock(rc=0)

        self.mqtt.publish.side_effect = device_sim
        job = plug_maintenance.start_update("main", image)
        self.assertEqual(job["status"], "sending")

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            cur = plug_maintenance.status("main")["job"]
            if cur["status"] in ("succeeded", "failed"):
                break
            time.sleep(0.02)
        final_job = plug_maintenance.status("main")["job"]
        self.assertEqual(final_job["status"], "succeeded", final_job)
        self.assertEqual(final_job["sent"], len(image))

    def test_compact_heartbeat_and_ack_preserve_full_snapshot_within_same_boot(self):
        self._emit_heartbeat(
            boot="boot-a",
            build="a" * 32,
            extra={
                "fw": "dewy-plug-1.0.4",
                "gpio": {"4": 0, "12": 1},
                "pins": {"relay_pin": 4},
            },
        )
        # 精简 OTA ACK 仅带 boot / ack / session / offset，不带 fw/pins/gpio
        compact = {"boot": "boot-a", "ack": "chunk", "session": "s1", "offset": 768}
        plug_maintenance.receive("aqua_light/plug/state", sign(compact))
        st = plug_maintenance.status("main")
        self.assertTrue(st["online"])
        self.assertEqual(st["device"]["fw"], "dewy-plug-1.0.4")
        self.assertEqual(st["device"]["gpio"], {"4": 0, "12": 1})
        self.assertEqual(st["device"]["pins"]["relay_pin"], 4)

    def test_ota_uses_single_mss_chunks_on_weak_rssi(self):
        old_build = "a" * 32
        new_build = "b" * 32
        image = make_fake_image("main", "esp12e", new_build) + (b"\x55" * 400)
        self._emit_heartbeat(boot="boot-w", build=old_build, extra={"rssi": -79})

        chunk_sizes = []

        def device_sim(topic, payload, qos=0, retain=False):
            env = json.loads(payload)
            cmd = json.loads(env["body"])
            op = cmd["op"]
            sess = cmd["session"]
            if op == "begin":
                threading.Timer(0.005, lambda: self._emit_heartbeat(
                    boot="boot-w", build=old_build, extra={"ack": "begin", "session": sess, "offset": 0}
                )).start()
            elif op == "chunk":
                raw_len = len(cmd["data"]) * 3 // 4 - cmd["data"].count("=")
                chunk_sizes.append(raw_len)
                next_off = cmd["offset"] + raw_len
                threading.Timer(0.005, lambda o=next_off: self._emit_heartbeat(
                    boot="boot-w", build=old_build, extra={"ack": "chunk", "session": sess, "offset": o}
                )).start()
            elif op == "end":
                threading.Timer(0.005, lambda: self._emit_heartbeat(
                    boot="boot-w", build=old_build, extra={"ack": "end", "session": sess, "offset": len(image)}
                )).start()
                threading.Timer(0.02, lambda: self._emit_heartbeat(
                    boot="boot-w2", build=new_build, extra={"rssi": -78}
                )).start()
            return MagicMock(rc=0)

        self.mqtt.publish.side_effect = device_sim
        plug_maintenance.start_update("main", image)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            cur = plug_maintenance.status("main")["job"]
            if cur["status"] in ("succeeded", "failed"):
                break
            time.sleep(0.02)
        self.assertEqual(plug_maintenance.status("main")["job"]["status"], "succeeded")
        self.assertGreaterEqual(len(chunk_sizes), 2)
        self.assertLessEqual(max(chunk_sizes), plug_maintenance.WEAK_SIGNAL_CHUNK_SIZE)

    def test_split_single_mss_reports_merge_into_complete_snapshot(self):
        # 模拟 v1.0.6 交错发送的 4 类单 MSS 报文（身份 → 配置 → 遥测 → GPIO）
        plug_maintenance.receive("aqua_light/plug/state", sign({
            "boot": "boot-s", "target": "main", "board": "esp12e",
            "build": "c" * 32, "fw": "dewy-plug-1.0.6", "ota_protocol": "DEWY_PLUG_OTA:1",
            "ota_max": 2740224, "ip": "192.168.1.11",
        }))
        plug_maintenance.receive("aqua_light/plug/state", sign({
            "boot": "boot-s",
            "schedule": {"valid": True, "enabled": True, "on_min": 471, "off_min": 1083, "tz_offset": 28800},
            "pins": {"relay_pin": 4, "blue_led_pin": 13},
        }))
        plug_maintenance.receive("aqua_light/plug/state", sign({
            "boot": "boot-s", "uptime": 120, "rssi": -80, "state": "OFF", "mode": "online", "time_valid": True,
        }))
        plug_maintenance.receive("aqua_light/plug/state", sign({
            "boot": "boot-s", "gpio": {"4": 0, "12": 1}, "ack": "gpio_read", "session": "s9",
        }))
        st = plug_maintenance.status("main")
        self.assertTrue(st["online"])
        dev = st["device"]
        self.assertEqual(dev["fw"], "dewy-plug-1.0.6")
        self.assertEqual(dev["pins"]["relay_pin"], 4)
        self.assertEqual(dev["schedule"]["on_min"], 471)
        self.assertEqual(dev["rssi"], -80)
        self.assertEqual(dev["gpio"], {"4": 0, "12": 1})


if __name__ == "__main__":
    unittest.main()
