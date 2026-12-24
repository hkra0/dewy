"""拍照相关设置：补光开关、配置段合并、重拍的覆盖语义。

这三件事都只在真机上才看得出问题（灯没亮、配置段被吃掉、照片没被覆盖），
所以用本包 __init__ 装好的桩把它们钉在单元测试里。
"""

import contextlib
import importlib.util
import os
import pathlib
import tempfile
import threading
import time
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

import core.config as config   # 桩
import core.state as state     # 桩
from core.logic import camera as camera_logic
from core.logic import capabilities, light, photo

# merge_defaults 测的正是 core/config.py 本身，桩上没有实现。绕开 sys.modules
# 单独加载一份真实模块——它只在 load/save 时用到 core.state.CONFIG_FILE，
# 而这里只调用纯函数 merge_defaults，不碰磁盘。
_spec = importlib.util.spec_from_file_location(
    "tests._real_core_config",
    pathlib.Path(__file__).resolve().parent.parent / "core" / "config.py",
)
real_config = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(real_config)


def photo_config(camera=None, **overrides):
    """一份可用的配置，字段与 DEFAULT_CONFIG 对齐。"""
    cfg = {
        "auto_light": {"main": {"enabled": True, "actuator_id": "light"}},
        "camera": {"fill_light": True},
        "daily_photo": {"enabled": True, "hour": 12, "disk_limit_free_gb": 20},
    }
    cfg["daily_photo"].update(overrides)
    if camera:
        cfg["camera"].update(camera)
    return cfg


class FakePlug:
    """会回报状态的补光插座：收到指令后像真插座那样经 MQTT 回报开关态。"""

    def __init__(self, node_id="main", acks=True):
        self.node_id, self.acks, self.lit, self.log = node_id, acks, False, []

    def trigger(self, node_id, actuator_id, **kwargs):
        self.log.append((node_id, actuator_id,
                         "pulse" if "duration" in kwargs else ("on" if kwargs["state"] else "off")))
        self.lit = kwargs.get("state", True)
        if self.acks:
            light.record_light_feedback(node_id, "ON" if self.lit else "OFF")
        return True

    @property
    def actions(self):
        return [entry[2] for entry in self.log]


