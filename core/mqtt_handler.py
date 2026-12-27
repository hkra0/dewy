import json
import logging
import math
import time

import core.state as state
from core.logfold import log_failure, log_recovery
from core.metric_metadata import SNAPSHOT_METADATA

logger = logging.getLogger(__name__)


def is_mqtt_connected(client=None):
    """返回 MQTT 客户端是否已建立有效连接（兼容未实现 is_connected 的测试桩）。"""
    if client is None:
        client = state.global_mqtt_client
    if client is None:
        return False
    checker = getattr(client, "is_connected", None)
    if callable(checker):
        return bool(checker())
    return True


def on_mqtt_connect_fail(client, userdata):
    log_failure(
        logger,
        "mqtt:broker",
        "⚠️ 本地 MQTT Broker 连接失败，正在后台自动重连",
    )


def on_mqtt_disconnect(client, userdata, disconnect_flags, reason_code, properties):
    if reason_code == 0:
        return
    log_failure(
        logger,
        "mqtt:broker",
        "⚠️ 与本地 MQTT Broker 断开连接 (reason=%s)，正在后台自动重连",
        reason_code,
    )


def on_mqtt_connect(client, userdata, flags, reason_code, properties):
    if reason_code == 0:
        if not log_recovery(logger, "mqtt:broker", "✅ 与本地 MQTT Broker 连接已恢复"):
            logger.info("✅ 已成功连接到本地 MQTT Broker")
        topics = state.hardware_manager.get_mqtt_topics()
        for t in topics:
            client.subscribe(t)
        from core.logic.maintenance import topics as maintenance_topics
        for topic in maintenance_topics():
            client.subscribe(topic)
        from core.logic.plug_maintenance import topics as plug_maint_topics
        for topic in plug_maint_topics():
            client.subscribe(topic)
            
        # 主动查询所有配置的 mqtt relay 状态，并向自研插座推送当前日程与校时。
        # 查询指令的字面量属于固件，由驱动按配置决定，这里不该知道它长什么样
        from core.logic.light import light_config, light_nodes, mark_light_command_sent, publish_light_schedule
        for node_id, acts in state.hardware_manager.actuators.items():
            cfg = light_config(node_id)
            light_act_id = cfg.get("actuator_id", "light") if cfg is not None else None
            for act_id, actuator in acts.items():
                if hasattr(actuator, "query"):
                    if actuator.query(client) and act_id == light_act_id:
                        mark_light_command_sent(node_id)
        for node_id in light_nodes():
            publish_light_schedule(node_id)

        # 连接建立后向所有支持远程配置的 ESP32 节点推送当前设置
        try:
            from core.logic.node_config import push_all_on_connect
            push_all_on_connect()
        except Exception:
            logger.exception("推送远程节点配置异常")
    else:
        log_failure(
            logger,
            "mqtt:broker",
            "❌ MQTT 连接失败，返回码: %s",
            reason_code,
            level=logging.ERROR,
        )

# 明确属于数值测量量的键：即便在 metrics 白名单内也拒收字符串或非有限浮点，
# 防止伪造 MQTT 报文向前端注入恶意 HTML 字符串或 NaN/Inf 破坏 JSON 序列化。
_NUMERIC_ONLY_METRICS = frozenset({
    "temperature", "humidity", "soil_moisture", "soil_adc_raw",
    "pressure", "voltage", "current", "water_temp",
    "feeding_score", "fed", "skipped",
})


def _extract_readings(node_id, payload):
    """从节点上报的 JSON 里取出测量值。

    默认收下所有有限数值字段——ESP32 上换个传感器、多报一个量，不该还要改这里。
    节点配置里写了 metrics 时以它为准，用来挡掉 rssi、uptime 之类的自身状态量，
    同时校验值类型与有限性，拒绝非有限浮点、嵌套对象以及数值字段里的字符串载荷。
    """
    declared = state.hardware_manager.mqtt_nodes.get(node_id, {}).get("metrics")
    if declared:
        out = {}
        for k in declared:
            if k not in payload:
                continue
            v = payload[k]
            if v is None:
                out[k] = None
            elif isinstance(v, bool):
                if k not in _NUMERIC_ONLY_METRICS:
                    out[k] = v
            elif isinstance(v, (int, float)):
                if math.isfinite(v):
                    out[k] = v
            elif isinstance(v, str):
                if k not in _NUMERIC_ONLY_METRICS:
                    out[k] = v[:128]
        return out

    return {
        k: v for k, v in payload.items()
        if k not in SNAPSHOT_METADATA
        and isinstance(v, (int, float))
        and not isinstance(v, bool)
        and math.isfinite(v)
    }


