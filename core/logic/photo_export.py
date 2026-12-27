"""每日照片延时视频 (MP4) 与动图 (GIF) 流式合成与导出。

设计考量：
1. 树莓派 Zero 2 W 内存仅 512MB，本模块自身**绝不在顶层导入 Pillow**；
   生产后台导出在短生命周期独立子进程（`core.logic._export_worker`）中执行，
   任务结束立即退出，内核 100% 回收 Pillow / FreeType / 像素缓冲与 glibc arena，
   常驻服务进程全天候零图像库内存占用。
2. 编码生成标准 H.264 MP4（yuv420p + faststart），全平台原生硬件解码，体积小。
3. GIF 导出采用两遍临时流生成调色板并封顶分辨率，防止 `split+palettegen`
   在 512MB 树莓派上缓存全部解码帧引发 OOM。
4. 后台异步导出提供实时进度查询与防重入互斥，完成后暂存在树莓派上，次日自动清理。
"""

from datetime import datetime
import hashlib
import json
import logging
import os
import select
import signal
import subprocess
import sys
import threading
import time
from typing import Callable, Optional, List, Tuple, Dict, Any

import core.state as state
import core.database as db
from core.logic._export_worker import (
    _draw_watermark,
    _process_frame,
    encode_selected_frames,
)

logger = logging.getLogger(__name__)

# 最大合成帧数（与前端保持一致：120 帧，超过时均匀抽样保留起止）
DEFAULT_MAX_FRAMES = 120

# 任务状态锁与全局状态
_task_lock = threading.Lock()
_export_state: Dict[str, Any] = {
    "status": "idle",  # "idle" | "running" | "completed" | "failed"
    "progress": {"current": 0, "total": 0, "percent": 0},
    "filename": "",
    "file_path": "",
    "file_size": 0,
    "created_at": 0.0,
    "format": "",
    "quality": "",
    "error": None,
}


def select_frames(photos: List[Tuple[str, str]], max_frames: int = DEFAULT_MAX_FRAMES) -> List[Tuple[str, str]]:
    """超过上限时均匀抽样，并保证首尾两帧一定入选。

    photos: 列表，每个元素为 (date_str, filename)
    """
    if len(photos) <= max_frames:
        return photos
    step = (len(photos) - 1) / (max_frames - 1)
    picked = []
    for i in range(max_frames):
        picked.append(photos[round(i * step)])
    return picked


def clean_expired_exports():
    """清理前一天及更早的导出缓存文件（次日删除）。"""
    try:
        if not os.path.exists(state.EXPORT_CACHE_DIR):
            return
        today = datetime.now().date()
        for f in os.listdir(state.EXPORT_CACHE_DIR):
            if f.startswith("."):
                continue
            fpath = os.path.join(state.EXPORT_CACHE_DIR, f)
            if os.path.isfile(fpath):
                try:
                    mtime = os.path.getmtime(fpath)
                    file_date = datetime.fromtimestamp(mtime).date()
                    if file_date < today:
                        os.remove(fpath)
                        logger.info("🧹 已清理前日导出文件: %s", f)
                except OSError:
                    pass
    except Exception as e:
        logger.warning("清理导出缓存异常: %s", e)


def invalidate_export_cache():
    """清空所有延时导出缓存，并将全局任务状态重置为 idle。

    在新增照片、重新拍摄照片或历史照片被稀疏化清理时调用，确保缓存与实际照片集严格同步。
    """
    global _export_state
    try:
        if os.path.exists(state.EXPORT_CACHE_DIR):
            for f in os.listdir(state.EXPORT_CACHE_DIR):
                if f.startswith("."):
                    continue
                fpath = os.path.join(state.EXPORT_CACHE_DIR, f)
                if os.path.isfile(fpath):
                    try:
                        os.remove(fpath)
                    except OSError:
                        pass
        with _task_lock:
            if _export_state["status"] == "completed":
                _export_state["status"] = "idle"
                _export_state["file_path"] = ""
                _export_state["filename"] = ""
                _export_state["file_size"] = 0
                _export_state["error"] = None
        logger.info("🧹 已清空延时导出缓存")
    except Exception as e:
        logger.warning("清空延时导出缓存异常: %s", e)