class FillLightDuringCaptureTest(unittest.TestCase):
    """core.logic.light.fill_light_for_capture —— 拍照期间借用的补光灯。"""

    def setUp(self):
        config.global_config = photo_config()

        self.plug = FakePlug()
        self.hm = MagicMock()
        self.hm.camera_node_id.return_value = "main"
        self.hm.trigger_actuator.side_effect = self.plug.trigger
        state.hardware_manager = self.hm
        state.global_mqtt_client = MagicMock()
        state.lights = {}
        light.light_state("main").update(status="OFF", last_feedback_at=1.0)

        # 等待时长不是这里要验证的东西，别让测试真的干等
        self.sleep = patch.object(light.time, "sleep").start()
        patch.object(light, "FILL_LIGHT_ACK_TIMEOUT_SEC", 0.01).start()
        self.addCleanup(patch.stopall)

    def tearDown(self):
        config.global_config = {}

    def shoot(self):
        """按普通拍法进出一次补光，返回 (是否借到灯, 曝光那一刻灯是否亮着)。"""
        with light.fill_light_for_capture() as lamp:
            if lamp:
                lamp.on_and_wait()
            return lamp is not None, self.plug.lit

    def test_light_stays_on_until_the_capture_is_done(self):
        self.assertEqual(self.shoot(), (True, True))
        self.assertEqual(self.plug.actions, ["pulse", "off"])
        self.assertFalse(self.plug.lit)

    def test_failsafe_outlasts_ack_wait_and_camera_timeout(self):
        # 插座自己的计时只是兜底，必须比最慢的一次拍摄还长，否则又回到"灯先灭"；
        # 同时不能超过插座固件的 30 秒上限，超了会被悄悄截短。
        from hardware.drivers.rpicam import Driver
        worst = 2.0 * light.FILL_LIGHT_ATTEMPTS + light.FILL_LIGHT_SETTLE_SEC + Driver().timeout
        self.shoot()
        sent = self.hm.trigger_actuator.call_args_list[0].kwargs["duration"]
        self.assertGreater(sent, worst)
        self.assertLessEqual(sent, 30)
        self.assertIsInstance(sent, int)    # 固件按整数解析 c1=<秒>

    def test_waits_for_a_late_ack(self):
        # 弱 WiFi：指令发出一会儿之后灯才真的亮。没等到就开拍正是要修的毛病
        self.plug.acks = False
        patch.object(light, "FILL_LIGHT_ACK_TIMEOUT_SEC", 5.0).start()
        timer = threading.Timer(0.05, light.record_light_feedback, args=("main", "ON"))
        with patch.object(self.plug, "trigger", side_effect=self.plug.trigger):
            timer.start()
            started = time.monotonic()
            self.shoot()
        self.assertGreaterEqual(time.monotonic() - started, 0.04)
        self.assertEqual(self.plug.actions, ["pulse", "off"])

    def test_missing_ack_resends_once_and_still_captures(self):
        self.plug.acks = False
        self.assertEqual(self.shoot(), (True, True))
        self.assertEqual(self.plug.actions, ["pulse", "pulse", "off"])

    def test_stale_on_report_does_not_count_as_an_ack(self):
        self.plug.acks = False
        light._note_reported(light.light_state("main"), "ON", 1.0)
        self.shoot()
        self.assertEqual(self.plug.actions.count("pulse"), 2)

    def test_offline_plug_is_not_waited_for(self):
        self.plug.acks = False
        light.light_state("main")["lwt_online"] = False
        self.shoot()
        self.assertEqual(self.plug.actions, ["pulse", "off"])
        self.sleep.assert_not_called()

    def test_relay_without_feedback_gets_a_fixed_wait(self):
        self.plug.acks = False
        light.light_state("main")["last_feedback_at"] = None
        self.shoot()
        self.sleep.assert_called_once_with(light.FILL_LIGHT_BLIND_WAIT_SEC)

    def test_light_is_turned_off_even_if_the_camera_fails(self):
        with self.assertRaises(RuntimeError):
            with light.fill_light_for_capture() as lamp:
                lamp.on()
                raise RuntimeError("camera died")
        self.assertEqual(self.plug.actions, ["pulse", "off"])

    def test_schedule_turning_on_mid_capture_keeps_the_light(self):
        with light.fill_light_for_capture() as lamp:
            lamp.on()
            light.light_state("main")["status"] = "ON"      # 定时器到点开灯
        self.assertEqual(self.plug.actions, ["pulse"])

    def test_unknown_state_is_left_for_the_plug_to_restore(self):
        # 服务刚启动、还不知道灯原本亮没亮：擅自关掉可能关掉一盏本来开着的灯
        light.light_state("main")["status"] = "--"
        self.shoot()
        self.assertEqual(self.plug.actions, ["pulse"])

    def test_setting_off_skips_the_light(self):
        config.global_config = photo_config(camera={"fill_light": False})
        self.assertEqual(self.shoot()[0], False)
        self.assertEqual(self.plug.log, [])

    def test_missing_key_or_section_defaults_to_on(self):
        # 老配置文件里没有 fill_light 字段、甚至没有整个 camera 段
        del config.global_config["camera"]["fill_light"]
        self.assertTrue(self.shoot()[0])
        del config.global_config["camera"]
        self.assertTrue(self.shoot()[0])

    def test_already_on_light_is_left_alone(self):
        light.light_state("main")["status"] = "ON"
        self.assertEqual(self.shoot()[0], False)
        self.assertEqual(self.plug.log, [])

    def test_no_mqtt_client_skips_the_light(self):
        state.global_mqtt_client = None
        self.assertEqual(self.shoot()[0], False)
        self.assertEqual(self.plug.log, [])

    def test_reports_during_capture_do_not_change_the_user_facing_state(self):
        # 灯会自己灭，期间插座回报的 ON 不是用户的意图
        with light.fill_light_for_capture() as lamp:
            lamp.on()
            light.record_light_feedback("main", "ON")
            self.assertEqual(light.light_state("main")["status"], "OFF")

    def test_hardware_failure_does_not_raise(self):
        # 补光失败只是照片偏暗，不该让拍照整个失败
        self.hm.trigger_actuator.side_effect = RuntimeError("mqtt down")
        self.assertEqual(self.shoot(), (True, False))
        self.assertEqual(light.light_state("main")["ignore_feedback_until"], 0)

    def test_flash_turns_off_early_and_only_once(self):
        # 相机取到画面就关灯，不等文件写完；退出时不该再关一次
        with light.fill_light_for_capture() as lamp:
            lamp.on()
            lamp.off()
            self.assertFalse(self.plug.lit)
        self.assertEqual(self.plug.actions, ["pulse", "off"])

    def test_unused_light_is_not_touched(self):
        with light.fill_light_for_capture():
            pass
        self.assertEqual(self.plug.log, [])

    def test_late_report_after_a_flash_is_not_taken_as_user_intent(self):
        # 实测弱 WiFi 下"已亮"的回报最晚 6 秒才到，那时灯早关了
        with light.fill_light_for_capture() as lamp:
            lamp.on()
        light.record_light_feedback("main", "ON", time.time() + 6)
        self.assertEqual(light.light_state("main")["status"], "OFF")

    def test_flash_failsafe_covers_waiting_and_metering(self):
        from hardware.drivers import rpicam
        self.assertGreater(light.FLASH_FAILSAFE_SEC, rpicam.FLASH_GIVE_UP_SEC + 3)

    def test_uses_the_light_on_the_camera_node(self):
        # 点的是相机所在节点的灯，执行器 id 取该节点的配置
        self.hm.camera_node_id.return_value = "sub1"
        config.global_config["auto_light"]["sub1"] = {"actuator_id": "grow_lamp"}
        light.light_state("sub1").update(status="OFF", last_feedback_at=1.0)
        self.shoot()
        self.assertEqual({entry[:2] for entry in self.plug.log}, {("sub1", "grow_lamp")})

    def test_another_nodes_light_is_never_used(self):
        # 相机节点没灯时宁可不补光，也不能去点别的植物（鱼缸）上的灯
        self.hm.camera_node_id.return_value = "sub1"
        self.assertEqual(self.shoot()[0], False)
        self.assertEqual(self.plug.log, [])

    def test_default_camera_lights_main(self):
        # 没声明相机时用的是树莓派自己的默认相机
        self.hm.camera_node_id.return_value = None
        self.shoot()
        self.assertEqual(self.plug.log[0][:2], ("main", "light"))


