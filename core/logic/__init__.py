"""业务逻辑层。

按职责拆分为若干模块，此处汇总导出，
调用方仍可统一写 `from core.logic import xxx`：

    system.py       系统/网络状态查询
    capabilities.py 节点能力（界面该显示什么的唯一判据）
    power.py        UPS 监测与省电模式
    light.py        补光灯定时控制
    camera.py       拍照的唯一入口（独占相机、补光时序）
    watering.py     浇水与土壤离群值过滤
    watering_model.py 浇水响应模型（纯算法：预测稳态湿度）
    photo.py        每日照片与磁盘清理
    scheduler.py    后台主循环
"""

from core.logic.system import is_wifi_connected, get_system_stats, get_free_disk_gb, get_device_model
from core.logic.capabilities import node_capabilities
from core.logic.power import local_sensor_updater, is_local_node_stale
from core.logic.light import (
    compute_next_boundary,
    fetch_ip_location,
    get_effective_light_times,
    apply_light_schedule,
    set_light,
    set_manual_light,
    capture_light_node,
    light_config,
    light_nodes,
    light_state,
    light_health,
    light_uses_mqtt,
    fill_light_ready,
    query_light,
    mark_light_command_sent,
    record_light_feedback,
    record_light_status,
    publish_light_schedule,
)
from core.logic.camera import capture_photo
from core.logic.watering import (
    clean_soil_anomalies,
    can_water_now,
    trigger_watering,
    check_auto_watering,
    water_config,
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
from core.logic.photo import daily_photo_capture, cleanup_old_photos
from core.logic.node_config import push_node_settings
from core.logic.scheduler import background_logger, light_scheduler

__all__ = [
    "is_wifi_connected", "get_system_stats", "get_free_disk_gb", "get_device_model",
    "node_capabilities",
    "local_sensor_updater", "is_local_node_stale",
    "compute_next_boundary", "fetch_ip_location", "get_effective_light_times", "apply_light_schedule", "set_light", "set_manual_light",
    "capture_photo", "capture_light_node", "light_config", "light_nodes", "light_state",
    "light_health", "light_uses_mqtt", "fill_light_ready", "query_light", "mark_light_command_sent", "record_light_feedback",
    "record_light_status", "publish_light_schedule",
    "clean_soil_anomalies", "can_water_now", "trigger_watering", "check_auto_watering",
    "water_config", "water_nodes", "watering_alerts",
    "watering_forecasts", "season_status", "clear_forecast_cache", "clear_alerts_cache",
    "watering_safety_status", "watering_block_reason", "set_manual_emergency_stop",
    "daily_photo_capture", "cleanup_old_photos",
    "push_node_settings",
    "background_logger", "light_scheduler",
]
