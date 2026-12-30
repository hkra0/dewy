"""MQTT 启动竞态与后台自动重连测试。

回归场景：开机时 dewy.service 抢在 mosquitto.service 打开 1883 端口前启动，
旧版同步 connect() 会因一次 Connection refused 永久放弃连接。这里验证：
1. start_mqtt_client() 使用 connect_async() + loop_start()，在 broker 晚启动时
   自动重连，且 on_mqtt_connect 触发时 state.global_mqtt_client 已就绪；
2. 客户端对象已存在但尚未连上（is_connected() 为 False）或 publish 返回非零
   错误码时，各业务调用方与 MQTT_Relay 不会误判为发送成功或提前污染灯控状态。
"""

import socket
import threading
import time
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import core.config as config  # 桩
import core.state as state    # 桩
from api import routers
from api.http_server import HTTPException
from core import mqtt_handler
from core.logfold import _default_folder
from core.logic import feeding, light, node_config, scheduler
from hardware.drivers.mqtt_relay import MQTT_Relay
import main as dewy_main


class MqttConnectionStateTest(unittest.TestCase):

    def tearDown(self):
        light.cancel_lwt_log_timers()
        state.global_mqtt_client = None
        config.global_config = {}
        _default_folder.record_success("mqtt:broker")

    def test_is_mqtt_connected_handles_none_real_state_and_stubs(self):
        state.global_mqtt_client = None
        self.assertFalse(mqtt_handler.is_mqtt_connected())

        disconnected = MagicMock()
        disconnected.is_connected.return_value = False
        state.global_mqtt_client = disconnected
        self.assertFalse(mqtt_handler.is_mqtt_connected())

        connected = MagicMock()
        connected.is_connected.return_value = True
        state.global_mqtt_client = connected
        self.assertTrue(mqtt_handler.is_mqtt_connected())

        # 无 is_connected 方法的简化测试桩默认视作已连接
        state.global_mqtt_client = SimpleNamespace(publish=lambda *a, **kw: None)
        self.assertTrue(mqtt_handler.is_mqtt_connected())

    def test_mqtt_relay_rejects_disconnected_client_and_nonzero_rc(self):
        relay = MQTT_Relay(topic="aqua_light")

        disconnected = MagicMock()
        disconnected.is_connected.return_value = False
        self.assertFalse(relay.trigger(disconnected, state=True))
        self.assertFalse(relay.query(disconnected))
        disconnected.publish.assert_not_called()

        failed_pub = MagicMock()
        failed_pub.is_connected.return_value = True
        failed_pub.publish.return_value = SimpleNamespace(rc=4)
        self.assertFalse(relay.trigger(failed_pub, state=True))
        self.assertFalse(relay.query(failed_pub))

        ok_pub = MagicMock()
        ok_pub.is_connected.return_value = True
        ok_pub.publish.return_value = SimpleNamespace(rc=0)
        self.assertTrue(relay.trigger(ok_pub, state=True))
        self.assertTrue(relay.query(ok_pub))

    def test_light_and_config_callers_skip_when_client_not_connected(self):
        disconnected = MagicMock()
        disconnected.is_connected.return_value = False
        relay = MagicMock()
        relay.topic = "aqua_light"
        hm = MagicMock()
        hm.actuators = {"main": {"light": relay}}
        hm.mqtt_nodes = {"aqua": {"config_topic": "device/aqua/config"}}
        hm.camera_node_id.return_value = "main"
        state.hardware_manager = hm
        state.global_mqtt_client = disconnected
        state.lights = {}
        state.camera_in_progress = False
        config.global_config = {
            "auto_light": {
                "main": {
                    "enabled": True,
                    "mode": "fixed",
                    "on_time": "07:00",
                    "off_time": "21:00",
                    "actuator_id": "light",
                }
            },
            "camera": {"fill_light": True},
            "node_settings": {"aqua": {"feed_start_hour": 7}},
        }

        light.apply_light_schedule(datetime(2026, 12, 24, 12, 0), force_republish=True)
        self.assertEqual(light.light_state("main")["status"], "--")
        self.assertIsNone(light.light_state("main")["pending_since"])
        hm.trigger_actuator.assert_not_called()

        self.assertFalse(light.query_light("main"))
        relay.query.assert_not_called()

        self.assertFalse(light.publish_light_schedule("main"))
        with light.fill_light_for_capture() as lamp:
            self.assertIsNone(lamp)

        node_config.push_node_settings("aqua")
        disconnected.publish.assert_not_called()

        req = MagicMock()
        req.json.return_value = {"node_id": "main"}
        with self.assertRaises(HTTPException) as ctx:
            routers.toggle_manual_light(req)
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertFalse(light.light_state("main")["manual_override"])
        self.assertEqual(light.light_state("main")["status"], "--")

    def test_toggle_manual_light_rejects_offline_mqtt_plug_without_retained_mutation(self):
        connected = MagicMock()
        connected.is_connected.return_value = True
        connected.publish.return_value = SimpleNamespace(rc=0)
        relay = MagicMock()
        relay.topic = "aqua_light"
        relay.query.return_value = True
        hm = MagicMock()
        hm.actuators = {"main": {"light": relay}}
        hm.trigger_actuator.return_value = True
        hm.camera_node_id.return_value = "main"
        state.hardware_manager = hm
        state.global_mqtt_client = connected
        state.lights = {}
        state.camera_in_progress = False
        config.global_config = {
            "auto_light": {
                "main": {
                    "enabled": True,
                    "mode": "fixed",
                    "on_time": "07:00",
                    "off_time": "21:00",
                    "actuator_id": "light",
                }
            }
        }

        # 标记插座已知离线（LWT 或超时）
        light.light_state("main").update(status="OFF", lwt_online=False)
        req = MagicMock()
        req.json.return_value = {"node_id": "main"}
        with self.assertRaises(HTTPException) as ctx:
            routers.toggle_manual_light(req)
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertIn("offline", ctx.exception.detail.lower())
        # 绝不修改状态、不设手动覆盖、不下发 retained 开关指令，仅触发一次只读探测
        self.assertEqual(light.light_state("main")["status"], "OFF")
        self.assertFalse(light.light_state("main")["manual_override"])
        hm.trigger_actuator.assert_not_called()
        relay.query.assert_called_once_with(connected)

        # 插座在线后恢复正常切灯
        light.record_light_feedback("main", "OFF")
        res = routers.toggle_manual_light(req)
        self.assertEqual(res, {"status": "success"})
        self.assertEqual(light.light_state("main")["status"], "ON")
        self.assertTrue(light.light_state("main")["manual_override"])
        hm.trigger_actuator.assert_called_once()

    def test_feeding_rejects_disconnected_client_and_nonzero_rc(self):
        hm = MagicMock()
        hm.mqtt_nodes = {"aqua": {"config_topic": "device/aqua/config", "metrics": ["fed"]}}
        state.hardware_manager = hm
        state.mqtt_latest_data = {
            "aqua": {
                "data": {"data_version": 2, "feeding_state": "due", "fed": 0, "skipped": 0},
                "received_at": time.time(),
                "updated": True,
            }
        }

        disconnected = MagicMock()
        disconnected.is_connected.return_value = False
        state.global_mqtt_client = disconnected
        with self.assertRaisesRegex(RuntimeError, "MQTT not connected"):
            feeding.send_feeding_action("aqua", "feed", wait_timeout=0)
        disconnected.publish.assert_not_called()

        failed_pub = MagicMock()
        failed_pub.is_connected.return_value = True
        failed_pub.publish.return_value = SimpleNamespace(rc=4)
        state.global_mqtt_client = failed_pub
        with self.assertRaisesRegex(RuntimeError, "MQTT not connected"):
            feeding.send_feeding_action("aqua", "feed", wait_timeout=0)

    def test_light_scheduler_waits_for_connected_client_before_first_republish(self):
        calls = []
        states = iter([False, True])

        def fake_is_connected():
            return next(states)

        def fake_apply(now, force_republish=True):
            calls.append(force_republish)

        sleep_calls = 0

        def fake_sleep(**kwargs):
            nonlocal sleep_calls
            sleep_calls += 1
            if sleep_calls >= 2:
                raise SystemExit

        with patch.object(scheduler, "is_mqtt_connected", side_effect=fake_is_connected), \
             patch.object(scheduler, "apply_light_schedule", side_effect=fake_apply), \
             patch.object(scheduler, "_sleep_until_next_slot", side_effect=fake_sleep):
            with self.assertRaises(SystemExit):
                scheduler.light_scheduler()

        self.assertEqual(calls, [True])

    def test_disconnect_and_connect_fail_log_folding(self):
        _default_folder.record_success("mqtt:broker")
        with patch("core.mqtt_handler.log_failure") as mock_fail, \
             patch("core.mqtt_handler.log_recovery", return_value=True) as mock_rec:
            # 主动关闭（reason_code == 0）不计故障
            mqtt_handler.on_mqtt_disconnect(None, None, None, 0, None)
            mock_fail.assert_not_called()

            # 异常断连与首次连接失败均走折叠告警
            mqtt_handler.on_mqtt_disconnect(None, None, None, 7, None)
            mqtt_handler.on_mqtt_connect_fail(None, None)
            self.assertEqual(mock_fail.call_count, 2)

            hm = MagicMock()
            hm.get_mqtt_topics.return_value = []
            hm.actuators = {}
            state.hardware_manager = hm
            with patch("core.logic.maintenance.topics", return_value=[]), \
                 patch("core.logic.plug_maintenance.topics", return_value=[]), \
                 patch("core.logic.node_config.push_all_on_connect"):
                mqtt_handler.on_mqtt_connect(MagicMock(), None, None, 0, None)
            mock_rec.assert_called_once()


