import copy
import json
import logging
import os
import shutil
import tempfile
import threading

import core.state as state

logger = logging.getLogger(__name__)
_config_lock = threading.RLock()

DEFAULT_CONFIG = {
    # 自动浇水按节点分段：{node_id: {...WATER_DEFAULTS}}。每盆植物的触发线、
    # 目标线与泵速都不同。具体分段由 merge_defaults 按"哪些节点挂了水泵"补齐。
    "auto_water": {},
    # 补光灯按节点分段：{node_id: {...LIGHT_DEFAULTS}}。每株植物（每个鱼缸）
    # 的光照时段各不相同，一份全局时段管不了两盏灯。具体分段由 merge_defaults
    # 按"哪些节点挂了灯"补齐，这里只给空表。
    "auto_light": {},
    # 拍照的通用设置。补光放这里而不是 daily_photo 里：实时预览、高清抓拍、
    # 每日照片走的是同一个 capture_photo()，它对所有拍摄路径一起生效，
    # 挂在 daily_photo 下会让人以为只管定时那一张。
    "camera": {"fill_light": True},
    "daily_photo": {"enabled": True, "hour": 12, "disk_limit_free_gb": 20},
    # 土壤湿度 ABC（自动基准校准）的用户可调项，全局生效于所有可校准传感器
    # （见 core/logic/soil_abc.py）——没有多株植物需要各自不同窗口期的真实
    # 场景，一个全局开关比每传感器一份配置更简单。
    "soil_calibration": {
        "enabled": True, "window_days": 30, "max_drift_ratio": 0.15,
        # 仅当自动浇水启用且目标湿度不低于该值时，允许 ABC 向更干方向调整 100% 基准
        "drier_min_target": 85.0,
    },
    # 远程 ESP32 节点设置（按 node_id 分组，值由 settings_schema.default 补齐）
    "node_settings": {},
}
# 单个节点的自动浇水配置。actuator_id 是该节点上水泵的执行器 id。
WATER_DEFAULTS = {
    "enabled": True, "duration": 0.5, "threshold": 65.0,
    "target_moisture": 85.0, "pulse_interval": 60, "max_pulses": 10,
    "min_interval_hours": 12, "start_hour": 6, "end_hour": 20,
    "actuator_id": "pump",
    # 传感器疑似离土联锁：当前值接近空气读数，且相对上一条归档骤降，
    # 才会锁泵。恢复必须先出现明显回升，再连续多轮稳定高于恢复线。
    "sensor_air_threshold": 15.0,
    "sensor_drop_threshold": 40.0,
    "sensor_recovery_threshold": 30.0,
    "sensor_recovery_rise": 15.0,
    "sensor_recovery_samples": 3,
    # 由历史浇水自动学习"现在停泵，2–3 小时后会稳定在多少"，按预测值而不是
    # 瞬时读数判断是否达到 target_moisture（见 core/logic/watering_model.py）。
    "overshoot_compensation": True,
    # 季节调节（见 core/logic/season.py）。grow=不调节，auto=按 14 天均温，rest=强制休眠。
    # 休眠期用"比生长期低几个百分点"表示而不是绝对值：百分比读数随土质与探头位置
    # 而变，相对量才能在不同盆之间通用，用户挪动主滑块时休眠线也会跟着走。
    "season_mode": "grow",
    "season_grow_temp": 18.0,
    "season_rest_temp": 10.0,
    "season_threshold_drop": 10.0,
    "season_target_drop": 10.0,
}
# 单个节点的补光灯配置。actuator_id 是该节点上灯的执行器 id。
LIGHT_DEFAULTS = {
    "enabled": True, "mode": "fixed", "on_time": "07:30", "off_time": "21:30",
    "sun_on_offset": 0, "sun_off_offset": 0, "lat": "", "lng": "",
    "actuator_id": "light",
}


