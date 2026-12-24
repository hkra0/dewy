"""闪拍：相机先起好，看到灯亮就取一帧并关灯。

用一个假的 rpicam-vid（下面的脚本）按真实格式吐 MJPEG 与元数据，灯由一个文件的
有无表示，所以跑的是驱动里真实的管道、解析与时序，不需要相机。
"""

import json
import os
import pathlib
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from hardware.drivers import rpicam

FAKE_CAMERA = """#!{python}
import json, os, sys, time
args = sys.argv[1:]
opt = lambda name, default=None: args[args.index(name) + 1] if name in args else default
root = os.path.dirname(os.path.abspath(sys.argv[0]))
scene = json.load(open(os.path.join(root, "scene.json")))
with open(os.path.join(root, "calls.log"), "a") as f:
    f.write(json.dumps(args) + "\\n")
if scene.get("dies"):
    sys.exit(1)
fixed = "--shutter" in args
meta = open(opt("--metadata"), "w")
meta.write("[\\n")
previous = False
for n in range(400):
    lamp = os.path.exists(os.path.join(root, "lamp"))
    lit = scene["ambient"] + (scene["lamp"] if lamp else 0)
    # 灯在曝光到一半时亮起：这一帧只有半张是亮的
    half = lamp and not previous
    lux = lit if not half else scene["ambient"] + scene["lamp"] * 0.8
    previous = lamp
    kind = b"half" if half else b"lit" if lamp else b"dark"
    sys.stdout.buffer.write(b"\\xff\\xd8" + kind + (b"-fixed" if fixed else b"-auto") + b"\\xff\\xd9")
    sys.stdout.buffer.flush()
    meta.write((",\\n" if n else "") + json.dumps({{
        "ExposureTime": 20000, "AnalogueGain": 2.0, "DigitalGain": 1.0, "ColourGains": [1.0, 2.6],
        "Lux": lux, "AeState": 2 if n >= 3 else 1}}, indent=4))
    meta.flush()
    time.sleep(0.01)
"""


