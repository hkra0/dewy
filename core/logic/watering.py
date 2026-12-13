"""浇水控制：脉冲式闭环浇水与土壤读数的离群值过滤。

脉冲浇水流程：
  触发条件：soil_moisture < threshold（触发下限）且距上次浇水超过 min_interval_hours
  执行过程：循环（最多 max_pulses 次）→ 启泵 duration 秒 → 等待 pulse_interval 秒
            → 读取实时土壤湿度 → 达到 target_moisture（目标上限）即停止
  安全机制：最大脉冲数限制防止传感器故障导致无限泵水
"""

import logging
import time
from datetime import datetime

import core.state as state
import core.config as config
import core.database as db

logger = logging.getLogger(__name__)

DEFAULT_PUMP_ACTUATOR_ID = "pump"

# 离线浇水过冲补偿默认参数：统计近 30 天内最近 5 次有效自动浇水在 2–3 小时后的
# 稳态回落中位数（正值表示瞬时水峰偏高、负值表示慢渗透后继续爬升），做安全夹紧后
# 偏置停泵目标，避免“半截水”或系统性浇过头。
OVERSHOOT_WINDOW_DAYS = 30
OVERSHOOT_RECENT_SAMPLES = 5
OVERSHOOT_MIN_SAMPLES = 2
OVERSHOOT_DEFAULT_MAX_UP = 15.0
OVERSHOOT_MAX_UP_CAP = 25.0
OVERSHOOT_MAX_DOWN = 10.0
OVERSHOOT_TARGET_CEILING = 95.0
OVERSHOOT_THRESHOLD_MARGIN = 2.0


def _pump_actuator_id():
    """水泵执行器在 hardware_config 里的 id。

    别人的接线未必也叫 pump（多株植物常见 pump_a / pump_b），
    因此可在 data/config.json 的 auto_water.actuator_id 里改。
    """
    return config.global_config["auto_water"].get("actuator_id", DEFAULT_PUMP_ACTUATOR_ID)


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
            pump_off_sent = state.hardware_manager.trigger_actuator(
                node_id, _pump_actuator_id(), state=False)
            if not pump_off_sent:
                logger.critical("人工急停已落库，但水泵 OFF 命令下发失败 (Node: %s)", node_id)
        logger.warning("水泵人工急停 %s (Node: %s)", "已启用" if active else "已解除", node_id)
    return {**status, "pump_off_sent": pump_off_sent}


def evaluate_soil_sensor_safety(node_id, soil_pct, previous_soil=None):
    """推进“传感器疑似离土”安全联锁状态机。

    落闸需要两个条件同时成立：读数接近空气值，且相对上一条有效归档出现
    大幅骤降。这样不会把普通的干土误当成拔出了传感器。

    自动恢复更保守：先看到一次明显回升到恢复线之上，再要求连续若干轮
    仍在恢复线之上。这里只清 sensor_interlock，不碰人工急停。
    """
    cfg = config.global_config["auto_water"]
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

        # 第一个恢复样本必须相对上一轮有明显上升；后续样本只需稳定保持。
        if count == 0 and (previous_soil is None or soil_pct - previous_soil < recovery_rise):
            return status

        count += 1
        if count >= recovery_samples:
            status = db.clear_soil_sensor_interlock(node_id)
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
        # 与人工急停相同，联锁先落库再尝试 OFF；失败也不能放行后续脉冲。
        with state.watering_lock:
            pump_off_sent = state.hardware_manager.trigger_actuator(
                node_id, _pump_actuator_id(), state=False)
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
        if not last_ts: return True
        last_utc = datetime.strptime(last_ts, "%Y-%m-%d %H:%M:%S")
        diff_hours = (datetime.utcnow() - last_utc).total_seconds() / 3600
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
    if duration is None: duration = config.global_config["auto_water"]["duration"]

    pump_id = _pump_actuator_id()
    with state.watering_lock:
        reason = watering_block_reason(node_id)
        if reason:
            logger.warning("水泵处于安全锁定状态（%s），拒绝浇水 (Node: %s)", reason, node_id)
            return False
        logger.info("💦 开启水泵 (Node: %s), 时长: %ss", node_id, duration)
        success = state.hardware_manager.trigger_actuator(node_id, pump_id, duration=duration)

    if success:
        db.insert_watering(node_id, duration, soil_before,
                           pulse_count=pulse_count, soil_after=soil_after)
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


