"""补光灯按节点分开：配置迁移、回报路由、定时灯控的节点隔离。

aqua 的灯是一个独立 MQTT 插座，逻辑上属于 aqua 节点。以前全局只有一盏灯，
这里钉住"两盏灯各管各的"——任何一处退回全局单例，就会出现 aqua 插座的
回报改写主节点灯状态、或一个节点的手动覆盖挡住另一个节点的定时之类的串扰。
"""

import importlib.util
import json
import pathlib
import time
import unittest
from datetime import date, datetime
from unittest.mock import MagicMock, patch

import core.config as config   # 桩
import core.state as state     # 桩
from core.logic import light
from core import mqtt_handler

_spec = importlib.util.spec_from_file_location(
    "tests._real_core_config_lights",
    pathlib.Path(__file__).resolve().parent.parent / "core" / "config.py",
)
real_config = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(real_config)


def fresh_state():
    return {"status": "--", "manual_override": False,
            "manual_override_until": None, "ignore_feedback_until": 0,
            "last_feedback_at": None, "pending_since": None}


class MergeLightDefaultsTest(unittest.TestCase):
    """core.config.merge_defaults 对 auto_light 段的整理。"""

    def setUp(self):
        hm = MagicMock()
        hm.mqtt_nodes = {}
        hm.actuators = {"main": {"pump": object(), "light": object()},
                        "aqua": {"light": object()}}
        state.hardware_manager = hm

    def test_legacy_flat_config_moves_under_its_node(self):
        # 升级前的扁平结构：用户调好的时段必须原样留在 main 名下
        cfg = real_config.merge_defaults({"auto_light": {
            "enabled": False, "mode": "fixed", "on_time": "06:00", "off_time": "20:00",
            "node_id": "main", "actuator_id": "light"}})
        main = cfg["auto_light"]["main"]
        self.assertFalse(main["enabled"])
        self.assertEqual((main["on_time"], main["off_time"]), ("06:00", "20:00"))
        self.assertNotIn("node_id", main)
        self.assertNotIn("enabled", cfg["auto_light"])

    def test_nodes_with_a_light_get_a_default_section(self):
        cfg = real_config.merge_defaults({})
        self.assertEqual(set(cfg["auto_light"]), {"main", "aqua"})
        self.assertEqual(cfg["auto_light"]["aqua"]["actuator_id"], "light")
        self.assertTrue(cfg["auto_light"]["aqua"]["enabled"])

    def test_missing_fields_are_filled_per_node(self):
        cfg = real_config.merge_defaults({"auto_light": {"aqua": {"on_time": "09:00"}}})
        self.assertEqual(cfg["auto_light"]["aqua"]["on_time"], "09:00")
        self.assertEqual(cfg["auto_light"]["aqua"]["off_time"], "21:30")

    def test_old_frontend_posting_flat_fields_onto_the_node_map(self):
        # 新 Pi + 旧前端：扁平字段铺在节点表上一起提交，不能把 aqua 套进 main 名下
        cfg = real_config.merge_defaults({"auto_light": {
            "main": {"on_time": "07:00"}, "aqua": {"on_time": "10:00"},
            "node_id": "main", "on_time": "06:30"}})
        self.assertEqual(cfg["auto_light"]["main"]["on_time"], "06:30")
        self.assertEqual(cfg["auto_light"]["aqua"]["on_time"], "10:00")
        self.assertEqual(set(cfg["auto_light"]), {"main", "aqua"})

    def test_config_round_trips_through_json(self):
        cfg = real_config.merge_defaults({})
        self.assertEqual(real_config.merge_defaults(json.loads(json.dumps(cfg))), cfg)


