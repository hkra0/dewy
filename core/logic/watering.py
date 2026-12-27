"""浇水控制：脉冲式闭环浇水与土壤读数的离群值过滤。

每个节点至多一个自动浇水的水泵，配置在 `auto_water.<node_id>`，
各节点的阈值、学到的浇水响应与安全状态互不影响。

脉冲浇水流程：
  触发条件：soil_moisture < 触发线且距上次浇水超过 min_interval_hours
            （触发线与目标线会随季节下调，见 season.py）
  执行过程：循环（最多 max_pulses 次）→ 启泵 duration 秒 → 等待 pulse_interval 秒
            → 读取实时土壤湿度 → 预测稳定后的湿度 → 达到 target_moisture 即停止
  安全机制：最大脉冲数限制防止传感器故障导致无限泵水；
            连续几个脉冲湿度不动则判为水泵空转，提前停泵并提醒
"""

from contextlib import nullcontext
import logging
import math
import time
from datetime import datetime, timedelta, timezone

import core.state as state
import core.config as config
import core.database as db
from core.logfold import log_failure
from core.logic import drying, season, watering_model

logger = logging.getLogger(__name__)

DEFAULT_PUMP_ACTUATOR_ID = "pump"

# 读数到这个值就无条件停泵：再往上探头已接近饱和，预测值不再可信。
SENSOR_CEILING = 95.0

# 水泵空转判定。一次会话里湿度上升不到 SUPPLY_MIN_RISE 视为没进水。
SUPPLY_MIN_RISE = 3.0
SUPPLY_PROBE_PULSES = 3         # 打到第几个脉冲仍没动静就停；疑似空转期间也只试这么多个
SUPPLY_RESPONSIVE_RISE = 10.0   # 该节点历史瞬时上升达到此值，才敢在会话中途就判空转
SUPPLY_SETTLE_HOURS = 3.0       # 探头滞后的节点，要等水渗到探头之后才能下结论
SUPPLY_LOOKBACK = 10

# "几天后浇水"与"水泵空转"要翻历史表，而前端 30 秒轮询一次、归档 10 分钟才一条。
FORECAST_CACHE_SEC = 600
ALERTS_CACHE_SEC = 120
_forecast_cache = {}
_alerts_cache = {}


def _db_scope():
    """在真实 DAL 下复用单连接，兼容单测里的桩模块。"""
    get_conn = getattr(db, "get_conn", None)
    return get_conn() if callable(get_conn) else nullcontext()


def _pump_trigger_kwargs(node_id, pump_id):
    """若该节点水泵是 MQTT 执行器（带字符串 topic），附带 mqtt_client；本地继电器不传。"""
    hm = getattr(state, "hardware_manager", None)
    get_act = getattr(hm, "get_actuator", None)
    act = get_act(node_id, pump_id) if callable(get_act) else None
    if isinstance(getattr(act, "topic", None), str):
        return {"mqtt_client": state.global_mqtt_client}
    return {}


def water_config(node_id):
    """该节点的自动浇水配置；没配水泵时返回 None。"""
    cfg = config.global_config.get("auto_water", {}).get(node_id)
    return cfg if isinstance(cfg, dict) else None


def water_nodes():
    """配置了自动浇水、且水泵执行器确实加载成功的节点。"""
    actuators = state.hardware_manager.actuators
    return [
        node_id for node_id, cfg in config.global_config.get("auto_water", {}).items()
        if isinstance(cfg, dict) and pump_actuator_id(node_id) in actuators.get(node_id, {})
    ]


def pump_actuator_id(node_id):
    """该节点水泵执行器在 hardware_config 里的 id。

    别人的接线未必也叫 pump（常见 pump_a / pump_b），
    因此可在 data/config.json 的 auto_water.<node_id>.actuator_id 里改。
    """
    return (water_config(node_id) or {}).get("actuator_id", DEFAULT_PUMP_ACTUATOR_ID)


