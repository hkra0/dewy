import copy
import hmac
import logging
import os
import re
import time
from datetime import datetime

from api.http_server import (
    FileResponse,
    HTTPException,
    Request,
    Response,
    Router,
    parse_bool_field,
    parse_float_field,
    parse_int_field,
    parse_str_field,
    query_bool,
    query_int,
    query_str,
)
import core.state as state
import core.config as config
import core.database as db
from core.logic.feeding import enrich_feeding_snapshot, send_feeding_action
from core.logic.node_config import config_status
from core.mqtt_handler import is_mqtt_connected
from core.logic import (
    trigger_watering,
    get_effective_light_times,
    get_system_stats,
    get_device_model,
    is_local_node_stale,
    compute_next_boundary,
    set_light,
    set_manual_light,
    capture_light_node,
    light_nodes,
    light_state,
    light_health,
    light_uses_mqtt,
    query_light,
    publish_light_schedule,
    capture_photo,
    daily_photo_capture,
    node_capabilities,
    water_nodes,
    watering_alerts,
    watering_forecasts,
    season_status,
    clear_forecast_cache,
    clear_alerts_cache,
    watering_safety_status,
    watering_block_reason,
    set_manual_emergency_stop,
)

logger = logging.getLogger(__name__)


def verify_pi_token(request: Request):
    """校验 BFF(Worker) → Pi 的共享密钥。

    挂在 router.before_request 上而不是逐个端点写：新增端点自动受保护，
    漏写一处就是一个鉴权洞——这正是 AGENTS.md「八、鉴权」强调的"无旁路"。
    要放开某个端点必须显式声明，不会因为忘了粘贴而默默敞开。
    """
    token = request.headers.get("X-BFF-To-Pi-Token")
    if not token or not hmac.compare_digest(token, state.PI_SECRET_TOKEN):
        raise HTTPException(status_code=403, detail="Forbidden")


router = Router(before_request=verify_pi_token)


def _json_dict(request: Request, allow_empty: bool = False) -> dict:
    payload = request.json(allow_empty=allow_empty)
    if payload is None:
        return {}
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="Request body must be a JSON object")
    return payload


@router.get("/api/maintenance/{node_id}")
def maintenance_status(request: Request, node_id: str):
    from core.logic.maintenance import status
    after = query_int(request.query, "after", 0)
    try:
        return status(node_id, max(0, after))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/api/maintenance/{node_id}/firmware", status_code=202)
def maintenance_update(request: Request, node_id: str):
    from core.logic.maintenance import MAX_FIRMWARE, start_update
    content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if content_type != "application/octet-stream":
        raise HTTPException(status_code=415, detail="Send application/octet-stream firmware.bin")
    # 流式落临时文件并按字节上限拦截（兼容无 Content-Length 的 chunked 传输），
    # 避免 4 MiB 固件在内存里双份拷贝（8 MiB 峰值 → < 64 KB）。
    tmp_file, _ = request.stream_to_tempfile(MAX_FIRMWARE, too_large_detail="Firmware exceeds 4 MiB")
    try:
        return start_update(node_id, tmp_file)
    except ValueError as exc:
        tmp_file.close()
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        tmp_file.close()
        raise HTTPException(status_code=409, detail=str(exc))
    except Exception:
        tmp_file.close()
        raise


@router.get("/api/light-plug/{node_id}")
def light_plug_status(request: Request, node_id: str):
    from core.logic.plug_maintenance import status
    after = query_int(request.query, "after", 0)
    try:
        return status(node_id, max(0, after))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/api/light-plug/{node_id}/action")
def light_plug_action(request: Request, node_id: str):
    from core.logic.plug_maintenance import send_action
    try:
        payload = request.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("op"), str):
            raise ValueError("Missing action op")
        return send_action(node_id, payload["op"], payload.get("params"))
    except HTTPException as exc:
        raise HTTPException(status_code=400, detail=exc.detail)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.post("/api/light-plug/{node_id}/firmware", status_code=202)
def light_plug_firmware_update(request: Request, node_id: str):
    from core.logic.plug_maintenance import MAX_FIRMWARE, start_update
    content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if content_type != "application/octet-stream":
        raise HTTPException(status_code=415, detail="Send application/octet-stream firmware.bin")
    tmp_file, _ = request.stream_to_tempfile(MAX_FIRMWARE, too_large_detail="Firmware exceeds 1 MiB")
    try:
        return start_update(node_id, tmp_file)
    except ValueError as exc:
        tmp_file.close()
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        tmp_file.close()
        raise HTTPException(status_code=409, detail=str(exc))
    except Exception:
        tmp_file.close()
        raise


