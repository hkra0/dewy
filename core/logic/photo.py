"""每日照片拍摄与磁盘不足时的对数稀疏化清理。"""

import logging
import math
import os
import shutil
import subprocess
import sys
import threading
from datetime import datetime

import core.state as state
import core.config as config
import core.database as db
from core.logic.camera import capture_photo
from core.logic.light import fill_light_ready
from core.logic.system import get_free_disk_gb

logger = logging.getLogger(__name__)

RECENT_KEEP_DAYS = 7        # 保护区：这段时间内的照片永不删除
MIN_PHOTOS_TO_CLEAN = 30    # 总数不超过此值时不做任何清理
DELETE_BATCH_SIZE = 5       # 每删这么多张检查一次磁盘
DAILY_PHOTO_MAX_LIT_RETRIES = 3  # 当日补光失败后，插座恢复时最多自动补拍次数

_lit_retry_counts = {}      # {date_str: 已尝试补拍次数}
_daily_photo_lock = threading.Lock()


def _generate_thumbnail(photo_path, thumb_path):
    """在独立短生命周期子进程中生成 320x240 缩略图，避免主进程常驻加载 Pillow。

    优先使用已安装的 ffmpeg（耗时 ~0.1s，退出即 100% 释放内存）；无 ffmpeg 或
    ffmpeg 失败时退回一次性 Python+Pillow 子进程，原子替换写入避免半写损坏。
    """
    pid = os.getpid() if callable(getattr(os, "getpid", None)) else 0
    tid = threading.get_ident()
    if isinstance(thumb_path, str) and thumb_path.lower().endswith(".jpg"):
        tmp_thumb = f"{thumb_path[:-4]}.part{pid}_{tid}.jpg"
    else:
        tmp_thumb = f"{thumb_path}.part{pid}_{tid}.jpg"

    def _cleanup_tmp():
        if os.path.exists(tmp_thumb):
            try:
                os.remove(tmp_thumb)
            except OSError:
                pass

    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin:
        try:
            res = subprocess.run(
                [
                    ffmpeg_bin, "-y", "-loglevel", "error",
                    "-i", photo_path,
                    "-vf", "scale=320:240:force_original_aspect_ratio=decrease",
                    "-frames:v", "1", "-q:v", "6",
                    tmp_thumb,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=30,
            )
            if res.returncode == 0 and os.path.exists(tmp_thumb) and os.path.getsize(tmp_thumb) > 0:
                os.replace(tmp_thumb, thumb_path)
                return os.path.getsize(thumb_path)
            err = res.stderr.decode("utf-8", errors="replace").strip()
            logger.warning("⚠️ 缩略图生成失败 (ffmpeg)，将尝试 Pillow 回退: %s", err or f"exit {res.returncode}")
        except (OSError, subprocess.TimeoutExpired) as e:
            logger.warning("⚠️ 缩略图生成失败 (ffmpeg)，将尝试 Pillow 回退: %s", e)
        finally:
            _cleanup_tmp()

    try:
        script = (
            "import sys; from PIL import Image; "
            "img = Image.open(sys.argv[1]); img.thumbnail((320, 240)); "
            "img.save(sys.argv[2], 'JPEG', quality=70)"
        )
        res = subprocess.run(
            [sys.executable, "-c", script, photo_path, tmp_thumb],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=30,
        )
        if res.returncode == 0 and os.path.exists(tmp_thumb) and os.path.getsize(tmp_thumb) > 0:
            os.replace(tmp_thumb, thumb_path)
            return os.path.getsize(thumb_path)
        err = res.stderr.decode("utf-8", errors="replace").strip()
        logger.warning("⚠️ 缩略图生成失败: %s", err or f"exit {res.returncode}")
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.warning("⚠️ 缩略图生成失败: %s", e)
    finally:
        _cleanup_tmp()
    return 0


def daily_photo_capture(force=False):
    """每日定时拍摄一张 HQ 植物照片并生成缩略图。

    `force=True` 用于手动"重新拍摄当日照片"：跳过时刻判断，且当天已有照片时
    覆盖而不是跳过。
    定时路径下若拍摄时补光失败/插座离线，仍会先保存降级照片（偏暗好过拍不成），
    但会在 photo_log 标记 lit=0；同日内插座/MQTT 恢复后自动补拍覆盖（最多
    DAILY_PHOTO_MAX_LIT_RETRIES 次），重启树莓派后也能从数据库恢复补拍状态。
    """
    with _daily_photo_lock:
        return _daily_photo_capture_locked(force=force)


def _daily_photo_capture_locked(force=False):
    now = datetime.now()
    photo_cfg = config.global_config["daily_photo"]

    if not force and now.hour < photo_cfg["hour"]:
        return False

    today_str = now.strftime("%Y-%m-%d")
    filename = f"{today_str}.jpg"

    # 清理过期的内存重试计数器，防止跨月字典增长
    for old_day in list(_lit_retry_counts):
        if old_day != today_str:
            _lit_retry_counts.pop(old_day, None)

    is_lit_retry = False
    if not force and db.photo_exists(today_str):
        needs_retry = getattr(db, "photo_needs_lit_retry", None)
        if not (callable(needs_retry) and needs_retry(today_str) is True):
            return False
        if _lit_retry_counts.get(today_str, 0) >= DAILY_PHOTO_MAX_LIT_RETRIES:
            return False
        if not fill_light_ready():
            return False
        is_lit_retry = True
        _lit_retry_counts[today_str] = _lit_retry_counts.get(today_str, 0) + 1

    photo_path = os.path.join(state.PHOTO_DIR, filename)
    thumb_path = os.path.join(state.THUMB_DIR, filename)

    logger.info(
        "📷 %s拍摄中...",
        "重新" if force else ("补光恢复自动补" if is_lit_retry else "每日照片"),
    )

    try:
        cap_status = {}
        try:
            captured = capture_photo(photo_path, hq=True, status_out=cap_status)
        except TypeError:
            captured = capture_photo(photo_path, hq=True)

        if not captured or not os.path.exists(photo_path):
            logger.error("❌ 每日照片拍摄失败：相机未生成 %s", photo_path)
            return False

        file_size = os.path.getsize(photo_path)
        lit = bool(cap_status.get("lit", True))

        # 生成缩略图（独立子进程，不在主进程中加载 Pillow）
        thumb_size = _generate_thumbnail(photo_path, thumb_path)

        # 写入数据库：
        # - force=True（用户手动重拍）：覆盖并视作最终确认（lit=1），不再自动覆盖；
        # - is_lit_retry（补光恢复补拍）：覆盖记录并按本次实际补光结果更新 lit；
        # - 首次定时拍摄：沿用 insert_photo（正常补光保持 4 参数签名，补光失败写 lit=0 待补拍）。
        if force:
            db.upsert_photo(today_str, filename, file_size, thumb_size)
        elif is_lit_retry:
            if lit:
                db.upsert_photo(today_str, filename, file_size, thumb_size)
            else:
                db.upsert_photo(today_str, filename, file_size, thumb_size, lit=0)
        elif lit:
            db.insert_photo(today_str, filename, file_size, thumb_size)
        else:
            db.insert_photo(today_str, filename, file_size, thumb_size, lit=0)
            logger.warning("⚠️ 每日照片拍摄时补光未就绪/未点亮，已保存偏暗兜底图并在补光恢复后自动补拍")

        logger.info("✅ 每日照片已保存: %s (%dKB, 缩略图 %dKB)", filename, file_size // 1024, thumb_size // 1024)

        # 照片发生新增或变更，清空延时导出暂存
        try:
            from core.logic.photo_export import invalidate_export_cache
            invalidate_export_cache()
        except Exception as e:
            logger.warning("清空延时缓存异常: %s", e)

        # 拍照完成后检查是否需要清理
        cleanup_old_photos()
        return True

    except Exception:
        logger.exception("❌ 每日照片拍摄异常")
        return False


def _select_photos_to_delete(rows, today):
    """按对数曲线挑出可删除的照片：越久远，允许的间隔越大。

    min_gap(d) = max(1, floor(3 * ln(d + 1)))
    """
    to_delete = []
    last_kept_date = None

    for date_str, filename in rows:
        try:
            photo_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            continue

        age = (today - photo_date).days

        # 保护区：最近若干天永不删除
        if age <= RECENT_KEEP_DAYS:
            last_kept_date = photo_date
            continue

        # 最旧照片：始终保留作为起点
        if last_kept_date is None:
            last_kept_date = photo_date
            continue

        min_gap = max(1, int(3 * math.log(age + 1)))
        actual_gap = (photo_date - last_kept_date).days

        if actual_gap < min_gap:
            to_delete.append((date_str, filename))
        else:
            last_kept_date = photo_date

    return to_delete


def cleanup_old_photos():
    """磁盘不足时按对数曲线稀疏化历史照片：近期密集保留，远期逐渐稀疏。

    触发条件：剩余磁盘空间 <= disk_limit_free_gb（默认 20GB）。
    注意：MIN_PHOTOS_TO_CLEAN 只在入口判断一次，不是删除下限——
    一旦触发，会沿曲线一直删到磁盘够用为止。
    """
    limit_gb = config.global_config["daily_photo"].get("disk_limit_free_gb", 20)
    free_gb = get_free_disk_gb()

    if free_gb > limit_gb:
        return

    logger.warning("⚠️ 剩余磁盘空间 %.1fGB <= %sGB，启动对数稀疏化清理", free_gb, limit_gb)

    rows = db.query_photos_asc()
    if len(rows) <= MIN_PHOTOS_TO_CLEAN:
        return

    to_delete = _select_photos_to_delete(rows, datetime.now().date())

    # 分批处理：先删文件，再删记录，然后检查磁盘是否已够用。
    # 分批而非全程持锁，避免清理期间长时间阻塞 API 的数据库读取。
    deleted_count = 0
    for i in range(0, len(to_delete), DELETE_BATCH_SIZE):
        batch = to_delete[i:i + DELETE_BATCH_SIZE]
        deleted_dates = []
        for date_str, filename in batch:
            photo_path = os.path.join(state.PHOTO_DIR, filename)
            photo_ok = True
            if os.path.exists(photo_path):
                try:
                    os.remove(photo_path)
                except OSError as e:
                    logger.warning("删除照片文件失败 %s: %s", photo_path, e)
                    photo_ok = False
            thumb_path = os.path.join(state.THUMB_DIR, filename)
            if os.path.exists(thumb_path):
                try:
                    os.remove(thumb_path)
                except OSError as e:
                    logger.warning("删除缩略图文件失败 %s: %s", thumb_path, e)
            if photo_ok:
                deleted_dates.append(date_str)

        if deleted_dates:
            db.delete_photos(deleted_dates)
            deleted_count += len(deleted_dates)

        if get_free_disk_gb() > limit_gb:
            break

    if deleted_count > 0:
        try:
            from core.logic.photo_export import invalidate_export_cache
            invalidate_export_cache()
        except Exception as e:
            logger.warning("清空延时缓存异常: %s", e)

    logger.info("✅ 清理完成，删除 %d 张照片，剩余空间 %.1fGB", deleted_count, get_free_disk_gb())