class LightFeedbackRoutingTest(unittest.TestCase):
    """core.mqtt_handler.on_mqtt_message —— 继电器回报只记到所属节点的灯上。"""

    def setUp(self):
        self.main_light, self.aqua_light, self.pump = MagicMock(), MagicMock(), MagicMock()
        self.main_light.topic, self.aqua_light.topic, self.pump.topic = "main_t", "aqua_t", "pump_t"
        for relay in (self.main_light, self.aqua_light, self.pump):
            relay.parse_feedback.side_effect = lambda info: "ON" if "n1" in info else None
        hm = MagicMock()
        hm.actuators = {"main": {"light": self.main_light, "pump": self.pump},
                        "aqua": {"light": self.aqua_light}}
        state.hardware_manager = hm
        state.lights = {"main": fresh_state(), "aqua": fresh_state()}
        config.global_config = {"auto_light": {"main": {"actuator_id": "light"},
                                               "aqua": {"actuator_id": "light"}}}
        patcher = patch("core.logic.maintenance.topics", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        light.cancel_lwt_log_timers()
        config.global_config = {}

    def send(self, topic, info="n1"):
        msg = MagicMock(topic=topic, payload=json.dumps({"information": info}).encode())
        mqtt_handler.on_mqtt_message(None, None, msg)

    def test_aqua_plug_feedback_updates_only_aqua(self):
        self.send("aqua_t")
        self.assertEqual(state.lights["aqua"]["status"], "ON")
        self.assertEqual(state.lights["main"]["status"], "--")

    def test_non_light_relay_feedback_is_not_a_light_state(self):
        self.send("pump_t")
        self.assertEqual(state.lights["main"]["status"], "--")
        self.pump.parse_feedback.assert_not_called()

    def test_ignore_window_is_per_node(self):
        # 主节点拍照补光期间，aqua 插座的回报照常生效
        state.lights["main"]["ignore_feedback_until"] = float("inf")
        self.send("main_t")
        self.send("aqua_t")
        self.assertEqual(state.lights["main"]["status"], "--")
        self.assertEqual(state.lights["aqua"]["status"], "ON")


class ApplyLightScheduleTest(unittest.TestCase):
    """core.logic.light.apply_light_schedule —— 每个节点各跑各的定时。"""

    def setUp(self):
        hm = MagicMock()
        hm.actuators = {"main": {"light": object()}, "aqua": {"light": object()}}
        state.hardware_manager = hm
        state.global_mqtt_client = MagicMock()
        state.lights = {}
        config.global_config = {"auto_light": {
            "main": {"enabled": True, "mode": "fixed", "on_time": "07:00", "off_time": "21:00", "actuator_id": "light"},
            "aqua": {"enabled": True, "mode": "fixed", "on_time": "10:00", "off_time": "18:00", "actuator_id": "light"},
        }}
        self.hm = hm

    def tearDown(self):
        light.cancel_lwt_log_timers()
        config.global_config = {}

    def commands(self):
        return {c.args[0]: c.kwargs["state"] for c in self.hm.trigger_actuator.call_args_list}

    def test_each_node_follows_its_own_schedule(self):
        light.apply_light_schedule(datetime(2026, 10, 26, 8, 0))
        self.assertEqual(self.commands(), {"main": True, "aqua": False})
        self.assertEqual(state.lights["aqua"]["status"], "OFF")

    def test_manual_override_on_one_node_leaves_the_other_alone(self):
        light.light_state("aqua").update(status="ON", manual_override=True,
                                         manual_override_until=datetime(2026, 10, 27, 10, 0))
        light.apply_light_schedule(datetime(2026, 10, 26, 22, 0))
        self.assertEqual(self.commands(), {"main": False, "aqua": True})

    def test_disabled_node_is_skipped(self):
        config.global_config["auto_light"]["aqua"]["enabled"] = False
        light.apply_light_schedule(datetime(2026, 10, 26, 12, 0))
        self.assertEqual(self.commands(), {"main": True})

    def test_light_without_a_loaded_actuator_is_skipped(self):
        # 配置里有段落但驱动没加载成功（或 actuator_id 写错）：不发指令
        del self.hm.actuators["aqua"]
        light.apply_light_schedule(datetime(2026, 10, 26, 12, 0))
        self.assertEqual(self.commands(), {"main": True})

    def test_one_failing_node_does_not_stop_the_others(self):
        def trigger(node_id, *_, **__):
            if node_id == "main":
                raise RuntimeError("relay gone")
            return True
        self.hm.trigger_actuator.side_effect = trigger
        light.apply_light_schedule(datetime(2026, 10, 26, 12, 0))
        self.assertEqual(state.lights["aqua"]["status"], "ON")

    def test_minute_check_only_publishes_on_state_change_or_override_expiry(self):
        # 首轮同步后，状态未变且 force_republish=False 时不重复发 MQTT
        light.apply_light_schedule(datetime(2026, 10, 26, 7, 39), force_republish=True)
        self.hm.trigger_actuator.reset_mock()

        light.apply_light_schedule(datetime(2026, 10, 26, 7, 40), force_republish=False)
        self.hm.trigger_actuator.assert_not_called()

        # 到 aqua 的 10:00 开灯整分：即使 force_republish=False 也立刻只给 aqua 发指令
        light.apply_light_schedule(datetime(2026, 10, 26, 10, 0), force_republish=False)
        self.assertEqual(self.commands(), {"aqua": True})
        self.assertEqual(state.lights["aqua"]["status"], "ON")

    def test_manual_override_expiry_publishes_immediately_without_force_republish(self):
        light.light_state("main").update(
            status="OFF", manual_override=True,
            manual_override_until=datetime(2026, 10, 26, 12, 0),
        )
        light.light_state("aqua").update(status="ON")

        # 覆盖期内不重发
        light.apply_light_schedule(datetime(2026, 10, 26, 11, 59), force_republish=False)
        self.hm.trigger_actuator.assert_not_called()

        # 覆盖到期整分立刻恢复并只下发一次
        light.apply_light_schedule(datetime(2026, 10, 26, 12, 0), force_republish=False)
        self.assertEqual(self.commands(), {"main": True})
        self.assertFalse(state.lights["main"]["manual_override"])
        self.assertEqual(state.lights["main"]["status"], "ON")

    def test_schedule_never_switches_the_light_mid_capture(self):
        # 晚上拍照时撞上整十分的重发：发"关"会把补光灭在快门中间
        self.hm.camera_node_id.return_value = "main"
        when = datetime(2026, 10, 26, 23, 50)
        with patch.object(state, "camera_in_progress", True):
            light.apply_light_schedule(when, force_republish=True)
        self.assertEqual(self.commands(), {"aqua": False})
        light.apply_light_schedule(when, force_republish=True)
        self.assertEqual(self.commands(), {"aqua": False, "main": False})


class SunTimesCalculationTest(unittest.TestCase):
    """NOAA 日出日落计算精度与边界情况。"""

    def test_chengdu_nov27_sunrise_and_sunset(self):
        # 2026-11-27 成都 (30.67°N, 104.06°E, UTC+8)：实际日出 ~07:40，日落 ~18:03
        sr, ss = light._compute_sun_times_minutes(date(2026, 11, 27), 30.67, 104.06, 8.0)
        self.assertEqual((sr // 60, sr % 60), (7, 40))
        self.assertEqual((ss // 60, ss % 60), (18, 3))

    def test_polar_night_returns_none(self):
        # 北极圈内冬至无日出
        self.assertIsNone(light._compute_sun_times_minutes(date(2026, 12, 21), 78.22, 15.63, 1.0))

    def test_sun_offsets_wrap_within_day(self):
        config.global_config = {"auto_light": {
            "main": {
                "enabled": True, "mode": "sun", "lat": "30.67", "lng": "104.06",
                "sun_on_offset": -10, "sun_off_offset": 15, "actuator_id": "light",
            }
        }}
        with patch("core.logic.light.date") as mock_date, \
             patch("core.logic.light._compute_sun_times_minutes", return_value=(460, 1083)):
            mock_date.today.return_value = date(2026, 11, 27)
            on_m, off_m = light.get_effective_light_times("main")
        self.assertEqual((on_m, off_m), (450, 1098))
        config.global_config = {}


class LightOfflineDetectionTest(unittest.TestCase):
    """补光灯插座离线判定、恢复与静默探测。"""

    def setUp(self):
        self.main_relay = MagicMock()
        self.main_relay.topic = "main_t"
        self.main_relay.query.return_value = True
        self.main_relay.parse_feedback.side_effect = (
            lambda info: "ON" if "n1" in info else ("OFF" if "f1" in info else None)
        )
        hm = MagicMock()
        hm.actuators = {"main": {"light": self.main_relay}}
        hm.trigger_actuator.return_value = True
        state.hardware_manager = hm
        state.global_mqtt_client = MagicMock()
        state.lights = {}
        config.global_config = {"auto_light": {
            "main": {"enabled": True, "mode": "fixed", "on_time": "07:00", "off_time": "21:00", "actuator_id": "light"},
        }}
        patcher = patch("core.logic.maintenance.topics", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        light.cancel_lwt_log_timers()
        config.global_config = {}

    def test_unknown_before_first_probe_then_offline_after_timeout(self):
        self.assertIsNone(light.light_health("main", now_ts=1000.0)["online"])

        light.mark_light_command_sent("main", now_ts=1000.0)
        # 宽限期内不误报离线
        self.assertIsNone(light.light_health("main", now_ts=1010.0)["online"])
        # 超过超时阈值判离线
        health = light.light_health("main", now_ts=1000.0 + light.LIGHT_ACK_TIMEOUT_SEC)
        self.assertFalse(health["online"])
        self.assertIsNone(health["last_feedback_at"])

    def test_repeated_probes_do_not_reset_pending_since(self):
        light.mark_light_command_sent("main", now_ts=1000.0)
        light.mark_light_command_sent("main", now_ts=1012.0)
        self.assertFalse(light.light_health("main", now_ts=1016.0)["online"])

    def test_feedback_recovers_online_and_records_timestamp(self):
        light.mark_light_command_sent("main", now_ts=1000.0)
        self.assertFalse(light.light_health("main", now_ts=1020.0)["online"])

        light.record_light_feedback("main", "OFF", now_ts=1025.0)
        health = light.light_health("main", now_ts=1030.0)
        self.assertTrue(health["online"])
        self.assertEqual(health["last_feedback_at"], 1025.0)
        self.assertEqual(state.lights["main"]["status"], "OFF")

    def test_feedback_during_ignore_window_still_marks_online(self):
        light.light_state("main")["ignore_feedback_until"] = 2000.0
        light.mark_light_command_sent("main", now_ts=1000.0)

        light.record_light_feedback("main", "ON", now_ts=1020.0)
        self.assertTrue(light.light_health("main", now_ts=1025.0)["online"])
        self.assertEqual(state.lights["main"]["status"], "--")

    def test_offline_node_is_probed_every_minute_when_no_command_sent(self):
        light.light_state("main").update(status="OFF", pending_since=1000.0)
        with patch("core.logic.light.time.time", return_value=1020.0):
            light.apply_light_schedule(datetime(2026, 10, 26, 22, 0), force_republish=False)
        self.main_relay.query.assert_called_once_with(state.global_mqtt_client)
        state.hardware_manager.trigger_actuator.assert_not_called()

    def test_disabled_schedule_still_probes_online_on_republish(self):
        config.global_config["auto_light"]["main"]["enabled"] = False
        light.apply_light_schedule(datetime(2026, 10, 26, 12, 0), force_republish=True)
        self.main_relay.query.assert_called_once_with(state.global_mqtt_client)
        state.hardware_manager.trigger_actuator.assert_not_called()

    def test_transient_lwt_blip_within_debounce_emits_no_logs(self):
        with patch.object(light, "LIGHT_LWT_LOG_DEBOUNCE_SEC", 0.08), \
             patch("core.logic.light.log_failure") as mock_fail, \
             patch("core.logic.light.log_recovery") as mock_rec:
            light.record_light_status("main", {"online": False}, now_ts=1000.0)
            self.assertFalse(light.light_health("main", now_ts=1001.0)["online"])
            # 宽限期内定时巡检也不应越过防抖输出无响应告警
            with patch("core.logic.light.time.time", return_value=1000.02):
                self.assertFalse(light._should_log_schedule_offline("main"))
            light.record_light_status("main", {"online": True, "state": "ON"}, now_ts=1002.0)
            import time as _t
            _t.sleep(0.12)
            mock_fail.assert_not_called()
            # 恢复时会调用 log_recovery，但因 log_failure 未触发，真实 logfold 保持静默
            mock_rec.assert_called_once()

    def test_persistent_lwt_offline_beyond_debounce_emits_failure_and_recovery(self):
        import time as _t
        from core.logfold import _default_folder
        _default_folder.record_success("light:offline:main")
        with patch.object(light, "LIGHT_LWT_LOG_DEBOUNCE_SEC", 0.05), \
             patch.object(light.logger, "log") as mock_log:
            light.record_light_status("main", {"online": False}, now_ts=1000.0)
            self.assertEqual(mock_log.call_count, 0)
            _t.sleep(0.1)
            self.assertEqual(mock_log.call_count, 1)
            self.assertIn("已离线 (LWT)", mock_log.call_args_list[0].args[1])

            light.record_light_status("main", {"online": True, "state": "ON"}, now_ts=1020.0)
            self.assertEqual(mock_log.call_count, 2)
            self.assertIn("已恢复在线", mock_log.call_args_list[1].args[1])

    def test_retained_online_status_and_feedback_do_not_spoof_liveness(self):
        # 模拟 broker 掉电重启后残留掉电前的 retained online=True：
        # on_mqtt_connect 下发 q1 探测后紧接着收到 retained 状态，绝不能清掉 pending_since 或误报已恢复。
        light.mark_light_command_sent("main", now_ts=1000.0)
        with patch("core.logic.light.log_recovery") as mock_rec:
            msg_retained_online = MagicMock(
                topic="main_t/status",
                payload=json.dumps({"online": True, "state": "ON", "uptime_s": 180446}).encode(),
                retain=True,
            )
            mqtt_handler.on_mqtt_message(None, None, msg_retained_online)
            msg_retained_fb = MagicMock(
                topic="main_t",
                payload=json.dumps({"information": "n1"}).encode(),
                retain=True,
            )
            mqtt_handler.on_mqtt_message(None, None, msg_retained_fb)
            mock_rec.assert_not_called()

        ls = light.light_state("main")
        self.assertEqual(ls["pending_since"], 1000.0)
        self.assertIsNone(ls["last_feedback_at"])
        self.assertIsNone(ls["lwt_online"])
        self.assertEqual(ls["status"], "--")
        # 超过 ACK 超时后必须准确判离线
        self.assertFalse(light.light_health("main", now_ts=1000.0 + light.LIGHT_ACK_TIMEOUT_SEC)["online"])

        # 相反，retained 的 LWT online=False 属于有效断连记录，必须立即判离线
        msg_retained_lwt = MagicMock(
            topic="main_t/status",
            payload=json.dumps({"online": False}).encode(),
            retain=True,
        )
        mqtt_handler.on_mqtt_message(None, None, msg_retained_lwt)
        self.assertFalse(light.light_health("main", now_ts=1005.0)["online"])

        # 只有非 retained 的实时上报才真正恢复在线
        msg_live = MagicMock(
            topic="main_t/status",
            payload=json.dumps({"online": True, "state": "OFF", "uptime_s": 12}).encode(),
            retain=False,
        )
        mqtt_handler.on_mqtt_message(None, None, msg_live)
        h = light.light_health("main")
        self.assertTrue(h["online"])
        self.assertIsNotNone(h["last_feedback_at"])
        self.assertEqual(light.light_state("main")["status"], "OFF")


class PhysicalPlugManualOverrideTest(unittest.TestCase):
    """插座物理按键手动开关：与网页手动切灯一致进入 manual_override，同时排除误判场景。"""

    def setUp(self):
        self.main_relay = MagicMock()
        self.main_relay.topic = "main_t"
        self.aqua_relay = MagicMock()
        self.aqua_relay.topic = "aqua_t"
        for relay in (self.main_relay, self.aqua_relay):
            relay.parse_feedback.side_effect = (
                lambda info: "ON" if "n1" in info else ("OFF" if "f1" in info else None)
            )
        hm = MagicMock()
        hm.actuators = {
            "main": {"light": self.main_relay},
            "aqua": {"light": self.aqua_relay},
        }
        hm.trigger_actuator.return_value = True
        hm.camera_node_id.return_value = "main"
        state.hardware_manager = hm
        state.lights = {}
        state.camera_in_progress = False
        self.mqtt = MagicMock()
        self.mqtt.is_connected.return_value = True
        self.mqtt.publish.return_value = MagicMock(rc=0)
        state.global_mqtt_client = self.mqtt
        config.global_config = {
            "auto_light": {
                "main": {"enabled": True, "mode": "fixed", "on_time": "07:00", "off_time": "21:00", "actuator_id": "light"},
                "aqua": {"enabled": True, "mode": "fixed", "on_time": "10:00", "off_time": "18:00", "actuator_id": "light"},
            }
        }
        self.hm = hm
        patcher = patch("core.logic.maintenance.topics", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        light.cancel_lwt_log_timers()
        state.global_mqtt_client = None
        state.camera_in_progress = False
        config.global_config = {}

    def _send_msg(self, topic, payload_dict, retain=False):
        msg = MagicMock(topic=topic, payload=json.dumps(payload_dict).encode(), retain=retain)
        mqtt_handler.on_mqtt_message(None, None, msg)

    def _seed_steady_state(self, node_id, status, uptime_s=5000):
        ls = light.light_state(node_id)
        ls.update(
            status=status,
            reported=status,
            reported_at=1000.0,
            last_feedback_at=1000.0,
            lwt_online=True,
            pending_since=None,
            command_target=None,
            command_sent_at=None,
            ignore_feedback_until=0,
            reconnect_settle_until=0,
            plug_meta={"uptime_s": uptime_s},
        )
        return ls

    def test_legacy_plug_button_toggle_sets_manual_override_and_survives_minute_scheduler(self):
        # 22:00 处于定时关灯时段，旧版固件（无 source 字段）物理按键开灯
        self._seed_steady_state("main", "OFF")
        self._seed_steady_state("aqua", "OFF")
        now = datetime(2026, 10, 26, 22, 0)
        with patch("core.logic.light.datetime") as mock_dt:
            mock_dt.now.return_value = now
            self._send_msg("main_t", {"information": "n1", "id": "dewy_plug_main"})

        ls = light.light_state("main")
        self.assertEqual(ls["status"], "ON")
        self.assertTrue(ls["manual_override"])
        self.assertEqual(ls["manual_override_until"], datetime(2026, 10, 27, 7, 0))
        # 同步 retained 指令时不新挂 pending_since，避免静默第三方插座被误判离线
        self.assertIsNone(ls["pending_since"])
        # 立刻同步 broker 上的 retained 开关指令与 schedule，防弱网重连被旧 b1 弹回
        self.hm.trigger_actuator.assert_called_once()
        self.assertTrue(self.hm.trigger_actuator.call_args.kwargs["state"])
        self.assertTrue(self.hm.trigger_actuator.call_args.kwargs["retain"])
        sched_calls = [c for c in self.mqtt.publish.call_args_list if c.args[0] == "main_t/schedule"]
        self.assertEqual(len(sched_calls), 1)
        sched_payload = json.loads(sched_calls[0].args[1])
        self.assertEqual(sched_payload["desired"], "ON")
        self.assertGreater(sched_payload["manual_until"], 0)

        # 紧接着到达的 /status 回报不应重复触发下发
        self.hm.trigger_actuator.reset_mock()
        self._send_msg("main_t/status", {"online": True, "state": "ON", "uptime_s": 5001, "mode": "online"})
        self.hm.trigger_actuator.assert_not_called()

        # 1 分钟后整分巡检（force_republish=False）必须保持开灯，不能恢复关闭
        light.apply_light_schedule(datetime(2026, 10, 26, 22, 1), force_republish=False)
        self.assertEqual(ls["status"], "ON")
        self.assertTrue(ls["manual_override"])
        self.hm.trigger_actuator.assert_not_called()

        # 10 分钟保活重发维持开灯状态
        self.hm.trigger_actuator.reset_mock()
        light.apply_light_schedule(datetime(2026, 10, 26, 22, 10), force_republish=True)
        main_calls = [c for c in self.hm.trigger_actuator.call_args_list if c.args[0] == "main"]
        self.assertEqual(len(main_calls), 1)
        self.assertTrue(main_calls[0].kwargs["state"])
        self.assertEqual(ls["status"], "ON")

        # 到达下一个边界（次日 07:00）自动恢复定时控制，并在 21:00 正常关灯
        self.hm.trigger_actuator.reset_mock()
        light.apply_light_schedule(datetime(2026, 10, 27, 7, 0), force_republish=False)
        self.assertFalse(ls["manual_override"])
        self.assertEqual(ls["status"], "ON")
        light.record_light_feedback("main", "ON", now_ts=2000.0)

        self.hm.trigger_actuator.reset_mock()
        light.apply_light_schedule(datetime(2026, 10, 27, 21, 0), force_republish=False)
        self.assertEqual(ls["status"], "OFF")
        main_calls = [c for c in self.hm.trigger_actuator.call_args_list if c.args[0] == "main"]
        self.assertEqual(len(main_calls), 1)
        self.assertFalse(main_calls[0].kwargs["state"])

    def test_explicit_button_source_overrides_unknown_and_echo_window_while_other_sources_do_not(self):
        # 即使初始状态为 "--" 且处于拍照补光余波窗口，显式 source="button" 仍应生效
        ls = light.light_state("main")
        ls["ignore_feedback_until"] = time.time() + 60.0
        now = datetime(2026, 10, 26, 22, 0)
        with patch("core.logic.light.datetime") as mock_dt:
            mock_dt.now.return_value = now
            self._send_msg("main_t", {"information": "n1", "source": "button"})
        self.assertTrue(ls["manual_override"])
        self.assertEqual(ls["status"], "ON")

        # connect / cmd / pulse / auto 等非按键来源，即使状态翻转也绝不触发手动覆盖
        for src in ("connect", "cmd", "pulse", "auto"):
            with self.subTest(source=src):
                ls = self._seed_steady_state("main", "ON")
                ls["manual_override"] = False
                ls["manual_override_until"] = None
                self.hm.trigger_actuator.reset_mock()
                self._send_msg("main_t", {"information": "f1", "source": src})
                self.assertFalse(ls["manual_override"])
                self.assertEqual(ls["status"], "OFF")
                self.hm.trigger_actuator.assert_not_called()

    def test_inflight_stale_heartbeat_after_command_does_not_trigger_manual_override(self):
        self._seed_steady_state("main", "OFF")
        t0 = 10000.0
        with patch("core.logic.light.time.time", return_value=t0):
            light.apply_light_schedule(datetime(2026, 10, 26, 7, 0), force_republish=False)
        ls = light.light_state("main")
        self.assertEqual(ls["status"], "ON")
        self.assertEqual(ls["command_target"], "ON")

        # 指令刚发 0.1s，在途的旧状态心跳到达：不能误判成物理按键关灯
        self.hm.trigger_actuator.reset_mock()
        light.record_light_status("main", {"online": True, "state": "OFF", "uptime_s": 5001}, now_ts=t0 + 0.1)
        self.assertFalse(ls["manual_override"])
        self.assertEqual(ls["status"], "ON")
        self.hm.trigger_actuator.assert_not_called()

        # 插座执行 a1 后回报 ON -> 清除 command_target
        light.record_light_feedback("main", "ON", now_ts=t0 + 0.2)
        self.assertIsNone(ls["command_target"])
        self.assertFalse(ls["manual_override"])

        # 此后用户真的按物理按键关灯 -> 立即识别为手动覆盖
        light.record_light_feedback("main", "OFF", now_ts=t0 + 2.0, now=datetime(2026, 10, 26, 7, 1))
        self.assertTrue(ls["manual_override"])
        self.assertEqual(ls["status"], "OFF")
        self.assertEqual(ls["manual_override_until"], datetime(2026, 10, 26, 21, 0))

    def test_dropped_schedule_command_restores_status_without_manual_override(self):
        self._seed_steady_state("main", "OFF")
        self._seed_steady_state("aqua", "OFF")
        t0 = 10000.0
        with patch("core.logic.light.time.time", return_value=t0):
            light.apply_light_schedule(datetime(2026, 10, 26, 7, 0), force_republish=False)
        self.hm.trigger_actuator.reset_mock()

        # 40s 后心跳仍为 OFF（说明 07:00 的 a1 丢包）：不进入手动覆盖，还原真实状态待下分钟补发
        light.record_light_status("main", {"online": True, "state": "OFF", "uptime_s": 5040}, now_ts=t0 + 40.0)
        ls = light.light_state("main")
        self.assertFalse(ls["manual_override"])
        self.assertEqual(ls["status"], "OFF")
        self.assertIsNone(ls["command_target"])

        # 07:01 整分巡检自动补发开灯指令
        with patch("core.logic.light.time.time", return_value=t0 + 60.0):
            light.apply_light_schedule(datetime(2026, 10, 26, 7, 1), force_republish=False)
        self.hm.trigger_actuator.assert_called_once()
        self.assertTrue(self.hm.trigger_actuator.call_args.kwargs["state"])

    def test_offline_recovery_and_cold_boot_do_not_trigger_manual_override(self):
        self._seed_steady_state("main", "ON", uptime_s=50000)
        t0 = 20000.0
        # LWT 离线 -> 插座冷启动（默认 OFF）重连 -> 收到 broker retained a1 后回报 ON
        light.record_light_status("main", {"online": False}, now_ts=t0)
        light.record_light_feedback("main", "OFF", now_ts=t0 + 60.0)
        light.record_light_status("main", {"online": True, "state": "OFF", "uptime_s": 3}, now_ts=t0 + 60.02)
        light.record_light_feedback("main", "ON", now_ts=t0 + 60.1)

        ls = light.light_state("main")
        self.assertFalse(ls["manual_override"])
        self.assertEqual(ls["status"], "ON")
        self.hm.trigger_actuator.assert_not_called()

        # 即使 LWT 未触发（快速重启），uptime_s 回退也会抑制 /status 误判
        self._seed_steady_state("main", "ON", uptime_s=50000)
        light.record_light_status("main", {"online": True, "state": "OFF", "uptime_s": 2}, now_ts=t0 + 200.0)
        self.assertFalse(light.light_state("main")["manual_override"])
        self.assertEqual(light.light_state("main")["status"], "OFF")

    def test_retained_status_autonomous_and_pulse_do_not_trigger_manual_override(self):
        # retained /status 不触发手动覆盖
        self._seed_steady_state("main", "OFF")
        self._send_msg("main_t/status", {"online": True, "state": "ON", "uptime_s": 5060}, retain=True)
        self.assertFalse(light.light_state("main")["manual_override"])

        # autonomous 模式上报不触发手动覆盖
        self._seed_steady_state("main", "OFF")
        self._send_msg("main_t/status", {"online": True, "state": "ON", "uptime_s": 5060, "mode": "autonomous"})
        self.assertFalse(light.light_state("main")["manual_override"])

        # pulse=True（拍照补光期间心跳）既不改 status 也不触发手动覆盖
        self._seed_steady_state("main", "OFF")
        self._send_msg("main_t/status", {"online": True, "state": "ON", "uptime_s": 5060, "pulse": True})
        self.assertFalse(light.light_state("main")["manual_override"])
        self.assertEqual(light.light_state("main")["status"], "OFF")

    def test_status_heartbeat_detects_legacy_toggle_when_feedback_packet_dropped(self):
        self._seed_steady_state("main", "OFF", uptime_s=5000)
        now = datetime(2026, 10, 26, 22, 0)
        with patch("core.logic.light.datetime") as mock_dt:
            mock_dt.now.return_value = now
            self._send_msg("main_t/status", {"online": True, "state": "ON", "uptime_s": 5060, "mode": "online"})
        ls = light.light_state("main")
        self.assertTrue(ls["manual_override"])
        self.assertEqual(ls["status"], "ON")
        self.assertEqual(ls["manual_override_until"], datetime(2026, 10, 27, 7, 0))

    def test_double_physical_toggle_and_web_cross_toggle(self):
        self._seed_steady_state("main", "OFF")
        t0 = 30000.0
        now = datetime(2026, 10, 26, 22, 0)
        # 1. 插座手动开灯
        light.record_light_feedback("main", "ON", now_ts=t0, now=now)
        ls = light.light_state("main")
        self.assertTrue(ls["manual_override"])
        self.assertEqual(ls["status"], "ON")
        self.assertIsNone(ls["command_target"])

        # 2. 插座再次手动关灯
        light.record_light_feedback("main", "OFF", now_ts=t0 + 2.0, now=now)
        self.assertTrue(ls["manual_override"])
        self.assertEqual(ls["status"], "OFF")
        self.assertIsNone(ls["command_target"])

        # 3. 网页手动开灯 -> 插座确认 -> 插座再手动关灯
        self.assertTrue(light.set_manual_light("main", True, now=now))
        self.assertEqual(ls["status"], "ON")
        self.assertEqual(ls["command_target"], "ON")
        light.record_light_feedback("main", "ON", now_ts=t0 + 5.0, now=now)
        self.assertIsNone(ls["command_target"])

        light.record_light_feedback("main", "OFF", now_ts=t0 + 10.0, now=now)
        self.assertTrue(ls["manual_override"])
        self.assertEqual(ls["status"], "OFF")

    def test_physical_toggle_on_aqua_does_not_affect_main(self):
        self._seed_steady_state("main", "OFF")
        self._seed_steady_state("aqua", "OFF")
        now = datetime(2026, 10, 26, 22, 0)
        with patch("core.logic.light.datetime") as mock_dt:
            mock_dt.now.return_value = now
            self._send_msg("aqua_t", {"information": "n1"})
        self.assertTrue(light.light_state("aqua")["manual_override"])
        self.assertEqual(light.light_state("aqua")["status"], "ON")
        self.assertFalse(light.light_state("main")["manual_override"])
        self.assertEqual(light.light_state("main")["status"], "OFF")

    def test_offline_photo_window_sent_only_to_camera_node_and_refreshed_on_connect(self):
        self.hm.has_any_camera.return_value = True
        self.hm.camera_node_id.return_value = "main"
        config.global_config["auto_light"]["main"]["enabled"] = False
        config.global_config["camera"] = {"fill_light": True}
        config.global_config["daily_photo"] = {"enabled": True, "hour": 10}

        # main（相机节点）即使关闭日常定时补光，仍收到 09:56–10:04 离线拍照补光窗口
        self.mqtt.publish.reset_mock()
        self.assertTrue(light.publish_light_schedule("main"))
        main_topic, main_raw = self.mqtt.publish.call_args.args[:2]
        self.assertEqual(main_topic, "main_t/schedule")
        main_sched = json.loads(main_raw)
        self.assertFalse(main_sched["enabled"])
        self.assertTrue(main_sched["photo_enabled"])
        self.assertEqual((main_sched["photo_on_min"], main_sched["photo_off_min"]), (596, 604))

        # aqua（非相机节点）绝不收到离线拍照补光窗口
        self.mqtt.publish.reset_mock()
        self.assertTrue(light.publish_light_schedule("aqua"))
        aqua_sched = json.loads(self.mqtt.publish.call_args.args[1])
        self.assertFalse(aqua_sched["photo_enabled"])

        # 午夜 0 点跨日窗口：23:56–00:04
        config.global_config["daily_photo"]["hour"] = 0
        self.assertEqual(light.offline_photo_light_window("main"), (1436, 4))

        # 关闭每日照片或关闭拍照补光或无相机时不启用离线拍照窗口
        config.global_config["daily_photo"]["enabled"] = False
        self.assertIsNone(light.offline_photo_light_window("main"))
        config.global_config["daily_photo"]["enabled"] = True
        config.global_config["camera"]["fill_light"] = False
        self.assertIsNone(light.offline_photo_light_window("main"))
        config.global_config["camera"]["fill_light"] = True
        self.hm.has_any_camera.return_value = False
        self.assertIsNone(light.offline_photo_light_window("main"))
        self.hm.has_any_camera.return_value = True

        # 插座重连回报 source="connect" 时立刻补推带最新 epoch 的 schedule
        self.mqtt.publish.reset_mock()
        self._send_msg("main_t", {"information": "f1", "source": "connect"})
        sched_calls = [c for c in self.mqtt.publish.call_args_list if c.args[0] == "main_t/schedule"]
        self.assertEqual(len(sched_calls), 1)
        self.assertTrue(sched_calls[0].kwargs.get("retain"))


if __name__ == "__main__":
    unittest.main()