class CapturePhotoTest(unittest.TestCase):
    """core.logic.camera.capture_photo —— 所有拍摄路径共用的入口。"""

    def setUp(self):
        self.events = []
        state.camera_lock = threading.Lock()
        state.camera_in_progress = False
        # 只实现 capture 的相机（USB / 网络摄像头）；闪拍的用例自己加上 capture_with_flash
        self.camera = MagicMock(spec=["capture"])
        self.camera.capture.side_effect = self._capture
        state.hardware_manager = MagicMock()
        state.hardware_manager.get_camera.return_value = self.camera

        @contextlib.contextmanager
        def fake_light():
            self.assertTrue(state.camera_lock.locked(), "必须先独占相机再开灯")
            self.lamp = MagicMock(offline=False)
            self.lamp.on_and_wait.side_effect = lambda: self.events.append("light on")
            yield self.lamp
            self.events.append("light off")

        patch.object(camera_logic, "fill_light_for_capture", fake_light).start()
        self.addCleanup(patch.stopall)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "live.jpg")

    def _capture(self, path, hq=False):
        self.events.append("shoot")
        self.assertTrue(state.camera_in_progress)
        pathlib.Path(path).write_bytes(b"jpg")
        return True

    def test_light_wraps_the_exposure(self):
        self.assertTrue(camera_logic.capture_photo(self.path))
        self.assertEqual(self.events, ["light on", "shoot", "light off"])
        self.assertFalse(state.camera_in_progress)

    def _with_flash(self, result):
        self.camera.capture_with_flash = MagicMock(return_value=result)

    def test_flash_capable_camera_controls_the_light_itself(self):
        self._with_flash(True)
        self.assertTrue(camera_logic.capture_photo(self.path, hq=True))
        self.camera.capture_with_flash.assert_called_once_with(
            self.path, self.lamp.on, self.lamp.off, hq=True)
        self.assertEqual(self.events, ["light off"])

    def test_failed_flash_falls_back_to_a_normal_capture(self):
        self._with_flash(False)
        self.assertTrue(camera_logic.capture_photo(self.path))
        self.assertEqual(self.events, ["light on", "shoot", "light off"])

    def test_no_flash_when_the_plug_is_known_offline(self):
        self._with_flash(True)

        @contextlib.contextmanager
        def offline_lamp():
            yield MagicMock(offline=True)

        with patch.object(camera_logic, "fill_light_for_capture", offline_lamp):
            self.assertTrue(camera_logic.capture_photo(self.path))
        self.camera.capture_with_flash.assert_not_called()
        self.assertEqual(self.events, ["shoot"])

    def test_no_flash_without_a_light(self):
        self._with_flash(True)
        with patch.object(camera_logic, "fill_light_for_capture",
                          lambda: contextlib.nullcontext(None)):
            self.assertTrue(camera_logic.capture_photo(self.path))
        self.camera.capture_with_flash.assert_not_called()

    def test_flag_and_lock_are_released_on_failure(self):
        self.camera.capture.side_effect = RuntimeError("boom")
        with self.assertRaises(RuntimeError):
            camera_logic.capture_photo(self.path)
        self.assertFalse(state.camera_in_progress)
        self.assertFalse(state.camera_lock.locked())

    def test_concurrent_previews_share_one_photo(self):
        # 页面冷启动时两个客户端同时要预览：后一个排到队时前一个刚拍好，直接复用
        requested = time.time()
        camera_logic.capture_photo(self.path, requested_at=requested)
        camera_logic.capture_photo(self.path, requested_at=requested)
        self.assertEqual(self.events.count("shoot"), 1)

    def test_old_photo_is_not_reused(self):
        pathlib.Path(self.path).write_bytes(b"old")
        os.utime(self.path, (1000, 1000))
        camera_logic.capture_photo(self.path, requested_at=time.time())
        self.assertEqual(self.events.count("shoot"), 1)

    def test_missing_camera_reports_failure(self):
        state.hardware_manager.get_camera.return_value = None
        self.assertFalse(camera_logic.capture_photo(self.path))
        self.assertEqual(self.events, [])