def season_status(node_id):
    """该节点当前的季节状态与实际生效的两条线。

    取浇水线一律走这里，不要直接读配置里的 threshold / target_moisture——
    那是用户为生长期设定的值，休眠期实际用的更低。
    查库失败时退回用户设定的原值：季节调节是锦上添花，不能因此浇不了水。
    """
    cfg = water_config(node_id) or config.WATER_DEFAULTS
    mean = None
    try:
        mean = season.mean_temperature(db.query_daily_temperature(node_id, season.WINDOW_DAYS))
    except Exception as e:
        log_failure(logger, f"water:season:{node_id}",
                    "查询近期气温失败，浇水线按生长期处理 (Node: %s): %s", node_id, e)
    active = season.current_activity(cfg, mean)
    threshold, target = season.lines(cfg, active)
    return {"mode": cfg.get("season_mode", "grow"), "activity": round(active, 2),
            "mean_temp": None if mean is None else round(mean, 1),
            "threshold": threshold, "target": target}


def lowest_recent_target(node_id, days):
    """最近 days 天里用过的最低目标线，供 ABC 判断这段时间有没有真的浇透过。

    只看今天不够：开春刚恢复生长期时，统计窗口里仍全是冬天控水的读数。
    """
    cfg = water_config(node_id) or config.WATER_DEFAULTS
    if cfg.get("season_mode", "grow") != "auto":
        return season.lines(cfg, season.current_activity(cfg, None))[1]
    daily = db.query_daily_temperature(node_id, days + season.WINDOW_DAYS)
    return min(season.lines(cfg, season.current_activity(cfg, season.mean_temperature(daily, end)))[1]
               for end in range(days + 1))


def watering_forecast(node_id):
    """预计还有几天自动浇水；不会自动浇或没有先例可循时返回 None。"""
    cfg = water_config(node_id)
    if cfg is None or not cfg.get("enabled", False):
        return None
    soil = (state.local_latest_data.get(node_id) or {}).get("soil_moisture")
    if soil is None:
        return None
    now = time.monotonic()
    cached = _forecast_cache.get(node_id)
    if cached is None or now >= cached[0]:
        with _db_scope():
            if watering_block_reason(node_id):
                return None
            # 最后一段是还没走完的这次：不能当先例，只取它的近期气温
            *past, ongoing = db.query_dry_downs(node_id) or [[]]
            cached = (now + FORECAST_CACHE_SEC, season_status(node_id)["threshold"],
                      past, drying.recent_temperature(ongoing), False)
            _forecast_cache[node_id] = cached
    else:
        if cached[4]:
            return None
    _, line, past, temp_now, _ = cached
    days = drying.days_until(past, soil, line, temp_now)
    return None if days is None else _wait_for_window(cfg, days, datetime.now())


def _in_window(cfg, hour):
    """该整点是否在允许自动浇水的时间窗口内（支持跨天，如 22:00 ~ 06:00）。"""
    start, end = cfg.get("start_hour", 6), cfg.get("end_hour", 20)
    if start <= end:
        return start <= hour < end
    return hour >= start or hour < end


def _wait_for_window(cfg, days, now):
    """土壤变干的时刻若在窗口外，要等到下一次窗口开启才会真的浇。"""
    due = now + timedelta(days=days)
    if _in_window(cfg, due.hour):
        return days
    opens = due.replace(hour=cfg.get("start_hour", 6), minute=0, second=0, microsecond=0)
    if opens < due:
        opens += timedelta(days=1)
    return (opens - now) / timedelta(days=1)


def watering_forecasts():
    """各节点预计几天后浇水，供前端显示。单个节点失败不影响其它。"""
    result = {}
    for node_id in water_nodes():
        try:
            days = watering_forecast(node_id)
        except Exception as e:
            log_failure(logger, f"water:forecast:{node_id}",
                        "估算下次浇水失败 (Node: %s): %s", node_id, e)
            continue
        if days is not None:
            result[node_id] = round(days, 1)
    return result