def _compute_export_plan(
    export_format: str,
    quality: str,
    fps: float,
    watermark: bool,
    max_frames: int,
) -> Tuple[List[Tuple[str, str]], str, str]:
    """计算选中的照片帧列表、缓存文件名和目标输出绝对路径。

    :return: (selected_photos, output_filename, output_path)
    """
    rows = db.query_photos_asc()
    if not rows:
        raise ValueError("No photos found")

    valid_photos = []
    for date_str, filename in rows:
        if quality == "hd":
            fpath = os.path.join(state.PHOTO_DIR, filename)
            if not os.path.exists(fpath):
                # 兼容旧路径或以 date_str.jpg 命名的文件
                fpath = os.path.join(state.PHOTO_DIR, f"{date_str}.jpg")
        else:
            # SD 优先用缩略图，不存在则降级用原图
            fpath = os.path.join(state.THUMB_DIR, filename)
            if not os.path.exists(fpath):
                fpath = os.path.join(state.PHOTO_DIR, filename)
        if os.path.exists(fpath):
            valid_photos.append((date_str, fpath))

    if not valid_photos:
        raise ValueError("No valid photo files on disk")

    selected = select_frames(valid_photos, max_frames=max_frames)
    total_frames = len(selected)

    # 计算缓存哈希（基于参数 + 选中的照片列表与文件最后修改时间）
    hash_payload = f"{export_format}:{quality}:{fps}:{watermark}:{total_frames}:"
    for d, p in selected:
        try:
            mtime = os.path.getmtime(p)
        except OSError:
            mtime = 0
        hash_payload += f"{d}:{mtime};"

    cache_hash = hashlib.md5(hash_payload.encode()).hexdigest()
    output_filename = f"timelapse_{cache_hash}.{export_format}"
    output_path = os.path.join(state.EXPORT_CACHE_DIR, output_filename)
    return selected, output_filename, output_path


def _validate_export_params(export_format: str, quality: str, fps: float, max_frames: int):
    export_format = export_format.lower()
    if export_format not in ("mp4", "gif"):
        raise ValueError("Invalid format, must be 'mp4' or 'gif'")
    quality = quality.lower()
    if quality not in ("hd", "sd"):
        raise ValueError("Invalid quality, must be 'hd' or 'sd'")
    fps = max(0.5, min(30.0, float(fps)))
    max_frames = max(2, min(500, int(max_frames)))
    return export_format, quality, fps, max_frames


