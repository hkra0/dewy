"""通用命令行摄像头驱动：任何能把一张图写到指定路径的命令都能接。

USB 摄像头（fswebcam、ffmpeg）、网络摄像头快照（curl）都用这个。
命令里的 {path} 会被替换成目标文件路径。

配置示例：
    [nodes.main.camera]
    driver = "command_camera"
    command = "fswebcam -r 640x480 --no-banner {path}"
    hq_command = "fswebcam -r 1920x1080 --no-banner {path}"
"""

import logging
import os
import shlex
import signal
import subprocess

logger = logging.getLogger(__name__)


class Driver:
    def __init__(self, **kwargs):
        self.command = kwargs.get("command")
        if not self.command:
            raise ValueError("command_camera 需要在配置里给出 command（含 {path} 占位符）")
        # 不单独给高清命令时两档共用一条，只是文件大小没有区别
        self.hq_command = kwargs.get("hq_command", self.command)
        self.timeout = float(kwargs.get("timeout", 30))

    def capture(self, path, hq=False):
        template = self.hq_command if hq else self.command
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        root, ext = os.path.splitext(path)
        partial = f"{root}.part{os.getpid()}{ext}"
        if os.path.exists(partial):
            try:
                os.unlink(partial)
            except OSError:
                pass
        try:
            cmd = template.format(path=shlex.quote(partial))
        except KeyError:
            logger.error("拍照命令模板里有无法识别的占位符（只支持 {path}）: %s", template)
            return False

        proc = None
        try:
            proc = subprocess.Popen(
                cmd, shell=True,
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                start_new_session=True,
            )
            _, stderr = proc.communicate(timeout=self.timeout)
            if proc.returncode != 0:
                err = (stderr or b"").decode("utf-8", errors="replace").strip().splitlines()
                logger.error("拍照失败: %s", err[-1] if err else f"exit {proc.returncode}")
                return False
            if not os.path.exists(partial) or os.path.getsize(partial) <= 0:
                logger.error("拍照失败: 命令退出正常但未生成有效图片")
                return False
            os.replace(partial, path)
            return True
        except subprocess.TimeoutExpired:
            if proc is not None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
            logger.error("拍照超时 (%.1fs)", self.timeout)
            return False
        except OSError as e:
            logger.error("拍照失败: %s", e)
            return False
        finally:
            if os.path.exists(partial):
                try:
                    os.unlink(partial)
                except OSError:
                    pass