def estimate_watering_overshoot(
    samples,
    max_up=OVERSHOOT_DEFAULT_MAX_UP,
    max_down=OVERSHOOT_MAX_DOWN,
    min_samples=OVERSHOOT_MIN_SAMPLES,
):
    """由历史 (soil_after, settled_moisture) 样本估计稳态过冲补偿量（纯函数）。

    正值表示浇完瞬间读数高于 2–3 小时后的稳态（瞬时水峰回落），需要适当抬高停泵线；
    负值表示浇完后水分继续横向渗透爬升，可适度下调停泵线。
    使用中位数过滤单次异常，并按 [-max_down, +max_up] 严格夹紧。

    返回 (compensation, valid_sample_count)。样本不足时返回 (0.0, valid_sample_count)。
    """
    if not isinstance(samples, (list, tuple)):
        return 0.0, 0

    diffs = []
    for item in samples:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        after, settled = item
        if after is None or settled is None:
            continue
        diffs.append(float(after) - float(settled))

    n = len(diffs)
    if n < max(1, int(min_samples)):
        return 0.0, n

    diffs.sort()
    mid = n // 2
    median_diff = diffs[mid] if n % 2 == 1 else (diffs[mid - 1] + diffs[mid]) / 2.0

    up_bound = min(OVERSHOOT_MAX_UP_CAP, max(0.0, float(max_up)))
    down_bound = max(0.0, float(max_down))
    comp = max(-down_bound, min(up_bound, median_diff))
    return round(comp, 1), n


def compute_effective_target(node_id, target, threshold, cfg):
    """计算带离线过冲补偿的实际停泵湿度。

    任何查库异常都 fail-safe 退回未补偿的 target，绝不阻断浇水或放大风险。
    返回 (effective_target, applied_compensation, sample_count)。
    """
    target_f = float(target)
    threshold_f = float(threshold)
    if not cfg.get("overshoot_compensation", True):
        return target_f, 0.0, 0

    try:
        samples = db.query_watering_overshoot_samples(
            node_id,
            days=OVERSHOOT_WINDOW_DAYS,
            limit=OVERSHOOT_RECENT_SAMPLES,
        )
    except Exception:
        logger.warning("查询历史浇水过冲样本失败，退回原始目标湿度 %.1f%% (Node: %s)", target_f, node_id)
        return target_f, 0.0, 0

    max_up = cfg.get("overshoot_max")
    if max_up is None:
        max_up = OVERSHOOT_DEFAULT_MAX_UP
    comp, sample_count = estimate_watering_overshoot(samples, max_up=max_up)
    if comp == 0.0:
        return target_f, 0.0, sample_count

    # 绝对护栏：正补偿不推过 95%（防止传感器饱和区打满脉冲溢水）；
    # 负补偿不压到触发阈值 + 2% 以下（防止刚触发就提前停泵）。
    ceiling = max(target_f, OVERSHOOT_TARGET_CEILING)
    floor = min(target_f, threshold_f + OVERSHOOT_THRESHOLD_MARGIN)
    effective = round(max(floor, min(ceiling, target_f + comp)), 1)
    applied = round(effective - target_f, 1)
    return effective, applied, sample_count


