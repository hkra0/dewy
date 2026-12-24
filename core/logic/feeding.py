"""远程鱼缸喂食记录与撤销。

ESP32 节点是喂食状态机的唯一真相源（含 NVS 持久化、LED 提醒、积温积分）。
本模块只做前置校验与 MQTT 指令下发（<config_topic>/feeding/set，不 retain），
并短时等待节点回传新快照；撤销确认后同步清理当日已归档的 fed/skipped 指标，
保证历史图表不残留已撤销的标记。
"""

from datetime import date, datetime, timedelta
import json
import logging
import math
import time

import core.config as config
import core.database as db
import core.state as state
from core.mqtt_handler import is_mqtt_connected, node_snapshot

logger = logging.getLogger(__name__)

VALID_ACTIONS = ("feed", "skip", "undo")
_BLOCKED_FEED_STATES = ("cold_pause", "hot_pause", "probe_fault", "time_pending")
DEFAULT_WAIT_TIMEOUT = 2.0

_DEFAULT_FEEDING_CONFIG = {
    "feeding_mode": "daily",
    "feed_start_hour": 7,
    "feed_end_hour": 21,
    "feed_interval_days": 1,
    "feed_meals_per_day": 1,
    "feed_min_temp": 10.0,
    "feed_max_temp": 31.5,
    "temp_alarm_low": 18.0,
    "temp_alarm_high": 32.0,
    "low_alarm_enabled": True,
    "feed_rate_1": 1.5,
    "feed_rate_2": 2.25,
    "feed_rate_3": 4.6,
    "feed_rate_4": 5.0,
    "feed_threshold": 100.0,
}

_MAX_ESTIMATE_DAYS = 30