def clear_forecast_cache():
    """配置、安全锁或浇水状态变化时清空下次浇水估算缓存。"""
    _forecast_cache.clear()


def clear_alerts_cache():
    """浇水、归档或配置变化时清空水泵空转告警缓存。"""
    _alerts_cache.clear()


def watering_safety_status(node_id):
    """返回归一化后的持久安全状态，供 API 与浇水入口共同使用。"""
    status = db.query_watering_safety(node_id)
    if not isinstance(status, dict):
        status = {}
    return {
        "manual_stop": bool(status.get("manual_stop", False)),
        "sensor_interlock": bool(status.get("sensor_interlock", False)),
        "interlock_reason": status.get("interlock_reason"),
        "interlock_since": status.get("interlock_since"),
        "recovery_count": int(status.get("recovery_count", 0) or 0),
        "updated_at": status.get("updated_at"),
    }


def watering_block_reason(node_id):
    """当前禁止驱动水泵的原因；None 表示安全状态允许。"""
    status = watering_safety_status(node_id)
    if status["manual_stop"]:
        return "manual_stop"
    if status["sensor_interlock"]:
        return "sensor_interlock"
    return None


def set_manual_emergency_stop(node_id, active):
    """设置持久人工急停；落闸时立即尝试把泵切到 OFF。

    状态先落库再下发 OFF：即使执行器通信失败，后续所有软件入口也已经被锁住。
    自动传感器恢复绝不会改 manual_stop。
    """
    with state.watering_lock:
        status = db.set_manual_watering_stop(node_id, active)
        pump_off_sent = None
        if active:
            pump_id = pump_actuator_id(node_id)
            pump_off_sent = state.hardware_manager.trigger_actuator(
                node_id, pump_id, state=False, **_pump_trigger_kwargs(node_id, pump_id))
            if not pump_off_sent:
                logger.critical("人工急停已落库，但水泵 OFF 命令下发失败 (Node: %s)", node_id)
        clear_forecast_cache()
        logger.warning("水泵人工急停 %s (Node: %s)", "已启用" if active else "已解除", node_id)
    return {**status, "pump_off_sent": pump_off_sent}


def _interlock_latched_soil(status):
    """从 interlock_reason (如 'soil_drop:90.0->10.0;...') 提取落闸时的低读数，防恢复死锁。"""
    reason = status.get("interlock_reason") or ""
    if "->" not in reason:
        return None
    try:
        after_arrow = reason.split("->", 1)[1].split(";", 1)[0].strip()
        val = float(after_arrow)
        return val if math.isfinite(val) else None
    except (ValueError, IndexError):
        return None


