"""树莓派 CSI 摄像头驱动（rpicam-jpeg / libcamera-jpeg）。

分辨率、画质、翻转全部来自 hardware_config，装反了摄像头改配置即可。
命令名也可配：Bullseye 及更早的系统上叫 libcamera-jpeg。

两种拍法：
- `capture()`：起一个拍照进程，拍完退出。
- `capture_with_flash()`：像闪光灯那样只闪一下。相机先起好，再开灯，
  从视频流里取出灯亮之后的第一张完整画面就关灯。
"""

import json
import logging
import os
import select
import subprocess
import time
from collections import deque, namedtuple

from core.logfold import log_failure, log_recovery

logger = logging.getLogger(__name__)

AE_CONVERGED = 2                # libcamera 的 AeState：自动曝光已稳定
FLASH_AMBIENT_FRAMES = 2        # 开灯前先看几帧，取环境照度
FLASH_LIT_RATIO = 0.7           # 比环境多出的照度到了上次的这个比例，就算亮了
FLASH_RISE_RATIO = 1.1          # 还没有上次的记录时：比环境亮这么多倍（再加 10 lux）
FLASH_BRIGHT_LUX = 1500         # 环境已经这么亮，补光灯几乎看不出差别，不必苦等它
FLASH_RESEND_SEC = 1.0          # 这么久还没亮就补发一次开灯（弱 WiFi 丢包）
FLASH_GIVE_UP_SEC = 3.0         # 还不亮就不等了，照常拍一张
FLASH_AMBIENT_DRIFT = 0.15      # 环境光变化超过总照度的这个比例，记住的曝光就不准了
FLASH_LUX_DRIFT = 0.25          # 拍出来的照度偏离这么多，下次重新测光

Frame = namedtuple("Frame", "jpeg meta")
Exposure = namedtuple("Exposure", "shutter gain awb_gains lux ambient")


def _temp_photo_path(path):
    """生成保留扩展名的同目录临时文件路径（rpicam / ffmpeg 按扩展名识别格式）。"""
    root, ext = os.path.splitext(path)
    return f"{root}.part{os.getpid()}{ext}"


