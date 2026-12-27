"""后台主循环：灯控 → 采样归档 → 自动浇水 → 每日照片。

每轮结束后对齐到整点/整十分钟再休眠，使采样时刻稳定，
便于历史图表按固定间隔聚合。
"""

import logging
import time
from datetime import datetime

import core.state as state
import core.config as config
import core.database as db

logger = logging.getLogger(__name__)
from core.database import init_db
from core.memory import trim_memory
from core.logic.light import apply_light_schedule, light_nodes, light_uses_mqtt
from core.logic.photo import daily_photo_capture
from core.logic.power import is_local_node_stale
from core.logic.sensor_aggregator import aggregator
from core.logic.soil_abc import run_abc_calibration
from core.logic.watering import check_auto_watering, clean_soil_anomalies, clear_alerts_cache
from core.mqtt_handler import is_mqtt_connected

NORMAL_INTERVAL_SEC = 600          # 正常模式：每 10 分钟归档一轮
POWER_SAVE_INTERVAL_SEC = 3600     # 省电模式：每小时归档一轮
LIGHT_CHECK_INTERVAL_SEC = 60      # 正常模式：每分钟对齐整分检查一次灯控
LIGHT_POWER_SAVE_INTERVAL_SEC = 600  # 省电模式：每 10 分钟检查一次灯控
LIGHT_REPUBLISH_INTERVAL_SEC = 600   # 状态未变时每 10 分钟重发一次 MQTT 保活
ABC_HOUR = 3                       # 每天此时刻之后执行一次土壤 ABC 校准，避开浇水/拍照高峰


def _prune_if_new_day(now, last_prune_date):
    """每天清理一次超期采样与前日导出暂存，返回新的 last_prune_date。

    失败不能影响本轮的其它工作，因此单独兜住异常——
    清理不掉最多是表继续变大，下一天还会再试。
    """
    today = now.date()
    if last_prune_date == today:
        return last_prune_date
    try:
        from core.logic.photo_export import clean_expired_exports
        removed = db.prune_node_data()
        if removed:
            logger.info("🧹 清理超期采样 %d 条（保留 %d 天）",
                        removed, db.NODE_DATA_RETENTION_DAYS)
        clean_expired_exports()
        wal_ckpt = getattr(db, "wal_checkpoint", None)
        if callable(wal_ckpt):
            wal_ckpt()
        trim_memory()
    except Exception:
        logger.exception("清理超期采样与暂存失败，下一天重试")
    return today


def _run_abc_if_new_day(now, last_abc_date):
    """每天 ABC_HOUR 点后执行一次土壤 ABC 校准，返回新的 last_abc_date。

    与 _prune_if_new_day 同一套节流模式：按本地日期变化触发，
    单独兜住异常，一天失败不影响下一天重试。
    """
    today = now.date()
    if last_abc_date == today or now.hour < ABC_HOUR:
        return last_abc_date
    try:
        run_abc_calibration()
    except Exception:
        logger.exception("土壤 ABC 校准失败，下一天重试")
    return today


def _collect_node_data(now):
    """汇总本地传感器与 MQTT 节点的读数，顺带处理自动浇水。

    采用时间窗口聚合（修剪均值）：归档数据代表 10 分钟窗口内的真实物理均值，
    消除下采样混叠造成的折线锯齿，同时保留状态量。
    自动浇水仍依据实时的最新读数判断。
    """
    node_data_to_save = []

    for node_id in state.hardware_manager.local_sensors:
        if is_local_node_stale(node_id):
            aggregator.reset_window(node_id)
            continue
        realtime_data = state.local_latest_data.get(node_id, {})
        if realtime_data:
            archive_data = aggregator.get_window_summary(node_id, realtime_data)
            archive_data["node_id"] = node_id
            node_data_to_save.append(archive_data)
            aggregator.reset_window(node_id)

        check_auto_watering(node_id, realtime_data, now)

    for node_id, info in state.mqtt_latest_data.items():
        if info["updated"]:
            from core.mqtt_handler import node_snapshot
            if node_snapshot(info)["stale"]:
                aggregator.reset_window(node_id)
                info["updated"] = False
                continue
            realtime_data = info["data"].copy()
            archive_data = aggregator.get_window_summary(node_id, realtime_data)
            archive_data["node_id"] = node_id
            node_data_to_save.append(archive_data)
            aggregator.reset_window(node_id)
            info["updated"] = False

    return node_data_to_save