# 允许发给前端的节点字段。白名单而非黑名单：hardware_config 的节点段里还放着
# ESP32 的构建参数（wifi_password、mqtt_host…），逐个去黑名单迟早漏一个，
# 而这个端点只要 viewer key 就能读。
_PUBLIC_NODE_FIELDS = ("type", "description", "settings_schema", "settings_presets", "metric_metadata")


@router.get("/api/nodes")
def get_nodes(request: Request = None):
    """节点列表与各节点的能力。

    前端据此决定显示哪些卡片与页签。能力由 `logic.node_capabilities` 算而不是
    让前端翻原始配置：水泵/灯的执行器 id 是可配的，相机也可能压根没在配置里
    出现（此时用默认相机），每日照片还能被开关关掉——这些判断规则不该散落在
    五个前端模块里各写一份。此处只负责组装响应。

    能力放在这个端点而不是 `/api/config`：后者要浇水密钥，而页签显隐对只有
    viewer key 的访客同样要成立。
    """
    hm = state.hardware_manager

    result = {}
    for node_id, node_info in hm.nodes.items():
        public = {k: node_info[k] for k in _PUBLIC_NODE_FIELDS if k in node_info}
        public["sensors"] = sorted(hm.local_sensors.get(node_id, {}))
        public["actuators"] = sorted(hm.actuators.get(node_id, {}))
        public["capabilities"] = node_capabilities(node_id)
        result[node_id] = public

    return result


def _default_node_id(preferred="main", candidates=None):
    """缺省 node_id 解析：优先兼容历史默认值，若该节点不存在则回退到首个可用节点。"""
    if candidates is None:
        candidates = list(getattr(state.hardware_manager, "nodes", {}))
    if preferred in candidates or not candidates:
        return preferred
    return candidates[0]


def _service_status():
    """根据后台线程心跳判断服务健康状态（未启动后台线程的测试环境默认 Healthy）。"""
    heartbeats = getattr(state, "bg_heartbeats", None)
    if not isinstance(heartbeats, dict) or not heartbeats:
        return "Healthy"
    now = time.monotonic()
    limits = {"sensor-poll": 300.0, "light-sched": 900.0, "bg-logger": 4200.0}
    for name, limit in limits.items():
        ts = heartbeats.get(name)
        if ts is not None and (now - ts) > limit:
            return "Degraded"
    return "Healthy"


@router.get("/api/monitor")
def get_monitor_data(request: Request = None):
    from core.mqtt_handler import node_snapshot
    nodes_data = {}

    local_updated = getattr(state, "local_last_updated", {})
    for node_id in state.hardware_manager.local_sensors:
        if node_id in state.local_latest_data:
            snap = state.local_latest_data[node_id].copy()
            if isinstance(local_updated, dict) and node_id in local_updated:
                snap["received_at"] = local_updated[node_id][0]
                snap["stale"] = is_local_node_stale(node_id)
            nodes_data[node_id] = snap

    for node_id, info in state.mqtt_latest_data.items():
        nodes_data[node_id] = enrich_feeding_snapshot(node_id, node_snapshot(info))

    return {
        "timestamp": int(time.time()),
        "nodes": nodes_data,
        # 每个配了灯的节点一项。前端按当前设备取自己那盏。
        "lights": {n: light_state(n)["status"] for n in light_nodes()},
        "light_health": {n: light_health(n) for n in light_nodes()},
        "watering_alerts": watering_alerts(),
        "watering_forecast": watering_forecasts(),
        "system_health": get_system_stats(),
        "system": {"device": get_device_model(), "status": _service_status()},
    }