def evaluate_soil_sensor_safety(node_id, soil_pct, previous_soil=None):
    """推进“传感器疑似离土”安全联锁状态机。

    落闸需要两个条件同时成立：读数接近空气值，且相对上一条有效归档出现
    大幅骤降。这样不会把普通的干土误当成拔出了传感器。

    自动恢复更保守：先看到一次明显回升到恢复线之上，再要求连续若干轮
    仍在恢复线之上。这里只清 sensor_interlock，不碰人工急停。
    """
    cfg = water_config(node_id) or {}
    air_threshold = float(cfg.get("sensor_air_threshold", 15.0))
    drop_threshold = float(cfg.get("sensor_drop_threshold", 40.0))
    recovery_threshold = float(cfg.get("sensor_recovery_threshold", 30.0))
    recovery_rise = float(cfg.get("sensor_recovery_rise", 15.0))
    recovery_samples = max(1, int(cfg.get("sensor_recovery_samples", 3)))

    status = watering_safety_status(node_id)
    if previous_soil is None:
        previous_soil = db.query_latest_soil(node_id)

    if status["sensor_interlock"]:
        count = status["recovery_count"]
        if soil_pct is None or soil_pct < recovery_threshold:
            if count:
                status = db.set_soil_sensor_recovery(node_id, 0)
            return status

        # 第一个恢复样本必须相对低点有明显上升；优先与落闸低点取较小值，
        # 避免脉冲中途落闸（低点未归档）或离群清理把低点藏掉后永久死锁。
        latched_soil = _interlock_latched_soil(status)
        baseline = previous_soil
        if latched_soil is not None:
            baseline = latched_soil if baseline is None else min(baseline, latched_soil)
        if count == 0 and (baseline is None or soil_pct - baseline < recovery_rise):
            return status

        count += 1
        if count >= recovery_samples:
            status = db.clear_soil_sensor_interlock(node_id)
            clear_forecast_cache()
            logger.warning(
                "土壤传感器连续 %d 轮恢复（当前 %.1f%%），已解除自动联锁 (Node: %s)",
                recovery_samples, soil_pct, node_id)
            return status

        status = db.set_soil_sensor_recovery(node_id, count)
        logger.info("土壤传感器恢复确认 %d/%d (Node: %s, %.1f%%)",
                    count, recovery_samples, node_id, soil_pct)
        return status

    if (soil_pct is not None and previous_soil is not None
            and soil_pct <= air_threshold
            and previous_soil - soil_pct >= drop_threshold):
        reason = (f"soil_drop:{previous_soil:.1f}->{soil_pct:.1f};"
                  f"air_threshold={air_threshold:.1f}")
        status = db.latch_soil_sensor_interlock(node_id, reason)
        clear_forecast_cache()
        # 与人工急停相同，联锁先落库再尝试 OFF；失败也不能放行后续脉冲。
        pump_id = pump_actuator_id(node_id)
        with state.watering_lock:
            pump_off_sent = state.hardware_manager.trigger_actuator(
                node_id, pump_id, state=False, **_pump_trigger_kwargs(node_id, pump_id))
        if not pump_off_sent:
            logger.critical("传感器联锁已落库，但水泵 OFF 命令下发失败 (Node: %s)", node_id)
        logger.error(
            "检测到土壤湿度疑似离土骤降 %.1f%% → %.1f%%，水泵已自动联锁 (Node: %s)",
            previous_soil, soil_pct, node_id)
    return status


def clean_soil_anomalies(node_id):
    """浇水后土壤读数会短暂跳变，把这类突刺标记为离群值以免污染图表。"""
    rows = db.query_recent_soil(node_id, limit=5)

    if len(rows) < 3: return
    current_soil = rows[0][1]
    last_soil = rows[1][1]

    if current_soil is not None and last_soil is not None and current_soil - last_soil > 10:
        anomaly_ids = []
        if last_soil < 10 and len(rows) >= 3 and rows[2][1] is not None and (rows[2][1] - last_soil > 5): anomaly_ids = [rows[1][0]]
        elif last_soil < 10 and len(rows) >= 4 and rows[2][1] is not None and rows[2][1] < 10 and rows[3][1] is not None and (rows[3][1] - rows[2][1] > 5): anomaly_ids = [rows[1][0], rows[2][0]]
        elif last_soil < 10 and len(rows) >= 5 and rows[2][1] is not None and rows[2][1] < 10 and rows[3][1] is not None and rows[3][1] < 10 and rows[4][1] is not None and (rows[4][1] - rows[3][1] > 5): anomaly_ids = [rows[1][0], rows[2][0], rows[3][0]]

        db.mark_anomalies(anomaly_ids)


def can_water_now(node_id, min_interval_hours=12):
    """距上次浇水是否已超过最小间隔。读库失败时返回 False（宁可不浇）。"""
    try:
        last_ts = db.query_last_watering_time(node_id)
        if not last_ts:
            return True
        last_utc = datetime.strptime(last_ts, "%Y-%m-%d %H:%M:%S")
        now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
        diff_hours = (now_utc - last_utc).total_seconds() / 3600
        return diff_hours > min_interval_hours
    except Exception:
        logger.exception("浇水间隔判定失败，本次不浇水")
        return False


