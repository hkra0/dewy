"""远程鱼缸喂食记录与撤销。

ESP32 节点是喂食状态机的唯一真相源（含 NVS 持久化、LED 提醒、积温积分）。
本模块只做前置校验与 MQTT 指令下发（<config_topic>/feeding/set，不 retain），
并短时等待节点回传新快照；撤销确认后同步清理当日已归档的 fed/skipped 指标，
保证历史图表不残留已撤销的标记。
"""

import json
import logging
import time

import core.database as db
import core.state as state
from core.mqtt_handler import node_snapshot

logger = logging.getLogger(__name__)

VALID_ACTIONS = ("feed", "skip", "undo")
_BLOCKED_FEED_STATES = ("cold_pause", "hot_pause", "probe_fault", "time_pending")
DEFAULT_WAIT_TIMEOUT = 2.0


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
    if not client:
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

    client.publish(topic, json.dumps({"action": action}), retain=False)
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
        "snapshot": snapshot,
    }