def get_image(live: bool = False, hq: bool = False, since: int = 0):
    """返回预览图。

    `live=true` 才会真正驱动相机抓新图；不带 live 时只是把磁盘上
    已有的那张发回去。

    `since` 是客户端已持有的图片时间戳（秒）。前端 30 秒轮询一次，而这张
    图只在有人显式请求 live 时才会被重写——不带条件的话，每次轮询都在重下
    同一张几十 KB 的 JPEG，穿过 Cloudflare 与隧道白烧流量。带上 since 后
    未变更直接回 304，仍然保留了"别的客户端拍了新图，本客户端下一轮就能
    看到"的语义。
    """
    target_path = state.TMP_IMG_HQ_PATH if hq else state.TMP_IMG_PATH

    # 条件请求只对非 live 有意义：live 的整个目的就是拍一张新的。
    if not live and since > 0 and os.path.exists(target_path):
        if int(os.path.getmtime(target_path)) <= since:
            return Response(status_code=304, headers={"Cache-Control": "no-store"})

    if live:
        requested_at = time.time()
        try:
            os.makedirs(os.path.dirname(target_path), exist_ok=True)
            capture_photo(target_path, hq=hq, requested_at=requested_at)
        except Exception:
            logger.exception("实时拍照失败 (hq=%s)", hq)
    if os.path.exists(target_path):
        img_timestamp = str(int(os.path.getmtime(target_path)))
        return FileResponse(
            target_path,
            media_type="image/jpeg",
            headers={"Cache-Control": "no-store", "X-Image-Timestamp": img_timestamp},
        )
    raise HTTPException(status_code=404, detail="Image not ready")


@router.get("/api/image")
def _get_image_route(request: Request):
    return get_image(
        live=query_bool(request.query, "live", False),
        hq=query_bool(request.query, "hq", False),
        since=query_int(request.query, "since", 0),
    )


def _group_metrics(rows):
    """[(时间桶, key, 值), ...] → {时间桶: {key: 值}}。

    同一个桶里同名 key 出现多次时后者覆盖前者（24h 视图里一分钟内
    多次采样才会发生），与 node_data 那边"同一时刻只留一行"的行为一致。
    """
    grouped = {}
    for bucket, key, value in rows:
        if value is None:
            continue
        grouped.setdefault(bucket, {})[key] = round(value, 2)
    return grouped


def get_history_data(hist_type: str = "24h", node_id: str = "main"):
    try:
        if hist_type == "watering":
            rows = db.query_watering_history(node_id)
            return [{"time": r[0], "duration": r[1],
                     "soil": round(r[2], 1) if r[2] is not None else None,
                     "pulses": r[3] if r[3] is not None else 1,
                     "soil_after": round(r[4], 1) if r[4] is not None else None} for r in rows]

        elif hist_type == "daily":
            with db.get_conn():
                rows, water_rows = db.query_daily_history(node_id)
                extra_map = _group_metrics(db.query_daily_metrics(node_id))
                temp_dist_map = db.query_daily_temp_distribution(node_id)
            watering_map = {r[0]: round(r[1], 1) if r[1] is not None else 0 for r in water_rows}
            rows = list(rows)
            rows.reverse()
            return [{"time": r[0][5:], "temp": round(r[1], 1) if r[1] is not None else None,
                     "temp_dist": temp_dist_map.get(r[0]),
                     "hum": round(r[2], 1) if r[2] is not None else None,
                     "soil": round(r[3], 1) if r[3] is not None else None,
                     "pressure": round(r[4], 1) if r[4] is not None else None,
                     "water": watering_map.get(r[0], 0),
                     "extra": extra_map.get(r[0], {})} for r in rows]

        elif hist_type == "7d":
            with db.get_conn():
                sensor_rows, water_rows = db.query_7d_history(node_id)
                extra_map = _group_metrics(db.query_7d_metrics(node_id))

            timeline = {}
            for r in sensor_rows:
                hour_full = r[0]
                time_str = hour_full[5:]
                epoch = int(r[5]) if r[5] is not None else 0
                timeline[time_str] = {
                    "time": time_str,
                    "epoch": epoch,
                    "temp": round(r[1], 1) if r[1] is not None else None,
                    "hum": round(r[2], 1) if r[2] is not None else None,
                    "soil": round(r[3], 1) if r[3] is not None else None,
                    "pressure": round(r[4], 1) if r[4] is not None else None,
                    "water": 0,
                    "extra": extra_map.get(hour_full, {}),
                }

            for w in water_rows:
                if w[0] is None or w[1] is None:
                    continue
                hour_full = w[0]
                time_str = hour_full[5:]
                dur = float(w[1])
                soil_val = round(w[2], 1) if w[2] is not None and w[2] >= 0 else None
                epoch = int(w[3]) if w[3] is not None else 0
                if time_str in timeline:
                    timeline[time_str]["water"] = round(timeline[time_str]["water"] + dur, 1)
                    if timeline[time_str]["soil"] is None and soil_val is not None:
                        timeline[time_str]["soil"] = soil_val
                else:
                    timeline[time_str] = {
                        "time": time_str,
                        "epoch": epoch,
                        "temp": None,
                        "hum": None,
                        "soil": soil_val,
                        "pressure": None,
                        "water": round(dur, 1),
                        "extra": extra_map.get(hour_full, {}),
                    }

            sorted_points = sorted(timeline.values(), key=lambda x: x["epoch"])
            return [{"time": p["time"],
                     "temp": p["temp"],
                     "hum": p["hum"],
                     "soil": p["soil"],
                     "pressure": p["pressure"],
                     "water": p["water"] if p["water"] > 0 else 0,
                     "extra": p["extra"]} for p in sorted_points]

        else:  # 24h
            with db.get_conn():
                sensor_rows, water_rows = db.query_24h_history(node_id)
                extra_map = _group_metrics(db.query_24h_metrics(node_id))

            timeline = {}
            for r in sensor_rows:
                time_str = r[0]
                epoch = int(r[5]) if r[5] is not None else 0
                timeline[time_str] = {
                    "time": time_str,
                    "epoch": epoch,
                    "temp": round(r[1], 1) if r[1] is not None else None,
                    "hum": round(r[2], 1) if r[2] is not None else None,
                    "soil": round(r[3], 1) if r[3] is not None else None,
                    "pressure": round(r[4], 1) if r[4] is not None else None,
                    "water": 0,
                    "extra": extra_map.get(time_str, {}),
                }

            for w in water_rows:
                if w[0] is None or w[1] is None:
                    continue
                time_str = w[0]
                dur = float(w[1])
                soil_val = round(w[2], 1) if w[2] is not None and w[2] >= 0 else None
                epoch = int(w[3]) if w[3] is not None else 0
                if time_str in timeline:
                    timeline[time_str]["water"] = round(timeline[time_str]["water"] + dur, 1)
                    if timeline[time_str]["soil"] is None and soil_val is not None:
                        timeline[time_str]["soil"] = soil_val
                else:
                    timeline[time_str] = {
                        "time": time_str,
                        "epoch": epoch,
                        "temp": None,
                        "hum": None,
                        "soil": soil_val,
                        "pressure": None,
                        "water": dur,
                        "extra": extra_map.get(time_str, {}),
                    }

            sorted_points = sorted(timeline.values(), key=lambda x: x["epoch"])
            return [{"time": p["time"],
                     "temp": p["temp"],
                     "hum": p["hum"],
                     "soil": p["soil"],
                     "pressure": p["pressure"],
                     "water": p["water"] if p["water"] > 0 else 0,
                     "extra": p["extra"]} for p in sorted_points]
    except Exception:
        logger.exception("查询历史数据失败 (type=%s node=%s)", hist_type, node_id)
        return []


