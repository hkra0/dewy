"""拍照的唯一入口：独占相机 → 点亮补光灯并等它真的亮 → 拍 → 关灯。

实时预览、高清抓拍、每日照片、手动重拍都走这里。顺序不能换：

- **先拿 camera_lock 再开灯**。反过来的话，另一张正在拍时这边的灯会先闪完，
  等轮到自己曝光时灯早灭了。
- **灯一直亮到拍完**，而不是"亮 N 秒"。相机进程的启动时间不可预知：
  Pi Zero 2 W 上热启动约 1.2 秒，页缓存被挤掉之后的冷启动要慢得多，
  任何写死的秒数都只是在赌它够快。
"""

import logging
import os

import core.state as state
from core.logic.light import fill_light_during_capture

logger = logging.getLogger(__name__)


def capture_photo(path, hq=False, requested_at=None):
    """拍一张存到 path，返回是否得到了照片。

    requested_at：请求到达的时刻（time.time()）。排队等相机期间若已有别的请求
    拍好了同一张，就直接复用——页面冷启动时两个客户端同时要预览图很常见，
    没必要让灯连闪两次。每日照片这类必须亲自拍的场景不要传。
    """
    camera = state.hardware_manager.get_camera()
    if camera is None:
        logger.error("未配置任何相机，无法拍照")
        return False

    with state.camera_lock:
        if (requested_at is not None and os.path.exists(path)
                and os.path.getmtime(path) >= requested_at):
            return True
        # 拍摄期间 /api/light 会挡掉对这盏灯的手动切换
        state.camera_in_progress = True
        try:
            with fill_light_during_capture():
                return bool(camera.capture(path, hq=hq))
        finally:
            state.camera_in_progress = False
