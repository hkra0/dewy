"""拍照的唯一入口：独占相机 → 借用补光灯 → 拍 → 关灯。

实时预览、高清抓拍、每日照片、手动重拍都走这里。两种补光方式：

- **闪拍**（驱动实现了 `capture_with_flash`，内置的 rpicam 就是）：相机先起好，
  再开灯，看到画面亮了立刻取一帧并关灯，灯只闪一下。
- **普通拍法**（其它相机，或闪拍失败时的退路）：开灯 → 等插座回报已亮 → 拍 → 关灯。

不论哪种，**都要先拿 camera_lock 再开灯**，否则排队的那次会对着别人的曝光白闪一下；
也**都不能写死"亮 N 秒"**：相机的启动时间不可预知，冷启动时必然是灯先灭。
"""

import logging
import os

import core.config as config
import core.state as state
from core.logic.light import (
    capture_light_node,
    fill_light_for_capture,
    light_config,
    light_state,
)

logger = logging.getLogger(__name__)


def capture_photo(path, hq=False, requested_at=None, status_out=None):
    """拍一张存到 path，返回是否得到了照片。

    requested_at：请求到达的时刻（time.time()）。排队等相机期间若已有别的请求
    拍好了同一张，就直接复用——页面冷启动时两个客户端同时要预览图很常见，
    没必要让灯连闪两次。每日照片这类必须亲自拍的场景不要传。

    status_out：可选 dict，若传入则写入 {"lit": bool} 表示本次拍摄是否满足补光预期
    （无需补光或灯已常亮时为 True；需补光但 MQTT 断开/插座离线/未观察到点亮时为 False）。
    """
    camera = state.hardware_manager.get_camera()
    if camera is None:
        logger.error("未配置任何相机，无法拍照")
        return False

    with state.camera_lock:
        if (requested_at is not None and os.path.exists(path)
                and os.path.getmtime(path) >= requested_at):
            if isinstance(status_out, dict):
                status_out["lit"] = True
            return True
        # 拍摄期间 /api/light 会挡掉对这盏灯的手动切换
        state.camera_in_progress = True
        try:
            node_id = capture_light_node()
            fill_enabled = bool(config.global_config.get("camera", {}).get("fill_light", True))
            has_light = light_config(node_id) is not None
            already_on = has_light and light_state(node_id)["status"] == "ON"
            needs_fill = fill_enabled and has_light and not already_on

            with fill_light_for_capture() as lamp:
                if lamp:
                    flash = getattr(camera, "capture_with_flash", None)
                    if flash and not lamp.offline and flash(path, lamp.on, lamp.off, hq=hq):
                        if isinstance(status_out, dict):
                            status_out["lit"] = bool(getattr(camera, "last_flash_lit", True))
                        return True
                    lamp.on_and_wait()
                    ok = bool(camera.capture(path, hq=hq))
                    if isinstance(status_out, dict):
                        status_out["lit"] = bool(getattr(lamp, "lit_confirmed", True))
                    return ok
                ok = bool(camera.capture(path, hq=hq))
                if isinstance(status_out, dict):
                    # 需要补光但 fill_light_for_capture() 返回 None（例如 MQTT 断开）→ 标记未补光
                    status_out["lit"] = not needs_fill
                return ok
        finally:
            state.camera_in_progress = False