@router.get("/api/history")
def _get_history_route(request: Request):
    return get_history_data(
        hist_type=query_str(request.query, "hist_type", "24h"),
        node_id=query_str(request.query, "node_id", _default_node_id("main")),
    )


def get_extra_metrics(node_id: str = "main", key: str = None, hours: int = 24):
    """node_data 固定列之外的测量量（照度、EC、CO₂…）。

    不带 key 时列出该节点有哪些指标及其最新值；带 key 时返回该指标的历史序列。
    内置图表只画固定列，这些指标供外部消费与自定义前端使用。
    """
    try:
        if key:
            points = db.query_metric_history(node_id, key, hours=hours)
            return {"node_id": node_id, "key": key,
                    "points": [{"time": t, "value": v} for t, v in points]}
        with db.get_conn():
            return {"node_id": node_id,
                    "keys": db.query_metric_keys(node_id),
                    "latest": db.query_latest_metrics(node_id)}
    except Exception:
        logger.exception("查询额外指标失败 (node=%s key=%s)", node_id, key)
        return {"node_id": node_id, "keys": [], "latest": {}}


@router.get("/api/metrics")
def _get_extra_metrics_route(request: Request):
    return get_extra_metrics(
        node_id=query_str(request.query, "node_id", _default_node_id("main")),
        key=query_str(request.query, "key", None),
        hours=query_int(request.query, "hours", 24),
    )


@router.post("/api/water")
def trigger_manual_watering(request: Request):
    data = _json_dict(request)
    duration = parse_float_field(data.get("duration", 0.5), "duration")
    node_id = parse_str_field(data.get("node_id", _default_node_id("main", water_nodes())), "node_id")
    duration = max(0.1, min(duration, 1.0))

    blocked = watering_block_reason(node_id)
    if blocked:
        raise HTTPException(status_code=423, detail=f"Pump safety lock active: {blocked}")

    soil_pct = -1.0
    reading = state.hardware_manager.read_local_node(node_id)
    if reading and "soil_moisture" in reading and reading["soil_moisture"] is not None:
        soil_pct = reading["soil_moisture"]

    success = trigger_watering(node_id, soil_pct, duration)

    if success:
        return {"status": "success"}
    raise HTTPException(status_code=500, detail="Hardware error or pump not configured")