def _merge_water_defaults(cfg):
    """把 auto_water 整理成 {node_id: 完整配置}，规则与 _merge_light_defaults 一致。

    旧版本只支持一个节点，是扁平结构（{"enabled":…, "node_id": "main", …}），
    读到时原样挪进它的 node_id 名下，用户调好的阈值不丢。
    """
    waters = cfg.get("auto_water")
    if not isinstance(waters, dict):
        waters = {}
    # 只挪非 dict 的键：旧前端会把扁平字段铺在新的节点表上一起提交
    flat = {k: waters.pop(k) for k in list(waters) if not isinstance(waters[k], dict)}
    flat.pop("overshoot_max", None)     # 旧的固定回落补偿上限，已由响应模型取代
    if "hour" in flat:
        hour = flat.pop("hour")
        flat.setdefault("start_hour", hour)
    if flat:
        node_key = flat.pop("node_id", "main")
        if not isinstance(node_key, str) or not node_key.strip():
            node_key = "main"
        waters.setdefault(node_key, {}).update(flat)

    hm = getattr(state, "hardware_manager", None)
    actuators = getattr(hm, "actuators", None)
    if isinstance(actuators, dict):
        for node_id, acts in actuators.items():
            if WATER_DEFAULTS["actuator_id"] in acts:
                # 新接的水泵默认不自动浇：通用阈值不一定适合那株植物，
                # 必须由人在设置页确认过再打开。main 沿用一直以来的默认开启。
                waters.setdefault(node_id, {} if node_id == "main" else {"enabled": False})

    for node_cfg in waters.values():
        if isinstance(node_cfg, dict):
            for k, v in WATER_DEFAULTS.items():
                node_cfg.setdefault(k, v)
    cfg["auto_water"] = waters


def _merge_light_defaults(cfg):
    """把 auto_light 整理成 {node_id: 完整配置}。

    旧版本是单盏灯的扁平结构（{"enabled":…, "node_id": "main", …}），
    读到时原样挪进它的 node_id 名下，用户的时段设置不丢。
    挂了默认 id（"light"）执行器的节点自动获得一份默认配置；
    用别的 id 的节点需要在 config.json 里手写一段并填 actuator_id。
    """
    lights = cfg.get("auto_light")
    if not isinstance(lights, dict):
        lights = {}
    # 只挪非 dict 的键：新版 Pi 配旧版前端（Worker 晚一步部署、浏览器缓存）时，
    # 旧前端会把扁平字段铺在新的节点表上一起提交，整表当旧格式会把各节点
    # 的配置套进 main 名下。
    flat = {k: lights.pop(k) for k in list(lights) if not isinstance(lights[k], dict)}
    if flat:
        node_key = flat.pop("node_id", "main")
        if not isinstance(node_key, str) or not node_key.strip():
            node_key = "main"
        lights.setdefault(node_key, {}).update(flat)

    hm = getattr(state, "hardware_manager", None)
    actuators = getattr(hm, "actuators", None)
    if isinstance(actuators, dict):
        for node_id, acts in actuators.items():
            if LIGHT_DEFAULTS["actuator_id"] in acts:
                lights.setdefault(node_id, {})

    for node_cfg in lights.values():
        if isinstance(node_cfg, dict):
            for k, v in LIGHT_DEFAULTS.items():
                node_cfg.setdefault(k, v)
    cfg["auto_light"] = lights


# deepcopy 而非 copy：浅拷贝下 global_config 的各段就是 DEFAULT_CONFIG
# 里那个 dict，IP 定位回写 lat/lng 会连默认值一起改掉。
global_config = copy.deepcopy(DEFAULT_CONFIG)