class MergeDefaultsTest(unittest.TestCase):
    """core.config.merge_defaults —— 前端只提交它渲染的那几段。"""

    def test_missing_section_is_restored(self):
        # 这是真实的失败路径：设置页不提交 daily_photo 时，后台循环下一轮
        # 读 config["daily_photo"] 会 KeyError，而且要重启才恢复
        cfg = real_config.merge_defaults({"auto_water": {"enabled": False}})
        self.assertIn("daily_photo", cfg)
        self.assertTrue(cfg["daily_photo"]["enabled"])

    def test_missing_subkey_is_restored(self):
        cfg = real_config.merge_defaults({"daily_photo": {"enabled": False}})
        self.assertEqual(cfg["daily_photo"]["disk_limit_free_gb"], 20)

    def test_camera_section_is_restored(self):
        cfg = real_config.merge_defaults({"daily_photo": {"enabled": False}})
        self.assertTrue(cfg["camera"]["fill_light"])

    def test_provided_values_win(self):
        cfg = real_config.merge_defaults({"daily_photo": {"hour": 6}, "camera": {"fill_light": False}})
        self.assertEqual(cfg["daily_photo"]["hour"], 6)
        self.assertFalse(cfg["camera"]["fill_light"])

    def test_restored_section_does_not_alias_the_defaults(self):
        # 浅拷贝的话，改一次配置就把 DEFAULT_CONFIG 本身改了
        cfg = real_config.merge_defaults({})
        cfg["daily_photo"]["hour"] = 3
        self.assertEqual(real_config.DEFAULT_CONFIG["daily_photo"]["hour"], 12)

    def test_unknown_keys_are_preserved(self):
        cfg = real_config.merge_defaults({"custom": {"x": 1}})
        self.assertEqual(cfg["custom"], {"x": 1})

    def test_fill_light_defaults_to_on(self):
        self.assertTrue(real_config.DEFAULT_CONFIG["camera"]["fill_light"])

    def test_fill_light_is_not_scoped_to_the_daily_photo(self):
        # 补光对实时预览与高清抓拍同样生效，放回 daily_photo 段就名不副实了
        self.assertNotIn("fill_light", real_config.DEFAULT_CONFIG["daily_photo"])