class FlashCaptureTest(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.camera = self.root / "fake-vid"
        self.camera.write_text(FAKE_CAMERA.format(python=sys.executable))
        self.camera.chmod(self.camera.stat().st_mode | stat.S_IXUSR)
        self.scene(ambient=40, lamp=600)
        self.photo = self.root / "shots" / "live.jpg"
        self.driver = rpicam.Driver(flash_command=str(self.camera), timeout=10)
        self.events = []
        self.lamp_works = True
        self.log_failure = patch.object(rpicam, "log_failure").start()     # 折叠状态是全局的，别跨用例
        patch.object(rpicam, "FLASH_RESEND_SEC", 0.2).start()
        patch.object(rpicam, "FLASH_GIVE_UP_SEC", 0.5).start()
        self.addCleanup(patch.stopall)

    def scene(self, **values):
        (self.root / "scene.json").write_text(json.dumps(values))

    def light_on(self):
        self.events.append("on")
        if self.lamp_works:
            (self.root / "lamp").touch()

    def light_off(self):
        self.events.append("off")
        (self.root / "lamp").unlink(missing_ok=True)

    def shoot(self, hq=False):
        """拍一张，返回照片内容（失败为 None）。"""
        self.events.clear()
        (self.root / "calls.log").unlink(missing_ok=True)
        ok = self.driver.capture_with_flash(str(self.photo), self.light_on, self.light_off, hq=hq)
        return self.photo.read_bytes()[2:-2].decode() if ok else None

    @property
    def calls(self):
        return [json.loads(line) for line in (self.root / "calls.log").read_text().splitlines()]

    def test_first_shot_meters_with_the_light_on(self):
        self.assertEqual(self.shoot(), "lit-auto")
        self.assertEqual(self.events, ["on", "off"])
        self.assertEqual(self.driver._exposure.shutter, 20000)

    def test_later_shots_reuse_the_exposure_and_flash_briefly(self):
        self.shoot()
        self.assertEqual(self.shoot(), "lit-fixed")
        self.assertEqual(self.events, ["on", "off"])
        self.assertEqual(len(self.calls), 1)        # 不再另起一次测光
        args = self.calls[0]
        self.assertEqual(args[args.index("--shutter") + 1], "20000")
        self.assertEqual(args[args.index("--awbgains") + 1], "1.0000,2.6000")

    def test_preview_and_hq_share_the_exposure(self):
        self.shoot()
        self.assertEqual(self.shoot(hq=True), "lit-fixed")
        args = self.calls[0]
        self.assertEqual(args[args.index("--width") + 1], "2592")
        self.assertNotIn("--mode", args)

    def test_preview_reads_the_sensor_at_twice_the_size(self):
        self.shoot()
        args = self.calls[0]
        self.assertEqual(args[args.index("--mode") + 1], "1296:972")

    def test_user_supplied_sensor_mode_wins(self):
        self.driver.extra_args = ["--mode", "640:480"]
        self.shoot()
        self.assertEqual(self.calls[0].count("--mode"), 1)

    def test_changed_ambient_light_is_metered_again(self):
        self.shoot()
        self.scene(ambient=400, lamp=600)           # 天亮了
        self.assertEqual(self.shoot(), "lit-auto")
        self.assertEqual(self.driver._exposure.ambient, 400)

    def test_night_exposure_never_overexposes_a_brighter_scene(self):
        self.scene(ambient=0, lamp=600)
        self.shoot()
        self.scene(ambient=90, lamp=600)            # 亮得不多：沿用，最多偏亮 15%
        self.assertEqual(self.shoot(), "lit-fixed")
        self.scene(ambient=100, lamp=600)           # 再亮就重新测光
        self.assertEqual(self.shoot(), "lit-auto")

    def test_bright_daylight_still_waits_for_the_lamp(self):
        # 环境光占了总照度的大半时，也不能在灯亮之前就取画面
        for ambient in (1450, 3000):
            with self.subTest(ambient=ambient):
                self.scene(ambient=ambient, lamp=600)
                self.driver._exposure = None
                self.shoot()

                def slow_light_on():
                    self.events.append("on")
                    timer = threading.Timer(0.07, (self.root / "lamp").touch)
                    timer.start()
                    self.addCleanup(timer.join)

                with patch.object(self, "light_on", slow_light_on):
                    self.assertEqual(self.shoot(), "lit-fixed")

    def test_dead_lamp_in_daylight_is_metered_for_daylight(self):
        self.scene(ambient=2000, lamp=600)
        self.shoot()
        self.lamp_works = False
        self.assertEqual(self.shoot(), "dark-auto")

    def test_changed_lamp_is_metered_again_next_time(self):
        self.shoot()
        self.scene(ambient=40, lamp=1200)           # 换了更亮的灯
        self.assertEqual(self.shoot(), "lit-fixed")
        self.assertIsNone(self.driver._exposure)
        self.assertEqual(self.shoot(), "lit-auto")

    def test_dead_lamp_still_yields_a_photo_and_is_not_remembered(self):
        self.lamp_works = False
        self.assertEqual(self.shoot(), "dark-auto")
        self.log_failure.assert_called_once()
        self.assertEqual(self.events, ["on", "on", "off"])      # 补发过一次
        self.assertIsNone(self.driver._exposure)
        self.lamp_works = True
        self.assertEqual(self.shoot(), "lit-auto")

    def test_lamp_failure_keeps_the_known_exposure(self):
        self.shoot()
        known = self.driver._exposure
        self.lamp_works = False
        self.assertEqual(self.shoot(), "dark-auto")
        self.assertEqual(self.driver._exposure, known)

    def test_bright_room_does_not_wait_for_a_visible_flash(self):
        patch.object(rpicam, "FLASH_GIVE_UP_SEC", 30).start()
        self.scene(ambient=9000, lamp=100)
        started = time.monotonic()
        self.assertIsNotNone(self.shoot())
        self.assertIsNotNone(self.shoot())
        self.assertLess(time.monotonic() - started, 5)

    def test_camera_that_exits_reports_failure(self):
        self.scene(ambient=40, lamp=600, dies=True)
        self.assertIsNone(self.shoot())
        self.assertFalse(self.photo.exists())

    def test_missing_command_reports_failure(self):
        self.driver.flash_command = str(self.root / "nope")
        self.assertIsNone(self.shoot())
        self.assertEqual(self.events, [])

    def test_flash_can_be_disabled(self):
        self.driver.flash_command = ""
        self.assertIsNone(self.shoot())
        self.assertFalse((self.root / "calls.log").exists())

    def test_no_file_descriptors_leak(self):
        self.shoot()
        fd_dir = "/dev/fd"
        before = len(os.listdir(fd_dir))
        for _ in range(3):
            self.shoot()
        self.assertEqual(len(os.listdir(fd_dir)), before)

    def test_flash_command_follows_the_still_command(self):
        self.assertEqual(rpicam.Driver().flash_command, "rpicam-vid")
        self.assertEqual(rpicam.Driver(command="libcamera-jpeg").flash_command, "libcamera-vid")


if __name__ == "__main__":
    unittest.main()