def _is_finite_number(val):
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def _parse_yyyymmdd(val):
    if isinstance(val, bool) or val is None:
        return None
    try:
        num = int(val)
    except (TypeError, ValueError):
        return None
    if num < 19000101 or num > 29991231:
        return None
    try:
        return date(num // 10000, (num // 100) % 100, num % 100)
    except ValueError:
        return None


def _parse_fed_time(val):
    if not isinstance(val, str) or len(val) < 16:
        return None
    try:
        return datetime.strptime(val[:16], "%Y-%m-%d %H:%M")
    except ValueError:
        return None


def _effective_feeding_config(node_id):
    """合并节点的生效喂食配置：设备实际回报 > config.json 期望值 > schema 默认值 > 固件默认值。"""
    merged = dict(_DEFAULT_FEEDING_CONFIG)

    hm = getattr(state, "hardware_manager", None)
    mqtt_nodes = getattr(hm, "mqtt_nodes", None) or {}
    schema = (mqtt_nodes.get(node_id) or {}).get("settings_schema") or {}
    if isinstance(schema, dict):
        for key in _DEFAULT_FEEDING_CONFIG:
            meta = schema.get(key)
            if isinstance(meta, dict) and "default" in meta and meta["default"] is not None:
                merged[key] = meta["default"]

    gcfg = getattr(config, "global_config", None) or {}
    desired = (gcfg.get("node_settings") or {}).get(node_id) or {}
    if isinstance(desired, dict):
        for key in _DEFAULT_FEEDING_CONFIG:
            if key in desired and desired[key] is not None:
                merged[key] = desired[key]

    actual = (getattr(state, "node_config_state", None) or {}).get(node_id) or {}
    if isinstance(actual, dict):
        for key in _DEFAULT_FEEDING_CONFIG:
            if key in actual and actual[key] is not None:
                merged[key] = actual[key]

    return merged


def _feed_allowed(temp, cfg):
    if not _is_finite_number(temp):
        return False
    if temp < float(cfg["feed_min_temp"]) or temp >= float(cfg["feed_max_temp"]):
        return False
    if bool(cfg["low_alarm_enabled"]) and temp < float(cfg["temp_alarm_low"]):
        return False
    if temp >= float(cfg["temp_alarm_high"]):
        return False
    return True


def _accumulation_rate(temp, cfg):
    """与固件 aqua::Config::rate 完全一致的分段每小时积分速率。"""
    if not _feed_allowed(temp, cfg):
        return 0.0
    if temp < 12.5:
        return max(0.0, float(cfg["feed_rate_1"]))
    if temp < 15.0:
        return max(0.0, float(cfg["feed_rate_2"]))
    if temp < 20.0:
        return max(0.0, float(cfg["feed_rate_3"]))
    return max(0.0, float(cfg["feed_rate_4"]))


def enrich_feeding_snapshot(node_id, snapshot, now=None):
    """为前端喂食卡片补充只读派生字段：模式、阈值、归一化进度与预计下次提醒日。

    ESP32 仍是喂食状态机的唯一真相源；这里仅基于设备快照与生效配置做纯展示推导，
    供 /api/monitor（含仅持 viewer key 的访客）与 /api/feeding 立即回报共用。
    """
    if not isinstance(snapshot, dict):
        return snapshot

    has_state = bool(snapshot.get("feeding_state"))
    if not has_state:
        if "feeding_score" in snapshot:
            cfg = _effective_feeding_config(node_id)
            threshold = cfg.get("feed_threshold")
            if _is_finite_number(threshold) and threshold > 0:
                snapshot["feeding_threshold"] = float(threshold)
        return snapshot

    cfg = _effective_feeding_config(node_id)
    mode = "temperature_accumulation" if cfg.get("feeding_mode") == "temperature_accumulation" else "daily"
    raw_threshold = cfg.get("feed_threshold")
    threshold = float(raw_threshold) if (_is_finite_number(raw_threshold) and raw_threshold > 0) else 100.0
    raw_start = cfg.get("feed_start_hour")
    start_hour = max(0, min(23, int(raw_start))) if _is_finite_number(raw_start) else 7
    raw_interval = cfg.get("feed_interval_days")
    interval_days = max(1, int(raw_interval)) if _is_finite_number(raw_interval) else 1

    snapshot["feeding_mode"] = mode
    if "feeding_score" in snapshot:
        snapshot["feeding_threshold"] = threshold

    status = "stale" if snapshot.get("stale") else snapshot.get("feeding_state")
    raw_meals = snapshot.get("meals_target")
    meals_target = int(raw_meals) if (_is_finite_number(raw_meals) and raw_meals > 1) else 1
    now_dt = now if now is not None else datetime.now()
    today = now_dt.date()
    next_prompt_date = _parse_yyyymmdd(snapshot.get("next_prompt_date"))
    score = snapshot.get("feeding_score")
    has_score = _is_finite_number(score)

    progress = None
    if meals_target <= 1 and status not in ("fed", "stale"):
        if mode == "temperature_accumulation" and has_score:
            progress = max(0, min(100, round(float(score) / threshold * 100)))
        elif mode == "daily" and interval_days > 1 and status in ("waiting", "skipped") and next_prompt_date:
            target_dt = datetime(next_prompt_date.year, next_prompt_date.month, next_prompt_date.day, start_hour, 0)
            fed_dt = _parse_fed_time(snapshot.get("fed_time"))
            start_dt = fed_dt if (fed_dt is not None and fed_dt < target_dt) else (target_dt - timedelta(days=interval_days))
            span = (target_dt - start_dt).total_seconds()
            if span > 0:
                progress = max(0, min(100, round((now_dt - start_dt).total_seconds() / span * 100)))
    snapshot["feeding_progress"] = progress

    feeding_next = None
    if meals_target <= 1 and status in ("waiting", "skipped"):
        min_date = today if (status == "waiting" and now_dt.hour < start_hour) else (today + timedelta(days=1))
        if next_prompt_date and next_prompt_date > min_date:
            min_date = next_prompt_date

        if mode == "daily":
            days = (min_date - today).days
            if 0 <= days <= _MAX_ESTIMATE_DAYS:
                feeding_next = {
                    "days": days,
                    "date": min_date.isoformat(),
                    "time": f"{start_hour:02d}:00",
                    "estimated": False,
                }
        elif has_score:
            if float(score) >= threshold:
                days = (min_date - today).days
                if 0 <= days <= _MAX_ESTIMATE_DAYS:
                    feeding_next = {
                        "days": days,
                        "date": min_date.isoformat(),
                        "time": f"{start_hour:02d}:00",
                        "estimated": False,
                    }
            else:
                water_temp = snapshot.get("water_temp") if snapshot.get("water_temp_valid") is not False else None
                rate = _accumulation_rate(water_temp, cfg)
                if rate > 0:
                    hours_needed = (threshold - float(score)) / rate
                    if hours_needed <= _MAX_ESTIMATE_DAYS * 24:
                        ready_dt = now_dt + timedelta(hours=hours_needed)
                        cand_date = ready_dt.date()
                        cand_start = datetime(cand_date.year, cand_date.month, cand_date.day, start_hour, 0)
                        if ready_dt > cand_start:
                            cand_date = cand_date + timedelta(days=1)
                        if cand_date < min_date:
                            cand_date = min_date
                        days = (cand_date - today).days
                        if 0 <= days <= _MAX_ESTIMATE_DAYS:
                            feeding_next = {
                                "days": days,
                                "date": cand_date.isoformat(),
                                "time": f"{start_hour:02d}:00",
                                "estimated": True,
                            }
    snapshot["feeding_next"] = feeding_next
    return snapshot


def has_feeding_control(node_id):
    """节点是否支持远程喂食记录/撤销：带 config_topic 的 MQTT 节点且声明或上报了喂食指标。"""
    node_info = state.hardware_manager.mqtt_nodes.get(node_id)
    if not node_info or not node_info.get("config_topic"):
        return False
    metrics = node_info.get("metrics") or []
    if "fed" in metrics:
        return True
    latest = state.mqtt_latest_data.get(node_id, {}).get("data", {})
    return "feeding_state" in latest or "fed" in latest


def _matches_action(snapshot, action, prev_snapshot=None):
    prev = prev_snapshot or {}
    status = snapshot.get("feeding_state")
    if action == "feed":
        return (
            status == "fed"
            or (snapshot.get("meals_fed", 0) or 0) > (prev.get("meals_fed", 0) or 0)
            or (status is None and snapshot.get("fed") == 1)
        )
    if action == "skip":
        return (
            status == "skipped"
            or (snapshot.get("meals_skipped", 0) or 0) > (prev.get("meals_skipped", 0) or 0)
            or (status is None and snapshot.get("skipped") == 1)
        )
    prev_done = (prev.get("meals_fed", 0) or 0) + (prev.get("meals_skipped", 0) or 0)
    cur_done = (snapshot.get("meals_fed", 0) or 0) + (snapshot.get("meals_skipped", 0) or 0)
    if prev_done > 0 and cur_done < prev_done:
        return True
    return status not in ("fed", "skipped") and snapshot.get("fed", 0) == 0 and snapshot.get("skipped", 0) == 0


def send_feeding_action(node_id, action, wait_timeout=DEFAULT_WAIT_TIMEOUT):
    """向指定节点发送 feed / skip / undo 指令，并短时等待设备回报确认。

    Raises:
        ValueError: 非法 action
        KeyError: 节点不存在或不支持喂食控制
        RuntimeError: MQTT 未连接、节点离线或当前状态不允许该操作
    """
    if action not in VALID_ACTIONS:
        raise ValueError(f"Unsupported feeding action: {action}")
    if not has_feeding_control(node_id):
        raise KeyError(f"Feeding control not available on node: {node_id}")

    client = state.global_mqtt_client
    if not is_mqtt_connected(client):
        raise RuntimeError("MQTT not connected")

    info = state.mqtt_latest_data.get(node_id)
    if not info:
        raise RuntimeError("Node is offline")

    snapshot = node_snapshot(info)
    if snapshot.get("stale"):
        raise RuntimeError("Node is offline")

    status = snapshot.get("feeding_state")
    if action == "feed":
        if status in _BLOCKED_FEED_STATES:
            raise RuntimeError(f"Feeding blocked: {status}")
        if status in ("fed", "skipped") or (status is None and (snapshot.get("fed") == 1 or snapshot.get("skipped") == 1)):
            raise RuntimeError("Already recorded today")
    elif action == "skip":
        if status != "due":
            raise RuntimeError("Skip only allowed when feeding is due")
    elif action == "undo":
        if status is not None:
            if status not in ("fed", "skipped"):
                raise RuntimeError("Nothing to undo today")
        elif not (snapshot.get("fed") == 1 or snapshot.get("skipped") == 1):
            raise RuntimeError("Nothing to undo today")

    config_topic = state.hardware_manager.mqtt_nodes[node_id]["config_topic"]
    topic = f"{config_topic}/feeding/set"
    prev_received = info.get("received_at") or 0

    info_pub = client.publish(topic, json.dumps({"action": action}), retain=False)
    rc = getattr(info_pub, "rc", 0)
    if isinstance(rc, int) and rc != 0:
        raise RuntimeError("MQTT not connected")
    logger.info("📤 已发送喂食指令到 %s: %s", topic, action)

    prev_snapshot = dict(snapshot)
    confirmed = False
    deadline = time.monotonic() + max(0.0, float(wait_timeout))
    while True:
        cur = node_snapshot(info)
        if (info.get("received_at") or 0) > prev_received and _matches_action(cur, action, prev_snapshot):
            confirmed = True
            snapshot = cur
            break
        if time.monotonic() >= deadline:
            snapshot = cur
            break
        time.sleep(0.05)

    if action == "undo" and confirmed and snapshot.get("fed", 0) == 0 and snapshot.get("skipped", 0) == 0:
        try:
            db.clear_today_feeding_metrics(node_id)
        except Exception:
            logger.exception("清理当日喂食历史指标失败 (node=%s)", node_id)

    return {
        "status": "success",
        "node_id": node_id,
        "action": action,
        "confirmed": confirmed,
        "snapshot": enrich_feeding_snapshot(node_id, snapshot),
    }