def export_timelapse(
    export_format: str = "mp4",
    quality: str = "hd",
    fps: float = 4.0,
    watermark: bool = True,
    max_frames: int = DEFAULT_MAX_FRAMES,
    progress_callback: Optional[Callable[[int, int], None]] = None,
) -> str:
    """流式合成延时视频 (MP4) 或动图 (GIF)，返回生成的文件绝对路径。"""
    export_format, quality, fps, max_frames = _validate_export_params(
        export_format, quality, fps, max_frames
    )

    clean_expired_exports()

    selected, output_filename, output_path = _compute_export_plan(
        export_format, quality, fps, watermark, max_frames
    )
    total_frames = len(selected)

    if os.path.exists(output_path) and os.path.getsize(output_path) > 0:
        logger.info("命中延时导出缓存: %s", output_path)
        if progress_callback:
            progress_callback(total_frames, total_frames)
        return output_path

    encode_selected_frames(
        selected=selected,
        output_path=output_path,
        cache_dir=state.EXPORT_CACHE_DIR,
        export_format=export_format,
        quality=quality,
        fps=fps,
        watermark=watermark,
        progress_callback=progress_callback,
    )
    logger.info("✅ 延时导出完成: %s (大小 %d KB)", output_filename, os.path.getsize(output_path) // 1024)
    return output_path


# 保留未打桩函数引用，方便后台线程判断是否在单元测试中被 mock
_REAL_EXPORT_TIMELAPSE = export_timelapse


def _export_timelapse_in_subprocess(
    export_format: str,
    quality: str,
    fps: float,
    watermark: bool,
    max_frames: int,
    progress_callback: Optional[Callable[[int, int], None]] = None,
) -> str:
    """在独立短生命周期子进程执行编码，退出后 OS 100% 回收 Pillow 与像素内存。"""
    export_format, quality, fps, max_frames = _validate_export_params(
        export_format, quality, fps, max_frames
    )
    clean_expired_exports()
    selected, output_filename, output_path = _compute_export_plan(
        export_format, quality, fps, watermark, max_frames
    )
    total_frames = len(selected)

    if os.path.exists(output_path) and os.path.getsize(output_path) > 0:
        logger.info("命中延时导出缓存: %s", output_path)
        if progress_callback:
            progress_callback(total_frames, total_frames)
        return output_path

    os.makedirs(state.EXPORT_CACHE_DIR, exist_ok=True)
    job_payload = json.dumps({
        "selected": selected,
        "output_path": output_path,
        "cache_dir": state.EXPORT_CACHE_DIR,
        "format": export_format,
        "quality": quality,
        "fps": fps,
        "watermark": watermark,
    })

    from core.paths import PROJECT_ROOT
    # 必须按文件路径直接执行 _export_worker.py，严禁使用 `-m core.logic._export_worker`：
    # `-m` 会先执行 core/logic/__init__.py，进而导入 core.state 并实例化 HardwareManager
    # 抢占真实 I2C/GPIO 总线（GPIO_Relay.__init__ 甚至会在浇水/补光期间强行拉低继电器！）。
    worker_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_export_worker.py")

    proc = subprocess.Popen(
        [sys.executable, worker_script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=PROJECT_ROOT,
        start_new_session=True,
    )
    deadline = time.monotonic() + 600.0
    try:
        proc.stdin.write(job_payload)
        proc.stdin.close()
        proc.stdin = None

        last_error = None
        done_path = None
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Export worker timed out after 600s")
            try:
                ready, _, _ = select.select([proc.stdout], [], [], min(5.0, remaining))
            except (OSError, ValueError):
                ready = [proc.stdout]
            if not ready:
                if proc.poll() is not None:
                    break
                continue
            line = proc.stdout.readline()
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                evt = json.loads(line)
            except ValueError:
                continue
            etype = evt.get("type")
            if etype == "progress" and progress_callback:
                progress_callback(int(evt.get("current", 0)), int(evt.get("total", total_frames)))
            elif etype == "done":
                done_path = evt.get("output_path")
            elif etype == "error":
                last_error = evt.get("error")

        stderr_text = proc.stderr.read() if proc.stderr else ""
        ret = proc.wait(timeout=max(5.0, min(30.0, deadline - time.monotonic())))
        if ret != 0 or not done_path:
            raise RuntimeError(last_error or stderr_text.strip() or f"Export worker failed (code {ret})")
        logger.info("✅ 延时导出完成: %s (大小 %d KB)", output_filename, os.path.getsize(done_path) // 1024)
        return done_path
    finally:
        if proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


def _export_worker_thread(
    export_format: str,
    quality: str,
    fps: float,
    watermark: bool,
    max_frames: int,
):
    """后台工作线程：在隔离子进程中执行延时合成并更新全局进度与状态。"""
    global _export_state

    def _on_progress(current: int, total: int):
        with _task_lock:
            percent = int((current / total) * 100) if total > 0 else 0
            _export_state["progress"] = {
                "current": current,
                "total": total,
                "percent": min(100, max(0, percent)),
            }

    try:
        # 生产路径用独立子进程隔离 Pillow 内存；单元测试 patch 了 export_timelapse 时走原函数
        if export_timelapse is _REAL_EXPORT_TIMELAPSE:
            output_path = _export_timelapse_in_subprocess(
                export_format=export_format,
                quality=quality,
                fps=fps,
                watermark=watermark,
                max_frames=max_frames,
                progress_callback=_on_progress,
            )
        else:
            output_path = export_timelapse(
                export_format=export_format,
                quality=quality,
                fps=fps,
                watermark=watermark,
                max_frames=max_frames,
                progress_callback=_on_progress,
            )
        file_size = os.path.getsize(output_path)
        filename = os.path.basename(output_path)

        with _task_lock:
            _export_state["status"] = "completed"
            _export_state["file_path"] = output_path
            _export_state["filename"] = filename
            _export_state["file_size"] = file_size
            _export_state["created_at"] = time.time()
            _export_state["error"] = None
            _export_state["progress"] = {
                "current": _export_state["progress"]["total"] or 100,
                "total": _export_state["progress"]["total"] or 100,
                "percent": 100,
            }

    except Exception as e:
        logger.exception("后台延时合成任务失败: %s", e)
        with _task_lock:
            _export_state["status"] = "failed"
            _export_state["error"] = str(e)


def start_async_export(
    export_format: str = "mp4",
    quality: str = "hd",
    fps: float = 4.0,
    watermark: bool = True,
    max_frames: int = DEFAULT_MAX_FRAMES,
) -> Optional[Dict[str, Any]]:
    """启动后台导出任务或直接命中缓存返回。"""
    global _export_state
    export_format, quality, fps, max_frames = _validate_export_params(
        export_format, quality, fps, max_frames
    )

    with _task_lock:
        if _export_state["status"] == "running":
            return None

    clean_expired_exports()

    # 尝试检查是否有现成的缓存文件
    try:
        selected, output_filename, output_path = _compute_export_plan(
            export_format, quality, fps, watermark, max_frames
        )
        if os.path.exists(output_path) and os.path.getsize(output_path) > 0:
            file_size = os.path.getsize(output_path)
            with _task_lock:
                # 规划期间可能已有并发请求启动了后台导出，必须二次复查，避免覆写 running 破坏单 ffmpeg 互斥
                if _export_state["status"] == "running":
                    return None
                _export_state["status"] = "completed"
                _export_state["file_path"] = output_path
                _export_state["filename"] = output_filename
                _export_state["file_size"] = file_size
                _export_state["created_at"] = os.path.getmtime(output_path)
                _export_state["format"] = export_format
                _export_state["quality"] = quality
                _export_state["error"] = None
                _export_state["progress"] = {
                    "current": len(selected),
                    "total": len(selected),
                    "percent": 100,
                }
            logger.info("⚡ 命中延时导出缓存，跳过重复导出: %s (%d KB)", output_filename, file_size // 1024)
            return {
                "status": "completed",
                "hit_cache": True,
                "filename": output_filename,
                "file_size": file_size,
                "format": export_format,
                "quality": quality,
                "download_url": "/api/photos/export/download",
            }
    except Exception:
        pass

    with _task_lock:
        if _export_state["status"] == "running":
            return None

        _export_state["status"] = "running"
        _export_state["progress"] = {"current": 0, "total": 0, "percent": 0}
        _export_state["error"] = None
        _export_state["format"] = export_format
        _export_state["quality"] = quality
        _export_state["created_at"] = time.time()

    worker = threading.Thread(
        target=_export_worker_thread,
        args=(export_format, quality, fps, watermark, max_frames),
        name="DewyPhotoExportWorker",
        daemon=True,
    )
    worker.start()
    return {
        "status": "running",
        "hit_cache": False,
        "message": "Export started in background",
    }


def get_export_status() -> Dict[str, Any]:
    """获取当前导出任务状态及完成文件信息。"""
    with _task_lock:
        state_copy = {
            "status": _export_state["status"],
            "progress": dict(_export_state["progress"]),
            "filename": _export_state["filename"],
            "file_size": _export_state["file_size"],
            "created_at": _export_state["created_at"],
            "format": _export_state["format"],
            "quality": _export_state["quality"],
            "error": _export_state["error"],
            "download_url": "/api/photos/export/download" if _export_state["status"] == "completed" else None,
        }

        # 校验文件是否仍然存在；若被删除或过期则重置为 idle
        if state_copy["status"] == "completed":
            fpath = _export_state.get("file_path")
            if not fpath or not os.path.exists(fpath):
                _export_state["status"] = "idle"
                _export_state["file_path"] = ""
                _export_state["filename"] = ""
                _export_state["file_size"] = 0
                state_copy["status"] = "idle"
                state_copy["download_url"] = None

        return state_copy


def get_latest_export_file() -> Optional[Tuple[str, str, str]]:
    """获取当前已完成的导出文件绝对路径、文件名和媒体类型。

    :return: (file_path, filename, media_type) 或 None
    """
    with _task_lock:
        if _export_state["status"] != "completed":
            return None
        fpath = _export_state.get("file_path")
        if not fpath or not os.path.exists(fpath):
            return None
        filename = _export_state.get("filename") or os.path.basename(fpath)
        ext = _export_state.get("format") or filename.split(".")[-1].lower()
        media_type = "video/mp4" if ext == "mp4" else "image/gif"
        return fpath, filename, media_type