def trigger_watering(node_id, soil_before, duration=None,
                     pulse_count=1, soil_after=None):
    """驱动水泵并记录浇水日志。手动浇水与自动浇水共用此入口。

    pulse_count / soil_after 由脉冲浇水在结束后传入，
    手动浇水保持默认值（pulse_count=1, soil_after=None）。
    """
    if duration is None:
        duration = (water_config(node_id) or config.WATER_DEFAULTS)["duration"]

    pump_id = pump_actuator_id(node_id)
    with state.watering_lock:
        reason = watering_block_reason(node_id)
        if reason:
            logger.warning("水泵处于安全锁定状态（%s），拒绝浇水 (Node: %s)", reason, node_id)
            return False
        logger.info("💦 开启水泵 (Node: %s), 时长: %ss", node_id, duration)
        success = state.hardware_manager.trigger_actuator(
            node_id, pump_id, duration=duration, **_pump_trigger_kwargs(node_id, pump_id))

    if success:
        db.insert_watering(node_id, duration, soil_before,
                           pulse_count=pulse_count, soil_after=soil_after)
        clear_alerts_cache()
        clear_forecast_cache()
        return True
    else:
        logger.error("❌ 浇水失败：节点 %s 未配置 %s 继电器或硬件异常", node_id, pump_id)
        return False


def _read_soil_moisture(node_id):
    """实时读取土壤湿度。读取失败返回 None。"""
    try:
        data = state.hardware_manager.read_local_node(node_id)
        if data:
            # 同时更新 local_latest_data，使前端轮询也能看到最新值
            state.local_latest_data[node_id] = data
            return data.get("soil_moisture")
    except Exception:
        logger.exception("脉冲浇水期间读取土壤湿度失败 (Node: %s)", node_id)
    return None


def _response_model(node_id, cfg):
    """该节点当前的浇水响应模型；关闭学习、样本不足或查库失败时返回 None。"""
    if not cfg.get("overshoot_compensation", True):
        return None
    try:
        return watering_model.fit(
            db.query_watering_response_samples(node_id), cfg.get("duration", 1.0))
    except Exception:
        # 学不到就退回"读数到目标即停"，绝不因此阻断浇水
        logger.warning("查询历史浇水响应失败，本次按实时读数停泵 (Node: %s)", node_id, exc_info=True)
        return None


def _is_responsive(model):
    """探头是否能在几分钟内看到水。只有这样才能在会话中途判断空转。"""
    return (model is not None and model.mode == "ratio"
            and model.instant_rise >= SUPPLY_RESPONSIVE_RISE)


def watering_supply_status(node_id, model=None):
    """判断水泵是否疑似空转（水瓶没水、管路进气、水管脱落）。

    完全由浇水日志与湿度历史推出，不单独存状态：补水后无论是自动试探成功
    还是手动浇过水，只要湿度上去了告警就自动消失，没有需要人去点的"解除"。

    返回 {"suspected": bool, "since": 首次异常的 epoch 秒, "sessions": 连续次数}。
    """
    failed = []
    until = None
    with _db_scope():
        for session in db.query_recent_auto_waterings(node_id, limit=SUPPLY_LOOKBACK):
            peak = db.query_peak_soil(node_id, session["timestamp"], until)
            highest = session["after"] if peak is None else max(session["after"], peak)
            if highest - session["before"] >= SUPPLY_MIN_RISE:
                break
            failed.append(session)
            until = session["timestamp"]

        ok = {"suspected": False, "since": None, "sessions": 0}
        if not failed:
            return ok
        if len(failed) == 1 and failed[0]["age_hours"] < SUPPLY_SETTLE_HOURS:
            # 刚浇完就没动静：探头跟得上的节点可以直接下结论，滞后的还要再等等
            if model is None:
                model = _response_model(node_id, water_config(node_id) or {})
            if not _is_responsive(model):
                return ok
    return {"suspected": True, "since": failed[-1]["epoch"], "sessions": len(failed)}