def merge_defaults(cfg):
    """把 DEFAULT_CONFIG 里缺失或类型损坏的键补进 cfg（就地修改并返回）。

    读盘与写入都要走一遍：**前端只提交它自己渲染的那几段**，
    没有 UI 的段（以及新版本刚加的字段）不会出现在请求体里。
    不补的话一次保存就能让 global_config 少掉整个 daily_photo 段，
    后台循环下一轮直接 KeyError——而且要重启才能恢复。
    """
    if not isinstance(cfg, dict):
        cfg = copy.deepcopy(DEFAULT_CONFIG)

    for k, v in DEFAULT_CONFIG.items():
        if k not in cfg or (isinstance(v, dict) and not isinstance(cfg[k], dict)):
            cfg[k] = copy.deepcopy(v)
        elif isinstance(v, dict):
            for subk, subv in v.items():
                if subk not in cfg[k] or cfg[k][subk] is None:
                    cfg[k][subk] = copy.deepcopy(subv)

    _merge_water_defaults(cfg)
    _merge_light_defaults(cfg)

    # ---- 远程节点设置默认值填充 ----
    if hasattr(state, "hardware_manager") and getattr(state.hardware_manager, "mqtt_nodes", None):
        ns = cfg.get("node_settings")
        if not isinstance(ns, dict):
            ns = {}
            cfg["node_settings"] = ns
        for node_id, node_info in state.hardware_manager.mqtt_nodes.items():
            schema = node_info.get("settings_schema", {})
            if not isinstance(schema, dict) or not schema:
                continue
            node_cfg = ns.get(node_id)
            if not isinstance(node_cfg, dict):
                node_cfg = {}
                ns[node_id] = node_cfg
            # Existing nodes stay daily. Only a newly configured node receives its
            # schema's explicit policy; defaults must not silently change a deployment.
            if node_cfg and "feeding_mode" in schema and "feeding_mode" not in node_cfg:
                node_cfg["feeding_mode"] = "daily"
                if "low_alarm_enabled" in schema:
                    node_cfg.setdefault("low_alarm_enabled", True)
                if "feed_max_temp" in schema and "temp_alarm_high" in node_cfg:
                    node_cfg.setdefault("feed_max_temp", node_cfg["temp_alarm_high"])
            if "feed_reset_hour" in node_cfg and "feed_start_hour" not in node_cfg:
                node_cfg["feed_start_hour"] = node_cfg["feed_reset_hour"]
            for key, meta in schema.items():
                if key not in node_cfg and isinstance(meta, dict) and "default" in meta:
                    node_cfg[key] = meta["default"]

    return cfg


def _read_config_dict(path):
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"配置文件顶层必须是 JSON 对象，实际为 {type(data).__name__}")
    return data


def load_config():
    global global_config
    with _config_lock:
        cfg_file = state.CONFIG_FILE
        bak_file = cfg_file + ".bak"
        if os.path.exists(cfg_file):
            try:
                global_config = merge_defaults(_read_config_dict(cfg_file))
                return
            except (OSError, ValueError) as e:
                logger.error("配置文件 %s 读取失败: %s", cfg_file, e)
                if os.path.exists(bak_file):
                    try:
                        global_config = merge_defaults(_read_config_dict(bak_file))
                        logger.warning("已从备份配置 %s 恢复配置", bak_file)
                        return
                    except (OSError, ValueError) as be:
                        logger.error("备份配置 %s 同样无法读取: %s", bak_file, be)
                logger.error("沿用默认配置继续运行（请检查 %s）", cfg_file)
                global_config = merge_defaults(copy.deepcopy(DEFAULT_CONFIG))
        elif os.path.exists(bak_file):
            try:
                global_config = merge_defaults(_read_config_dict(bak_file))
                logger.warning("主配置文件缺失，已从备份 %s 恢复", bak_file)
                save_config(global_config)
                return
            except (OSError, ValueError) as be:
                logger.error("备份配置 %s 读取失败，改用默认配置: %s", bak_file, be)
                save_config(global_config)
        else:
            save_config(global_config)


def save_config(cfg):
    global global_config
    with _config_lock:
        merged = merge_defaults(cfg)
        global_config = merged
        cfg_file = state.CONFIG_FILE
        bak_file = cfg_file + ".bak"
        parent = os.path.dirname(cfg_file) or "."
        try:
            os.makedirs(parent, exist_ok=True)
            serialized = json.dumps(merged, indent=4, ensure_ascii=False)
            # 先验证旧主文件完好再备份，防止把已损坏的 config.json 覆盖进 .bak
            if os.path.exists(cfg_file) and os.path.getsize(cfg_file) > 0:
                try:
                    _read_config_dict(cfg_file)
                    shutil.copy2(cfg_file, bak_file)
                except (OSError, ValueError):
                    pass
            fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=".config-", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(serialized)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, cfg_file)
            except OSError:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise
        except (OSError, TypeError, ValueError) as e:
            # 落盘失败不影响本次运行（内存里已生效），但重启会丢，必须让用户看见
            logger.error("配置写入 %s 失败，重启后将丢失: %s", cfg_file, e)