class MqttAsyncReconnectIntegrationTest(unittest.TestCase):
    """用本地延迟启动的极简 MQTT 桩验证开机竞态下的后台自动重连。"""

    def tearDown(self):
        client = getattr(state, "global_mqtt_client", None)
        if client is not None and hasattr(client, "loop_stop"):
            try:
                client.disconnect()
            except Exception:
                pass
            try:
                client.loop_stop()
            except Exception:
                pass
        state.global_mqtt_client = None
        _default_folder.record_success("mqtt:broker")

    def test_start_mqtt_client_recovers_when_broker_starts_late(self):
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()

        hm = MagicMock()
        hm.get_mqtt_topics.return_value = []
        hm.actuators = {}
        state.hardware_manager = hm
        config.global_config = {"auto_light": {}}

        fail_event = threading.Event()
        connect_event = threading.Event()
        seen_global_in_cb = []

        orig_fail = dewy_main.on_mqtt_connect_fail
        orig_connect = dewy_main.on_mqtt_connect

        def wrapped_fail(client, userdata):
            fail_event.set()
            return orig_fail(client, userdata)

        def wrapped_connect(client, userdata, flags, rc, props):
            seen_global_in_cb.append(state.global_mqtt_client is client)
            res = orig_connect(client, userdata, flags, rc, props)
            connect_event.set()
            return res

        stop_broker = threading.Event()

        def delayed_broker():
            # 等客户端至少经历一次 Connection refused 再开启监听
            fail_event.wait(timeout=3.0)
            srv = socket.socket()
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", port))
            srv.listen(1)
            srv.settimeout(4.0)
            try:
                conn, _ = srv.accept()
                try:
                    conn.settimeout(2.0)
                    conn.recv(1024)                  # CONNECT
                    conn.sendall(b"\x20\x02\x00\x00")  # CONNACK (rc=0)
                    stop_broker.wait(timeout=2.0)
                finally:
                    conn.close()
            finally:
                srv.close()

        broker_thread = threading.Thread(target=delayed_broker, daemon=True)
        broker_thread.start()

        with patch.object(dewy_main, "MQTT_RECONNECT_MIN_DELAY", 1), \
             patch.object(dewy_main, "MQTT_RECONNECT_MAX_DELAY", 2), \
             patch.object(dewy_main, "on_mqtt_connect_fail", side_effect=wrapped_fail), \
             patch.object(dewy_main, "on_mqtt_connect", side_effect=wrapped_connect), \
             patch("core.logic.maintenance.topics", return_value=[]), \
             patch("core.logic.plug_maintenance.topics", return_value=[]), \
             patch("core.logic.node_config.push_all_on_connect"):
            client = dewy_main.start_mqtt_client(host="127.0.0.1", port=port, keepalive=60)
            self.assertIs(state.global_mqtt_client, client)
            self.assertTrue(fail_event.wait(timeout=3.0), "expected initial Connection refused")
            self.assertFalse(mqtt_handler.is_mqtt_connected())
            self.assertTrue(connect_event.wait(timeout=4.0), "expected automatic reconnect after broker starts")
            self.assertTrue(mqtt_handler.is_mqtt_connected())
            self.assertEqual(seen_global_in_cb, [True])

        stop_broker.set()
        broker_thread.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