def update_node_snapshot(node_id, data, received_at=None):
    """v2 packets are complete snapshots; legacy packets retain partial-update semantics."""
    readings = _extract_readings(node_id, data)
    version = data.get("data_version", 1)
    if version not in (1, 2):
        return
    info = state.mqtt_latest_data[node_id]
    if version == 2:
        # Keep main's skipped-event history working with both v2 firmware builds
        # and legacy numeric flags, even if the node's metric list predates it.
        readings["skipped"] = int(data.get("feeding_state") == "skipped")
        # Always carry feeding_score on v2 snapshots even when an older
        # hardware_config.toml `metrics` whitelist does not list it yet.
        if "feeding_score" in data:
            score_val = data.get("feeding_score")
            if score_val is None or (
                isinstance(score_val, (int, float))
                and not isinstance(score_val, bool)
                and math.isfinite(score_val)
            ):
                readings["feeding_score"] = score_val
        declared = state.hardware_manager.mqtt_nodes.get(node_id, {}).get("metrics", [])
        for key in set(info["data"]) | set(declared):
            readings.setdefault(key, None)
        readings.update({k: data.get(k) for k in SNAPSHOT_METADATA
                         if k not in {"received_at", "stale"}})
        if data.get("water_temp_valid") is not True:
            readings["water_temp"] = None
        # Replace atomically so readers cannot observe half an updated snapshot.
        info["data"] = readings
    else:
        if isinstance(data.get("skipped"), (int, float)) and data["skipped"] in (0, 1):
            readings["skipped"] = int(data["skipped"])
        previous = info["data"]
        if previous.get("data_version") == 2:
            # Firmware rollback: old packets must select the legacy UI again.
            cleared = {k: None for k in SNAPSHOT_METADATA | {"feeding_score"}}
            aggregator_data = {**cleared, **readings}
            previous = {k: v for k, v in previous.items()
                        if k not in SNAPSHOT_METADATA and k != "feeding_score"}
        else:
            aggregator_data = readings
        if "fed_time" in data:
            readings["fed_time"] = data["fed_time"]
        elif data.get("fed") == 0:
            readings["fed_time"] = None
        if data.get("fed") == 1 and readings.get("fed_time") in ("00:00", "", None):
            # Legacy firmware has no reliable action timestamp before NTP sync.
            # Preserve main's fallback using an existing archived feeding event;
            # v2 timestamps are device-owned and must never be fabricated here.
            import core.database as db
            first_time = db.query_today_first_fed_time(node_id)
            if isinstance(first_time, str) and first_time:
                readings["fed_time"] = first_time
        info["data"] = {**previous, **readings}
    info["received_at"] = time.time() if received_at is None else received_at
    info["received_mono"] = time.monotonic() if received_at is None else None
    info["updated"] = True
    from core.logic.sensor_aggregator import aggregator
    metadata = state.hardware_manager.mqtt_nodes.get(node_id, {}).get("metric_metadata", {})
    aggregator.record_sample(node_id, readings if version == 2 else {**aggregator_data, **readings}, metadata)


def node_snapshot(info, now=None):
    result = info["data"].copy()
    received = info.get("received_at")
    received_mono = info.get("received_mono")
    result["received_at"] = received
    if now is None and received_mono is not None:
        result["stale"] = (time.monotonic() - received_mono) > 30
    else:
        result["stale"] = received is None or (time.time() if now is None else now) - received > 30
    return result


_actuator_topic_cache_id = None
_actuator_feedback_map = {}
_actuator_status_map = {}