def pulse_watering(node_id, soil_before):
    """脉冲式闭环浇水。

    循环：启泵 → 等待渗透 → 读湿度 → 判断是否达标。
    达到目标上限（含可选离线过冲补偿）或用完最大脉冲数后停止，
    记录一条带脉冲数和浇后湿度的日志。

    在 background_logger 的主循环里调用，会阻塞主循环（最多 max_pulses ×
    pulse_interval 秒）。考虑到浇水最多每天一次，且阻塞时间与正常采样间隔
    相当（~10 分钟），不拆成独立线程——水泵与传感器共用 I2C 总线锁，
    异步化的复杂度收益不对等。
    """
    cfg = config.global_config["auto_water"]
    duration = cfg["duration"]
    target = float(cfg.get("target_moisture", 85.0))
    threshold = float(cfg.get("threshold", 65.0))
    interval = cfg.get("pulse_interval", 60)
    max_pulses = cfg.get("max_pulses", 10)
    effective_target, overshoot_comp, overshoot_samples = compute_effective_target(
        node_id, target, threshold, cfg,
    )

    pump_id = _pump_actuator_id()
    pulse_count = 0
    soil_current = soil_before

    if overshoot_comp:
        logger.info("🌊 开始脉冲浇水 (Node: %s) 起始湿度: %.1f%%, 目标: %.1f%% "
                    "(过冲补偿 %+.1f%% → 停泵线 %.1f%%, 近 %d 次样本), "
                    "每脉冲 %.1fs, 间隔 %ds, 上限 %d 次",
                    node_id, soil_before, target, overshoot_comp, effective_target,
                    overshoot_samples, duration, interval, max_pulses)
    else:
        logger.info("🌊 开始脉冲浇水 (Node: %s) 起始湿度: %.1f%%, 目标: %.1f%%, "
                    "每脉冲 %.1fs, 间隔 %ds, 上限 %d 次",
                    node_id, soil_before, target, duration, interval, max_pulses)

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
                node_id, pump_id, duration=duration)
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

        logger.info("📊 脉冲 %d 后湿度: %.1f%% (停泵线: %.1f%%)",
                     i + 1, soil_current, effective_target)

        if soil_current >= effective_target:
            logger.info("✅ 达到停泵线 (%.1f%% >= %.1f%%)，停止浇水",
                        soil_current, effective_target)
            break
    else:
        logger.warning("⚠️ 已达最大脉冲数 %d 次 (当前湿度: %s%%)",
                       max_pulses,
                       f"{soil_current:.1f}" if soil_current is not None else "N/A")

    # 记录整次浇水会话。duration 记总时长（脉冲数 × 单次时长）。
    total_duration = round(pulse_count * duration, 2)
    db.insert_watering(node_id, total_duration, soil_before,
                       pulse_count=pulse_count, soil_after=soil_current)

    logger.info("📝 浇水完成 (Node: %s): %d 脉冲, 总时长 %.1fs, "
                "湿度 %.1f%% → %s%%",
                node_id, pulse_count, total_duration, soil_before,
                f"{soil_current:.1f}" if soil_current is not None else "N/A")


def check_auto_watering(node_id, data, now):
    """每轮采样后判断该节点是否需要自动浇水。

    判断逻辑：
    1. 未处于省电模式、自动浇水已启用、是配置指定的节点
    2. 当前时刻在 start_hour 和 end_hour 组成的时间窗口内
    3. 距上次浇水已超过 min_interval_hours
    4. 当前土壤湿度 < threshold（触发下限）
    满足以上全部条件后执行脉冲浇水。
    """
    cfg = config.global_config["auto_water"]
    if cfg["node_id"] != node_id:
        return

    soil_pct = data.get("soil_moisture")
    safety = evaluate_soil_sensor_safety(node_id, soil_pct)
    if (state.power_save_mode or not cfg["enabled"]
            or safety["manual_stop"] or safety["sensor_interlock"]):
        return

    # 2. 当前时刻在允许浇水的时间窗口内（支持跨天）
    start = cfg.get("start_hour", 6)
    end = cfg.get("end_hour", 20)
    
    if start <= end:
        in_window = start <= now.hour < end
    else:
        # 跨天区间，如 22:00 ~ 06:00
        in_window = now.hour >= start or now.hour < end
        
    if not in_window:
        return

    min_interval = cfg.get("min_interval_hours", 12)
    if not can_water_now(node_id, min_interval):
        return

    if soil_pct is not None and soil_pct < cfg["threshold"]:
        pulse_watering(node_id, soil_pct)