class _FrameStream:
    """rpicam-vid 的 MJPEG 流：每帧一张完整 JPEG，外加这一帧的照度、曝光等元数据。

    只在内存里留还没取走的帧，进程随 with 一起结束。
    """

    def __init__(self, args, deadline):
        self._deadline = deadline
        self._jpegs, self._metas = deque(maxlen=16), deque(maxlen=16)
        self._video, self._text = bytearray(), ""
        self._decoder = json.JSONDecoder()
        self._meta_fd, write_fd = os.pipe()
        try:
            # 元数据走单独的管道，与画面分开，不落盘
            self._proc = subprocess.Popen(
                args + ["--metadata", f"/dev/fd/{write_fd}"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, pass_fds=(write_fd,))
        except OSError:
            os.close(self._meta_fd)
            raise
        finally:
            os.close(write_fd)
        self._video_fd = self._proc.stdout.fileno()
        self._open = {self._video_fd, self._meta_fd}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        try:
            if self._proc.poll() is None:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
                    try:
                        self._proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        pass
        except OSError:
            pass
        finally:
            try:
                self._proc.stdout.close()
            except OSError:
                pass
            try:
                os.close(self._meta_fd)
            except OSError:
                pass

    def _parse(self):
        while True:
            soi = self._video.find(b"\xff\xd8")
            if soi < 0:
                if len(self._video) > 2:
                    del self._video[:-1]
                break
            if soi > 0:
                del self._video[:soi]
            end = self._video.find(b"\xff\xd9", 2)
            if end < 0:
                break
            self._jpegs.append(bytes(self._video[:end + 2]))
            del self._video[:end + 2]
        while True:
            self._text = self._text.lstrip(" \r\n\t[,]")
            try:
                meta, end = self._decoder.raw_decode(self._text)
            except ValueError:
                return      # 这一条还没收全
            self._metas.append(meta)
            self._text = self._text[end:]

    def next(self, until=None):
        """下一帧；超时或进程退出返回 None。"""
        limit = self._deadline if until is None else min(until, self._deadline)
        while not (self._jpegs and self._metas):
            wait = limit - time.monotonic()
            if wait <= 0 or not self._open:
                return None
            for fd in select.select(list(self._open), [], [], wait)[0]:
                chunk = os.read(fd, 1 << 20)
                if not chunk:
                    self._open.discard(fd)
                elif fd == self._video_fd:
                    self._video.extend(chunk)
                else:
                    self._text += chunk.decode("utf-8", "replace")
            self._parse()
        return Frame(self._jpegs.popleft(), self._metas.popleft())


class Driver:
    def __init__(self, **kwargs):
        self.command = kwargs.get("command", "rpicam-jpeg")
        # 闪拍用同一套工具里的 vid 命令；设成空字符串即关闭闪拍，退回普通拍法。
        # 自定义命令名里不含 -jpeg / -still 时不盲目复用同一二进制。
        if "flash_command" in kwargs:
            self.flash_command = kwargs["flash_command"]
        elif "-jpeg" in self.command or "-still" in self.command:
            self.flash_command = self.command.replace("-jpeg", "-vid").replace("-still", "-vid")
        else:
            self.flash_command = ""
        self.vflip = kwargs.get("vflip", True)
        self.hflip = kwargs.get("hflip", True)
        self.timeout = kwargs.get("timeout", 20)   # 秒，防止拍照进程挂死拖住整轮

        # 每日照片与 /api/image?hq=1 用高清档，实时预览用低清档
        self.hq = {
            "width": int(kwargs.get("hq_width", 2592)),
            "height": int(kwargs.get("hq_height", 1944)),
            "quality": int(kwargs.get("hq_quality", 90)),
            "timeout_ms": int(kwargs.get("hq_timeout_ms", 2000)),
        }
        self.preview = {
            "width": int(kwargs.get("preview_width", 648)),
            "height": int(kwargs.get("preview_height", 486)),
            "quality": int(kwargs.get("preview_quality", 60)),
            "timeout_ms": int(kwargs.get("preview_timeout_ms", 500)),
        }
        self.extra_args = list(kwargs.get("extra_args", []))
        # 灯亮时的曝光，两档共用。只放内存：重启后第一张重新测光即可
        self._exposure = None
        # 最近一次 capture_with_flash 是否观测到补光灯点亮，供每日照片判断是否需要补拍
        self.last_flash_lit = False

    def _build_args(self, path, profile):
        args = [
            self.command, "-o", path,
            "-t", str(profile["timeout_ms"]),
            "--width", str(profile["width"]),
            "--height", str(profile["height"]),
            "-q", str(profile["quality"]),
            "--nopreview",
        ]
        if self.vflip:
            args.append("--vflip")
        if self.hflip:
            args.append("--hflip")
        return args + self.extra_args

    def capture(self, path, hq=False):
        """拍一张存到 path，返回是否成功（原子写入，失败绝不把旧图当成成功）。"""
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        partial = _temp_photo_path(path)
        if os.path.exists(partial):
            try:
                os.unlink(partial)
            except OSError:
                pass
        args = self._build_args(partial, self.hq if hq else self.preview)
        try:
            res = subprocess.run(
                args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                timeout=self.timeout,
            )
            if res.returncode != 0:
                err = (res.stderr or b"").decode("utf-8", errors="replace").strip().splitlines()
                msg = err[-1] if err else f"exit {res.returncode}"
                logger.error("拍照失败 (%s): %s", self.command, msg)
                return False
            if not os.path.exists(partial) or os.path.getsize(partial) <= 0:
                logger.error("拍照失败 (%s): 未生成有效图片", self.command)
                return False
            os.replace(partial, path)
            return True
        except FileNotFoundError:
            logger.error("找不到拍照命令 %s，请确认已安装或在配置里改 command", self.command)
            return False
        except (OSError, subprocess.TimeoutExpired) as e:
            logger.error("拍照失败 (%s): %s", self.command, e)
            return False
        finally:
            if os.path.exists(partial):
                try:
                    os.unlink(partial)
                except OSError:
                    pass

    # ---- 闪拍 ----

    def _open_stream(self, hq, deadline, exposure=None):
        args = self._build_args("-", self.hq if hq else self.preview)
        args[0] = self.flash_command
        args[args.index("-t") + 1] = "0"        # 一直出帧，由我们决定何时结束
        args += ["--codec", "mjpeg", "--flush"]
        if not hq and "--mode" not in args:
            # 视频流默认挑最接近输出尺寸的低清传感器模式，枝叶边缘全是锯齿；
            # 改读两倍尺寸再由 ISP 缩小
            args += ["--mode", f"{self.preview['width'] * 2}:{self.preview['height'] * 2}"]
        if exposure:
            args += ["--shutter", str(exposure.shutter), "--gain", f"{exposure.gain:.3f}",
                     "--awbgains", ",".join(f"{g:.4f}" for g in exposure.awb_gains)]
        return _FrameStream(args, deadline)

    @staticmethod
    def _wait_lit(stream, light_on, level):
        """开灯，返回灯完全照亮的一帧；一直没亮返回 None。"""
        start = time.monotonic()
        resent = False
        light_on()
        while (now := time.monotonic()) < start + FLASH_GIVE_UP_SEC:
            if not resent and now >= start + FLASH_RESEND_SEC:
                resent = True
                light_on()
            frame = stream.next(until=min(now + 0.2, start + FLASH_GIVE_UP_SEC))
            if frame and frame.meta["Lux"] >= level:
                # 卷帘快门：灯可能在这一帧曝光到一半时才亮，下一帧才是完整的
                return stream.next()
        return None

    @staticmethod
    def _settled(stream, max_wait=3.0):
        """等自动曝光稳定，返回稳定后的第一帧；若始终未收敛则退回最后一帧。"""
        settle_until = time.monotonic() + max_wait
        last = None
        while (frame := stream.next(until=settle_until)) is not None:
            last = frame
            if frame.meta.get("AeState") == AE_CONVERGED:
                return frame
        return last

    def _flash(self, hq, light_on, light_off):
        self.last_flash_lit = False
        deadline = time.monotonic() + self.timeout
        known = self._exposure
        lamp_requested = False

        def _turn_on():
            nonlocal lamp_requested
            lamp_requested = True
            light_on()

        def _turn_off():
            nonlocal lamp_requested
            if lamp_requested:
                lamp_requested = False
                light_off()

        try:
            with self._open_stream(hq, deadline, known) as stream:
                frame = None
                for _ in range(FLASH_AMBIENT_FRAMES):
                    frame = stream.next()
                if not known:
                    frame = self._settled(stream)
                if frame is None:
                    return None
                ambient = frame.meta["Lux"]
                if known and abs(ambient - known.ambient) > FLASH_AMBIENT_DRIFT * known.lux:
                    known = None
                if known:
                    # 看比环境亮了多少，不看总照度：白天环境本身就可能超过总照度的七成，
                    # 那样灯还没亮（或只照亮半张）就会被当成亮了
                    level = ambient + (known.lux - known.ambient) * FLASH_LIT_RATIO
                elif ambient >= FLASH_BRIGHT_LUX:
                    level = 0
                else:
                    level = ambient * FLASH_RISE_RATIO + 10
                frame = self._wait_lit(stream, _turn_on, level)
                if known and frame:
                    _turn_off()
                    self.last_flash_lit = True
                    if abs(frame.meta["Lux"] - known.lux) > FLASH_LUX_DRIFT * known.lux:
                        self._exposure = None
                    return frame.jpeg
            lit = frame is not None

            # 没有可用的曝光记录（或灯没亮）：趁灯亮着重开一次自动曝光。刚启动的
            # 前几帧收敛最快，比在原来的流里等曝光和白平衡慢慢爬过来更快也更准。
            with self._open_stream(hq, deadline) as stream:
                frame = self._settled(stream)
            _turn_off()
            if frame is None:
                return None
            # 明亮环境下 level=0 会立刻取帧：
            # - 缓存 self._exposure 仍严格要求 observed_lit（看到增亮），避免灯损坏时错记环境光曝光；
            # - 但上报给每日照片的 last_flash_lit 在强日光下允许 lit and bright_skip 视作光照充足，
            #   避免正午强光时因为补光增幅 <= 10 lux 误判为“暗图”而反复重拍 3 次。
            bright_skip = (not known) and ambient >= FLASH_BRIGHT_LUX
            observed_lit = lit and (not bright_skip or frame.meta["Lux"] > ambient + 10)
            self.last_flash_lit = bool(observed_lit or (lit and bright_skip))
            if observed_lit:
                meta = frame.meta
                self._exposure = Exposure(
                    meta["ExposureTime"], meta["AnalogueGain"] * meta.get("DigitalGain", 1.0),
                    tuple(meta["ColourGains"]), meta["Lux"], ambient)
                log_recovery(logger, "camera:flash", "✅ 拍照补光已恢复")
            elif not lit:
                log_failure(logger, "camera:flash", "⚠️ 开灯后画面没有变亮，照片可能偏暗")
            return frame.jpeg
        finally:
            _turn_off()

    def capture_with_flash(self, path, light_on, light_off, hq=False):
        """灯只闪一下拍一张，返回是否成功；失败时调用方应退回 capture()。

        light_on / light_off 由调用方给：驱动不知道灯是谁、怎么控制。
        **灯亮没亮看画面，不看插座回报**：实测指令发出 0.07 秒灯就亮了，回报却要
        1.5 秒以上才传回来，等它等于让灯白亮着。灯与植物距离固定，所以记住上次的
        曝光参数直接用，省掉约 1 秒的自动测光；环境光变了会自动重测。
        """
        self.last_flash_lit = False
        if not self.flash_command:
            return False
        try:
            jpeg = self._flash(hq, light_on, light_off)
        except (OSError, KeyError, TypeError) as e:
            logger.warning("闪拍失败，改用普通拍法: %s", e)
            return False
        if not jpeg:
            logger.warning("闪拍没有取到画面，改用普通拍法")
            return False
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        partial = _temp_photo_path(path)
        try:
            with open(partial, "wb") as f:
                f.write(jpeg)
            os.replace(partial, path)
        except OSError as e:
            logger.error("闪拍写入图片失败 (%s): %s", path, e)
            try:
                if os.path.exists(partial):
                    os.unlink(partial)
            except OSError:
                pass
            return False
        return True