@router.post("/api/water/emergency-stop")
def set_pump_emergency_stop(request: Request):
    """落下或解除人工急停。

    落闸会先持久化，再立即尝试把执行器切到 OFF；解除只清人工锁，
    传感器异常联锁若仍存在，水泵仍保持锁定。
    """
    data = _json_dict(request)
    active = parse_bool_field(data.get("active", True), "active")
    node_id = parse_str_field(data.get("node_id", _default_node_id("main", water_nodes())), "node_id")
    status = set_manual_emergency_stop(node_id, active)
    return {"status": "success", "watering_safety": status}


@router.get("/api/config")
def get_config_endpoint(request: Request = None):
    res = config.global_config.copy()
    effective = {}
    for node_id in light_nodes():
        on_m, off_m = get_effective_light_times(node_id)
        effective[node_id] = {"on": f"{on_m//60:02d}:{on_m%60:02d}", "off": f"{off_m//60:02d}:{off_m%60:02d}"}
    res["effective_light_times"] = effective
    res["watering_safety"] = {n: watering_safety_status(n) for n in water_nodes()}
    res["watering_season"] = {n: season_status(n) for n in water_nodes()}
    res["node_config_status"] = config_status()
    return res


@router.post("/api/config")
def update_config(request: Request):
    try:
        cfg = request.json()
        if not isinstance(cfg, dict):
            raise ValueError("Configuration must be an object")
        from core.logic.node_config import validate_node_settings
        validate_node_settings(cfg.get("node_settings", {}))
        old_ns = copy.deepcopy(config.global_config.get("node_settings", {}))
        config.save_config(cfg)
        clear_forecast_cache()
        clear_alerts_cache()
        new_ns = config.global_config.get("node_settings", {})

        try:
            from core.logic.node_config import push_node_settings
            all_nodes = set(list(old_ns.keys()) + list(new_ns.keys()))
            for nid in all_nodes:
                if old_ns.get(nid) != new_ns.get(nid):
                    push_node_settings(nid)
        except Exception:
            logger.exception("保存配置后推送节点设置失败")

        for nid in light_nodes():
            publish_light_schedule(nid)

        return {"status": "success", "node_config_status": config_status()}
    except HTTPException as exc:
        logger.warning("配置更新请求体非法: %s", exc.detail)
        raise HTTPException(status_code=400, detail=exc.detail)
    except ValueError as e:
        logger.warning("配置更新请求体非法: %s", e)
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/api/light")
def toggle_manual_light(request: Request):
    # 请求体可省略：旧版前端不带 node_id，按 main（或首个有灯节点）处理
    data = _json_dict(request, allow_empty=True)
    node_id = parse_str_field(data.get("node_id", _default_node_id("main", light_nodes())), "node_id")
    if node_id not in light_nodes():
        raise HTTPException(status_code=404, detail="No light on this node")
    if light_uses_mqtt(node_id):
        if not is_mqtt_connected():
            raise HTTPException(status_code=500, detail="MQTT not connected")
        if light_health(node_id)["online"] is False:
            # 插座已知离线时不改写开关态、不置 manual_override、也不向 broker 写 retained a1/b1
            # （避免恢复连网后按旧点击意外开灯），只发一次只读探测便于刚恢复的插座尽快上线。
            query_light(node_id)
            raise HTTPException(status_code=503, detail="Light plug is offline")
    # 只挡正在给相机补光的那盏灯：主节点拍照时切 aqua 的灯不影响曝光
    if state.camera_in_progress and node_id == capture_light_node():
        raise HTTPException(status_code=409, detail="Camera capture in progress")

    ls = light_state(node_id)
    turn_on = ls["status"] != "ON"
    if set_manual_light(node_id, turn_on):
        return {"status": "success"}
    raise HTTPException(status_code=500, detail="Hardware error or light relay not configured")