class NodeCapabilitiesTest(unittest.TestCase):
    """core.logic.node_capabilities —— 前端据此决定显示哪些卡片与页签。"""

    def setUp(self):
        config.global_config = photo_config()
        config.global_config["auto_water"] = {"main": {"actuator_id": "pump"}}

        self.hm = MagicMock()
        self.hm.actuators = {"main": {"pump": object(), "light": object()}}
        self.hm.has_camera.return_value = True
        self.hm.calibratable_sensors.return_value = {}
        state.hardware_manager = self.hm

    def tearDown(self):
        config.global_config = {}

    def caps(self):
        return capabilities.node_capabilities("main")

    def test_actuator_ids_come_from_the_config(self):
        self.assertTrue(self.caps()["pump"])
        config.global_config["auto_water"]["main"]["actuator_id"] = "pump_b"
        self.assertFalse(self.caps()["pump"])
        self.assertTrue(self.caps()["light"])
        config.global_config["auto_light"]["main"]["actuator_id"] = "grow_lamp"
        self.assertFalse(self.caps()["light"])

    def test_light_is_per_node(self):
        # aqua 挂了灯不代表 main 有灯，反之亦然
        self.hm.actuators["aqua"] = {"light": object()}
        config.global_config["auto_light"]["aqua"] = {"actuator_id": "light"}
        self.assertTrue(capabilities.node_capabilities("aqua")["light"])
        del config.global_config["auto_light"]["main"]
        self.assertFalse(self.caps()["light"])

    def test_daily_photo_needs_both_a_camera_and_the_switch(self):
        self.assertTrue(self.caps()["daily_photo"])

    def test_disabling_the_switch_drops_the_capability(self):
        # 关掉每日照片，前端的"照片"子页签也一起收起来
        config.global_config["daily_photo"]["enabled"] = False
        self.assertFalse(self.caps()["daily_photo"])

    def test_disabling_the_switch_keeps_the_camera(self):
        # 实时预览与高清抓拍不受每日照片开关影响，两个能力位必须分开
        config.global_config["daily_photo"]["enabled"] = False
        self.assertTrue(self.caps()["camera"])

    def test_no_camera_means_no_daily_photo(self):
        self.hm.has_camera.return_value = False
        caps = self.caps()
        self.assertFalse(caps["camera"])
        self.assertFalse(caps["daily_photo"])

    def test_soil_calibration_needs_a_calibratable_sensor(self):
        self.assertFalse(self.caps()["soil_calibration"])
        self.hm.calibratable_sensors.return_value = {"soil": object()}
        self.assertTrue(self.caps()["soil_calibration"])

    def test_soil_calibration_ignores_the_enabled_switch(self):
        # 关掉自动校准不该让这张设置卡自己消失——否则关掉之后无法再打开它。
        # 能力位只看硬件是否支持校准，不看用户是否启用了它。
        self.hm.calibratable_sensors.return_value = {"soil": object()}
        config.global_config["soil_calibration"] = {"enabled": False}
        self.assertTrue(self.caps()["soil_calibration"])


class DailyPhotoCaptureTest(unittest.TestCase):
    """core.logic.photo.daily_photo_capture —— force 的跳过与覆盖语义。"""

    def setUp(self):
        config.global_config = photo_config(hour=12)
        state.hardware_manager = MagicMock()

        self.db = patch.object(photo, "db").start()
        self.capture_photo = patch.object(photo, "capture_photo", return_value=True).start()
        patch.object(photo, "cleanup_old_photos").start()
        self.os = patch.object(photo, "os").start()
        self.addCleanup(patch.stopall)
        self.os.path.join.side_effect = lambda *a: "/".join(a)
        self.os.path.exists.return_value = True
        self.os.path.getsize.return_value = 4096

    def tearDown(self):
        config.global_config = {}

    def capture(self, hour, force=False):
        with patch.object(photo, "datetime") as dt:
            dt.now.return_value = datetime(2026, 8, 2, hour, 0)
            return photo.daily_photo_capture(force=force)

    def test_before_the_configured_hour_nothing_happens(self):
        self.db.photo_exists.return_value = False
        self.assertFalse(self.capture(hour=9))
        self.capture_photo.assert_not_called()

    def test_existing_photo_is_not_retaken_by_the_scheduler(self):
        self.db.photo_exists.return_value = True
        self.assertFalse(self.capture(hour=13))
        self.capture_photo.assert_not_called()

    def test_force_ignores_the_configured_hour(self):
        self.db.photo_exists.return_value = False
        self.assertTrue(self.capture(hour=3, force=True))
        self.capture_photo.assert_called_once()

    def test_force_overwrites_an_existing_photo(self):
        self.db.photo_exists.return_value = True
        self.assertTrue(self.capture(hour=13, force=True))
        # upsert 而非 insert：insert 撞 UNIQUE 会被 DAL 静默吞掉，
        # 文件换了、记录里的体积和时间戳还是旧的，前端缩略图缓存不失效
        self.db.upsert_photo.assert_called_once()
        self.db.insert_photo.assert_not_called()

    def test_scheduled_capture_still_uses_plain_insert(self):
        self.db.photo_exists.return_value = False
        self.assertTrue(self.capture(hour=13))
        self.db.insert_photo.assert_called_once()
        self.db.upsert_photo.assert_not_called()

    def test_missing_camera_reports_failure(self):
        self.db.photo_exists.return_value = False
        self.capture_photo.return_value = False
        self.assertFalse(self.capture(hour=13, force=True))

    def test_camera_exception_reports_failure(self):
        self.db.photo_exists.return_value = False
        self.capture_photo.side_effect = RuntimeError("boom")
        self.assertFalse(self.capture(hour=13, force=True))


if __name__ == "__main__":
    unittest.main()