def watering_alerts():
    """所有疑似空转的节点，供前端提醒。单个节点查询失败不影响其它。"""
    alerts = {}
    now = time.monotonic()
    db_sig = (getattr(state, "DB_FILE", None), id(db.query_recent_auto_waterings), id(db.query_peak_soil))
    for node_id in water_nodes():
        cache_key = (node_id, db_sig)
        cached = _alerts_cache.get(cache_key)
        if cached is not None and now < cached[0]:
            status = cached[1]
        else:
            try:
                status = watering_supply_status(node_id)
            except Exception as e:
                log_failure(logger, f"water:supply:{node_id}",
                            "水泵空转状态查询失败 (Node: %s): %s", node_id, e)
                continue
            _alerts_cache[cache_key] = (now + ALERTS_CACHE_SEC, status)
        if status["suspected"]:
            alerts[node_id] = {"since": status["since"], "sessions": status["sessions"]}
    return alerts


def pulse_watering(node_id, soil_before):
    """脉冲式闭环浇水。

    循环：启泵 → 等待渗透 → 读湿度 → 预测稳态 → 判断是否达标。
    预测达到目标、判定空转或用完最大脉冲数后停止，
    记录一条带脉冲数和浇后湿度的日志。

    为什么看预测值而不看读数：停泵瞬间的读数与 2–3 小时后的稳态可以差十几个点，
    方向与大小取决于探头和出水口的相对位置、土质与浇水量，见 watering_model。

    在 background_logger 的主循环里调用，会阻塞主循环（最多 max_pulses ×
    pulse_interval 秒）。考虑到浇水最多每天一次，且阻塞时间与正常采样间隔
    相当（~10 分钟），不拆成独立线程——水泵与传感器共用 I2C 总线锁，
    异步化的复杂度收益不对等。
    """
    cfg = water_config(node_id)
    duration = cfg["duration"]
    target = season_status(node_id)["target"]
    interval = cfg.get("pulse_interval", 60)
    max_pulses = cfg.get("max_pulses", 10)

    model = _response_model(node_id, cfg)
    responsive = _is_responsive(model)
    try:
        probing = watering_supply_status(node_id, model)["suspected"]
    except Exception:
        logger.warning("水泵空转状态查询失败，按正常浇水处理 (Node: %s)", node_id, exc_info=True)
        probing = False

    pump_id = pump_actuator_id(node_id)
    pulse_count = 0
    soil_current = soil_before
    predicted = soil_before

    logger.info("🌊 开始脉冲浇水 (Node: %s) 起始湿度: %.1f%%, 目标: %.1f%%, "
                "每脉冲 %.1fs, 间隔 %ds, 上限 %d 次, 停泵依据: %s%s",
                node_id, soil_before, target, duration, interval, max_pulses,
                f"稳态预测（{model.mode}, {model.samples} 次样本）" if model else "实时读数（样本不足）",
                "；上次疑似空转，本次仅试探" if probing else "")

    for i in range(max_pulses):
        # “复查安全状态 → 启泵”在同一把锁内完成；急停接口也持这把锁，
        # 所以急停落闸后不会再漏过一个新脉冲。
        with state.watering_lock:
            reason = watering_block_reason(node_id)
            if reason:
                logger.warning("脉冲浇水因安全锁定（%s）终止 (Node: %s)", reason, node_id)
                break
            logger.info("💦 脉冲 %d/%d (Node: %s), 时长: %.1fs",
                        i + 1, max_pulses, node_id, duration)
            success = state.hardware_manager.trigger_actuator(
                node_id, pump_id, duration=duration, **_pump_trigger_kwargs(node_id, pump_id))
        if not success:
            logger.error("❌ 脉冲 %d 泵启动失败，终止浇水", i + 1)
            break
        pulse_count += 1

        # 等待水分渗透和传感器响应
        time.sleep(interval)

        # 读取实时湿度
        previous_soil = soil_current
        soil_current = _read_soil_moisture(node_id)
        if soil_current is None:
            # 闭环反馈丢失时必须 fail closed；继续打满剩余脉冲会把传感器
            # 故障直接放大成溢水事故。
            logger.error("脉冲 %d 后读不到土壤湿度，立即终止浇水", i + 1)
            break

        status = evaluate_soil_sensor_safety(
            node_id, soil_current, previous_soil=previous_soil)
        if status["sensor_interlock"]:
            logger.warning("脉冲后触发传感器安全联锁，终止本次浇水 (Node: %s)", node_id)
            break

        # 空转判定：先于达标判定，否则滞后模式会按泵时长"预测"出一个根本不存在的湿度
        if soil_current - soil_before >= SUPPLY_MIN_RISE:
            probing = False     # 水来了，恢复正常浇水
        elif pulse_count >= SUPPLY_PROBE_PULSES and (probing or responsive):
            logger.error("🚱 连续 %d 个脉冲湿度没有上升（%.1f%% → %.1f%%），水泵疑似空转，"
                         "请检查水瓶与水管 (Node: %s)",
                         pulse_count, soil_before, soil_current, node_id)
            break

        previous_predicted = predicted
        if model:
            predicted = model.predict(soil_before, soil_current, pulse_count * duration)
            reached = watering_model.should_stop(predicted, previous_predicted, target)
        else:
            predicted = soil_current
            reached = soil_current >= target

        logger.info("📊 脉冲 %d 后湿度: %.1f%%, 预计稳定在 %.1f%% (目标: %.1f%%)",
                    i + 1, soil_current, predicted, target)

        if reached or soil_current >= max(target, SENSOR_CEILING):
            logger.info("✅ 停止浇水：预计稳定在 %.1f%%，目标 %.1f%%", predicted, target)
            break
    else:
        logger.warning("⚠️ 已达最大脉冲数 %d 次 (当前湿度: %s%%)",
                       max_pulses,
                       f"{soil_current:.1f}" if soil_current is not None else "N/A")

    # 记录整次浇水会话。duration 记总时长（脉冲数 × 单次时长）。
    total_duration = round(pulse_count * duration, 2)
    db.insert_watering(node_id, total_duration, soil_before,
                       pulse_count=pulse_count, soil_after=soil_current)
    clear_alerts_cache()
    clear_forecast_cache()

    logger.info("📝 浇水完成 (Node: %s): %d 脉冲, 总时长 %.1fs, "
                "湿度 %.1f%% → %s%%",
                node_id, pulse_count, total_duration, soil_before,
                f"{soil_current:.1f}" if soil_current is not None else "N/A")


def check_auto_watering(node_id, data, now):
    """每轮采样后判断该节点是否需要自动浇水。

    判断逻辑：
    1. 该节点配了水泵且自动浇水已启用、未处于省电模式
    2. 当前时刻在 start_hour 和 end_hour 组成的时间窗口内
    3. 距上次浇水已超过 min_interval_hours
    4. 当前土壤湿度 < 触发线（经季节调节，见 season_status）
    满足以上全部条件后执行脉冲浇水。
    """
    cfg = water_config(node_id)
    if cfg is None:
        return

    soil_pct = data.get("soil_moisture")
    safety = evaluate_soil_sensor_safety(node_id, soil_pct)
    if (state.power_save_mode or not cfg["enabled"]
            or safety["manual_stop"] or safety["sensor_interlock"]):
        return

    if not _in_window(cfg, now.hour):
        return

    min_interval = cfg.get("min_interval_hours", 12)
    if not can_water_now(node_id, min_interval):
        return

    if soil_pct is not None and soil_pct < season_status(node_id)["threshold"]:
        pulse_watering(node_id, soil_pct)
        clear_forecast_cache()