@router.post("/api/feeding")
def control_feeding(request: Request):
    """远程记录喂食或撤销当日已喂食/跳过记录，转发给 ESP32 节点状态机执行。"""
    data = _json_dict(request)
    if "action" not in data:
        raise HTTPException(status_code=422, detail="Missing required field: action")
    mqtt_nodes = list(getattr(state.hardware_manager, "mqtt_nodes", {}))
    node_id = parse_str_field(data.get("node_id", _default_node_id("aqua", mqtt_nodes)), "node_id")
    action = parse_str_field(data["action"], "action")
    try:
        return send_feeding_action(node_id, action)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except RuntimeError as exc:
        msg = str(exc)
        if msg == "MQTT not connected":
            raise HTTPException(status_code=500, detail=msg)
        raise HTTPException(status_code=409, detail=msg)


@router.post("/api/photo/retake")
def retake_daily_photo(request: Request):
    """立即重拍当日照片（设置页的手动入口）。

    路径特意不写成 `/api/photos/retake`：Worker 里 `/api/photos/` 整个前缀
    归 viewer key 管，落在那下面等于把一个会驱动硬件的端点降级成只读鉴权。

    两个失败码前端要分开处理，所以不能共用 409——Worker 只透传状态码，
    会把 body 换成自己的错误 JSON，detail 到不了浏览器：
      409 当天已有照片，需要用户确认覆盖（前端据此进入"再点一次"状态）
      423 相机正忙，稍后再试
    """
    force = query_bool(request.query, "force", False)
    if state.camera_in_progress:
        raise HTTPException(status_code=423, detail="Camera capture in progress")

    today = datetime.now().strftime("%Y-%m-%d")
    if not force and db.photo_exists(today):
        raise HTTPException(status_code=409, detail="Photo already exists for today")

    if not daily_photo_capture(force=True):
        raise HTTPException(status_code=500, detail="Capture failed")
    return {"status": "success", "date": today}


@router.get("/api/photos")
def get_photo_list(request: Request = None):
    try:
        rows = db.query_photos_desc()
        return [{"date": r[0], "size": r[1], "thumb_size": r[2], "timestamp": str(r[3]) if r[3] else ""} for r in rows]
    except Exception:
        logger.exception("查询照片列表失败")
        return []


@router.get("/api/photos/{date}")
def get_photo(request: Request, date: str):
    thumb = query_bool(request.query, "thumb", False)
    # 验证日期格式
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        raise HTTPException(status_code=400, detail="Invalid date format, use YYYY-MM-DD")

    if thumb:
        target = os.path.join(state.THUMB_DIR, f"{date}.jpg")
    else:
        target = os.path.join(state.PHOTO_DIR, f"{date}.jpg")

    if os.path.exists(target):
        if date == datetime.now().strftime("%Y-%m-%d"):
            cache_header = "no-cache, no-store, must-revalidate"
        else:
            cache_header = "private, max-age=86400"
        return FileResponse(target, media_type="image/jpeg", headers={"Cache-Control": cache_header})
    raise HTTPException(status_code=404, detail="Photo not found")


@router.post("/api/photos/export")
def export_photos_timelapse(request: Request):
    """启动后台延时导出任务，或直接返回已存在的有效暂存文件。若已有任务正在进行则返回 409。"""
    data = _json_dict(request, allow_empty=True)
    fmt = parse_str_field(data.get("format", "mp4"), "format")
    quality = parse_str_field(data.get("quality", "hd"), "quality")
    fps = parse_float_field(data.get("fps", 4.0), "fps")
    watermark = parse_bool_field(data.get("watermark", True), "watermark")
    max_frames = parse_int_field(data.get("max_frames", 120), "max_frames")
    try:
        from core.logic.photo_export import start_async_export
        result = start_async_export(
            export_format=fmt,
            quality=quality,
            fps=fps,
            watermark=watermark,
            max_frames=max_frames,
        )
        if not result or result.get("status") == "busy":
            raise HTTPException(status_code=409, detail="Export already in progress")
        return result
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("启动后台导出延时文件失败")
        raise HTTPException(status_code=500, detail=f"Failed to start export: {e}")


@router.get("/api/photos/export/status")
def get_export_status_endpoint(request: Request = None):
    """获取当前延时导出任务的运行状态、进度与完成信息。"""
    from core.logic.photo_export import get_export_status
    return get_export_status()


@router.get("/api/photos/export/download")
def download_export_file(request: Request = None):
    """下载最新生成的延时文件。"""
    from core.logic.photo_export import get_latest_export_file
    res = get_latest_export_file()
    if not res:
        raise HTTPException(status_code=404, detail="No export file ready for download")

    fpath, filename, media_type = res
    return FileResponse(
        fpath,
        media_type=media_type,
        filename=filename,
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f'attachment; filename="{filename}"',
        },
    )