def _actuator_topic_maps():
    """按 state.hardware_manager.actuators 对象身份缓存继电器主题映射，避免每包双层扫描。"""
    global _actuator_topic_cache_id, _actuator_feedback_map, _actuator_status_map
    actuators = state.hardware_manager.actuators
    cache_id = id(actuators)
    if cache_id == _actuator_topic_cache_id:
        return _actuator_feedback_map, _actuator_status_map

    fb_map = {}
    st_map = {}
    for node_id, acts in actuators.items():
        for act_id, actuator in acts.items():
            act_topic = getattr(actuator, "topic", None)
            if not act_topic:
                continue
            fb_map[act_topic] = (node_id, act_id, actuator)
            st_map[f"{act_topic}/status"] = (node_id, act_id)

    _actuator_topic_cache_id = cache_id
    _actuator_feedback_map = fb_map
    _actuator_status_map = st_map
    return fb_map, st_map


def _is_mqtt_retained(msg):
    """安全判断 MQTT 消息是否为 retained（兼容未显式配置 retain 属性的测试 MagicMock）。"""
    retain = getattr(msg, "retain", False)
    return bool(retain) if isinstance(retain, (bool, int)) else False


def on_mqtt_message(client, userdata, msg):
    try:
        payload = msg.payload.decode("utf-8")
        data = json.loads(payload)
        if not isinstance(data, dict):
            raise ValueError("MQTT payload must be an object")
        topic = msg.topic

        # 最高频路径优先：传感器遥测与配置状态走 O(1) 哈希表，不触发维护/执行器逻辑
        if topic in state.mqtt_topic_to_node:
            update_node_snapshot(state.mqtt_topic_to_node[topic], data)
            return

        if topic in state.mqtt_config_topic_to_node:
            node_id = state.mqtt_config_topic_to_node[topic]
            state.node_config_state[node_id] = {
                **data,
                "_received_at": time.time(),
                "_received_mono": time.monotonic(),
            }
            logger.info("📥 收到节点 %s 配置状态回报: %s", node_id, data)
            return

        if topic.endswith("/maintenance/state"):
            from core.logic.maintenance import receive as maintenance_receive, topics as maintenance_topics
            if topic in maintenance_topics():
                if not getattr(msg, "retain", False):
                    maintenance_receive(topic, data)
                return

        if topic.endswith("/plug/state"):
            from core.logic.plug_maintenance import receive as plug_maint_receive, topics as plug_maint_topics
            if topic in plug_maint_topics():
                if not getattr(msg, "retain", False):
                    plug_maint_receive(topic, data)
                return

        # 继电器 LWT/状态 或 开关回报：O(1) 查表，回报只记到所属节点的灯上——
        # 不是灯的继电器（MQTT 水泵之类）的回报不该被当成灯的状态。
        fb_map, st_map = _actuator_topic_maps()
        retained = _is_mqtt_retained(msg)
        if topic in st_map:
            node_id, act_id = st_map[topic]
            from core.logic.light import light_config, record_light_status
            cfg = light_config(node_id)
            if cfg is not None and cfg.get("actuator_id", "light") == act_id:
                record_light_status(node_id, data, retained=retained)
            return

        if topic in fb_map:
            node_id, act_id, actuator = fb_map[topic]
            from core.logic.light import light_config, record_light_feedback
            cfg = light_config(node_id)
            if cfg is None or cfg.get("actuator_id", "light") != act_id:
                return
            # 回报里用什么字面量表示开/关由驱动按配置解析；
            # 即使处于拍照补光的忽略窗口，收到回报也说明插座在线
            status = actuator.parse_feedback(data.get("information", ""))
            if status:
                source = data.get("source") if isinstance(data.get("source"), str) else None
                record_light_feedback(node_id, status, source=source, retained=retained)
            return

    except (UnicodeDecodeError, ValueError) as e:
        # 节点发来非 JSON 报文：常见于固件升级期间，不致命但要能查。
        # 固件若持续发坏包，频率等同于其上报频率，同样需要折叠
        log_failure(logger, f"mqtt:parse:{msg.topic}",
                    "MQTT 报文解析失败 (topic=%s): %s", msg.topic, e)
    except Exception:
        logger.exception("MQTT 消息处理异常 (topic=%s)", msg.topic)
