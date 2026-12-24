"""土壤 ABC（自动基准校准）编排：取历史数据 -> 统计估计 -> 门控 -> 推送给驱动。

每日调用一次，替代旧的"浇水触发实时校准"链路。统计算法与门控逻辑是纯函数
（``hardware/soil_calibration.py``），本模块只负责取数、按传感器编排、
读用户在设置页调整的全局开关（``core.config``）、隔离单个传感器的失败与
打日志——这几件事都要碰 core.config / core.database / core.state，
所以放在 core/logic 而不是 hardware 层（见 AGENTS.md 的分层约定）。
"""

import logging

import core.config as config
import core.database as db
import core.state as state
from core.logic.watering import lowest_recent_target
from hardware import soil_calibration

logger = logging.getLogger(__name__)

# 仅当自动浇水启用且目标湿度不低于该值时，才认为窗口期内尝试过浇透至田间持水量，
# 允许 ABC 将 100% 基准向更干（更大 ADC）方向调整。
DEFAULT_DRIER_MIN_TARGET = 85.0


def _allow_drier_update(node_id, calib_cfg):
    """判断本轮 ABC 是否允许向更干（candidate > old_val）方向更新基准。

    非对称逻辑：
      - 向更湿方向（candidate <= old_val）：不可能靠“少浇水”凭空造出更湿的稳定值，
        始终允许（仍受单步漂移率、出厂值夹紧与 VAL_AIR 安全余量约束）。
      - 向更干方向（candidate > old_val）：若该节点受自动浇水托管，且自动浇水已关
        或目标湿度低于 drier_min_target，窗口期最湿读数本来就是主动控水的结果，
        而非传感器老化漂移，此时禁止向干更新。

    返回 (allow: bool, skip_reason: str | None)。
    """
    aw = config.global_config.get("auto_water", {}).get(node_id)
    if not isinstance(aw, dict):
        return True, None
    if not aw.get("enabled", True):
        return False, "自动浇水已关闭，不假设窗口期内曾浇透"
    min_target = calib_cfg.get("drier_min_target")
    if min_target is None:
        min_target = DEFAULT_DRIER_MIN_TARGET
    if aw.get("target_moisture") is None:
        return True, None
    # 看整个统计窗口里最低的目标线，季节调节会在休眠期把它往下拉
    target = lowest_recent_target(node_id, int(calib_cfg.get("window_days") or
                                               soil_calibration.DEFAULT_WINDOW_DAYS))
    if target < float(min_target):
        return False, f"统计窗口内浇水目标最低 {target:.1f}% < {float(min_target):.1f}%（控水期）"
    return True, None


def _calibrate_sensor(node_id, sensor_id, sensor, cfg):
    """对单个传感器执行一轮 ABC 校准。

    cfg 是全局 soil_calibration 配置段（用户经设置页调整的 window_days /
    max_drift_ratio，见 core/config.py），对所有节点上的所有可校准传感器
    统一生效。
    """
    window_days = cfg.get("window_days") or soil_calibration.DEFAULT_WINDOW_DAYS
    max_drift_ratio = cfg.get("max_drift_ratio") or soil_calibration.DEFAULT_MAX_DRIFT_RATIO

    sensor_state = sensor.calibration_state()
    old_val = sensor_state["val_water"]
    factory_val = sensor_state.get("factory_val_water", old_val)
    val_air = sensor_state["val_air"]

    day_values = db.query_soil_adc_series(node_id, days=window_days)
    candidate, valid_days, total_samples = soil_calibration.field_capacity_estimate(day_values)

    if candidate is None:
        logger.info(
            "🌱 ABC 校准跳过 (节点 %s 传感器 %s)：数据不足（%d 天 / %d 条样本）",
            node_id, sensor_id, valid_days, total_samples,
        )
        return

    allow_drier, dry_skip_reason = _allow_drier_update(node_id, cfg)
    new_val, reason = soil_calibration.evaluate_update(
        old_val, factory_val, val_air, candidate,
        max_drift_ratio=max_drift_ratio,
        allow_drier_update=allow_drier,
    )

    if new_val is None:
        if not allow_drier and candidate > old_val:
            logger.info(
                "🌱 ABC 校准跳过向干更新 (节点 %s 传感器 %s): %s（候选=%.1f > 旧值=%.1f）",
                node_id, sensor_id, dry_skip_reason, candidate, old_val,
            )
        else:
            logger.warning(
                "⚠️ ABC 校准拒绝更新 (节点 %s 传感器 %s): %s", node_id, sensor_id, reason,
            )
        return

    if sensor.apply_calibration(new_val):
        logger.info(
            "✅ ABC 校准完成 (节点 %s 传感器 %s): VAL_WATER %.1f -> %.1f "
            "(候选=%.1f, %d 天 / %d 条样本)",
            node_id, sensor_id, old_val, new_val, candidate, valid_days, total_samples,
        )
    else:
        logger.error("ABC 校准更新被驱动拒绝 (节点 %s 传感器 %s)", node_id, sensor_id)


def run_abc_calibration():
    """遍历所有可校准传感器，逐个执行一轮 ABC 校准。单个传感器失败不影响其它。

    enabled 是设置页的全局开关（`data/config.json` 的 `soil_calibration.enabled`）——
    关掉时整轮直接跳过，不逐个查询数据库。
    """
    cfg = config.global_config.get("soil_calibration", {})
    if not cfg.get("enabled", True):
        logger.debug("ABC 校准已在设置页禁用，跳过本轮")
        return

    for node_id in state.hardware_manager.local_sensors:
        for sensor_id, sensor in state.hardware_manager.calibratable_sensors(node_id).items():
            try:
                _calibrate_sensor(node_id, sensor_id, sensor, cfg)
            except Exception:
                logger.exception("ABC 校准异常 (节点 %s 传感器 %s)", node_id, sensor_id)