def _sleep_until_next_slot(align_interval=None, margin_sec=0.0):
    """休眠到下一个对齐时刻。"""
    now = datetime.now()
    seconds_passed = now.minute * 60 + now.second + now.microsecond / 1_000_000

    if align_interval is None:
        align_interval = POWER_SAVE_INTERVAL_SEC if state.power_save_mode else NORMAL_INTERVAL_SEC
    sleep_sec = align_interval - (seconds_passed % align_interval) + margin_sec
    time.sleep(max(0.1, sleep_sec))


def light_scheduler():
    """独立的分钟级灯控调度循环，避免 10 分钟归档周期把开/关灯推迟最多 10 分钟。"""
    last_republish = None
    while True:
        try:
            mono = time.monotonic()
            heartbeats = getattr(state, "bg_heartbeats", None)
            if isinstance(heartbeats, dict):
                heartbeats["light-sched"] = mono
            mqtt_up = is_mqtt_connected()
            has_local_light = any(not light_uses_mqtt(n) for n in light_nodes())
            if mqtt_up or has_local_light:
                now = datetime.now()
                force_republish = (
                    last_republish is None
                    or (mono - last_republish) >= LIGHT_REPUBLISH_INTERVAL_SEC
                )
                apply_light_schedule(now, force_republish=force_republish)
                if force_republish and mqtt_up:
                    last_republish = mono
        except Exception:
            logger.exception("灯控调度本轮失败，将在下一轮重试")

        interval = LIGHT_POWER_SAVE_INTERVAL_SEC if state.power_save_mode else LIGHT_CHECK_INTERVAL_SEC
        # 加 0.2s 余量，避免 sleep 提前几毫秒唤醒时 now.minute 还没跨入整分
        _sleep_until_next_slot(align_interval=interval, margin_sec=0.2)


def background_logger():
    db_ready = False
    last_prune_date = None
    last_abc_date = None
    while True:
        try:
            heartbeats = getattr(state, "bg_heartbeats", None)
            if isinstance(heartbeats, dict):
                heartbeats["bg-logger"] = time.monotonic()
            if not db_ready:
                init_db()
                db_ready = True
            now = datetime.now()

            node_data_to_save = _collect_node_data(now)
            db.insert_node_data(node_data_to_save)

            for d in node_data_to_save:
                clean_soil_anomalies(d.get("node_id"))

            if node_data_to_save:
                clear_alerts_cache()
            logger.info("💾 数据归档 (%d 个节点)", len(node_data_to_save))

            # 每日照片拍摄（省电模式下或未声明任何相机时跳过，避免无相机部署每 10 分钟刷错）
            has_cam = getattr(state.hardware_manager, "has_any_camera", None)
            cam_declared = has_cam() if callable(has_cam) else True
            if (not state.power_save_mode
                    and cam_declared
                    and config.global_config.get("daily_photo", {}).get("enabled", True)):
                try:
                    daily_photo_capture()
                except Exception:
                    logger.exception("每日照片拍摄失败")

            # 放在本轮最后：清理与 ABC 校准都是维护工作，不该拖慢灯控与采样归档
            last_prune_date = _prune_if_new_day(now, last_prune_date)
            last_abc_date = _run_abc_if_new_day(now, last_abc_date)

        except Exception:
            # 兜底：任何未预料的异常都不能让后台循环退出
            logger.exception("后台记录本轮失败，将在下一轮重试")

        _sleep_until_next_slot()
