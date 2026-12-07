// 中英文案与 t()。
const translations = {
    en: {
        maint_verifying: "New firmware is in its boot trial; waiting for a stable main loop and signed confirmation",
        maint_error_rolled_back: "Startup failed. The device restored its previous firmware. Check the failure reason before retrying.",
        maint_error_outcome_unknown: "No final boot/rollback confirmation was received. Check connectivity and the currently running build; do not assume the update succeeded or rolled back.",
        maint_error_transfer_failed: "Firmware transfer failed. The update was not confirmed. Check device logs and connection before retrying.",
        maint_error_device_rejected: "The device rejected the candidate firmware. Check image integrity, partition capacity and device logs.",
        maint_upload_failed: "Upload was not accepted. Correct the following error before retrying:",
        maint_reason_boot_failed_or_interrupted: "The candidate crashed, reset before validation, or its commit was interrupted. The previous slot is running.",
        maint_reason_setup_incomplete: "Application setup did not complete within the boot trial.",
        maint_reason_main_loop_stalled: "The application main loop stopped responding during the boot trial.",
        maint_reason_confirmation_timeout: "The new firmware did not receive signed Pi confirmation within 120 seconds (network, key or service unavailable).",
        maint_reason_image_commit_failed: "Image validation or boot-slot commit failed.",

        maint_title: "Remote maintenance",
        maint_desc: "Select application firmware.bin built for this node. First install requires USB. Logs show application output; ROM/crash output requires a physical serial connection.",
        maint_file: "Firmware (.bin)",
        maint_upload: "Update firmware",
        maint_progress: "Firmware transfer progress",
        maint_logs: "Serial output (recent 300 lines)",
        maint_connecting: "Connecting…",
        maint_online: "Node online",
        maint_offline: "Node offline / maintenance firmware unavailable",
        maint_select: "Select an application .bin file (256 bytes–4 MiB).",
        maint_confirm: "Update {node} with {file}? The node will reboot after verification.",
        maint_sending: "Transferring firmware",
        maint_rebooting: "Waiting for new firmware boot confirmation",
        maint_succeeded: "New firmware boot confirmed",
        maint_failed: "Update failed",

        feeding_waiting: "Not yet",
        feeding_due: "Feed now",
        feeding_fed: "Fed",
        feeding_skipped: "Skipped",
        feeding_cold_pause: "Paused · cold",
        feeding_hot_pause: "Paused · hot",
        feeding_probe_fault: "Probe unavailable",
        feeding_time_pending: "Waiting for clock sync",
        feeding_stale: "Offline",
        feeding_progress: "Progress {pct}%",
        feeding_meal_due: "Meal {n}/{total}",
        feeding_meal_progress: "{fed}/{total} fed",
        feeding_next_meal: "Next {time}",
        feeding_tap_record: "Tap to record",
        feeding_tap_or_skip: "Tap to feed · Hold / right-click to skip",
        feeding_tap_undo: "Tap to undo",
        feeding_recorded: "Feeding recorded",
        feeding_skipped_ok: "Skipped for today",
        feeding_undone: "Feeding record undone",
        feeding_skip_undone: "Skip record undone",
        feeding_sent: "Command sent · waiting for device",
        feeding_fail: "Feeding action failed",
        feeding_offline: "Node is offline",
        last_fed: "Last fed {when}",
        fed_when_today: "today {time}",
        fed_when_yesterday: "yesterday {time}",
        fed_when_days: "{days} days ago",
        sample_age: "Sample age: {seconds}s",
        alarm_probe: "Probe fault alarm",
        alarm_high: "High temperature alarm",
        alarm_low: "Low temperature alarm",
        alarm_change: "Temperature change alarm",
        alarm_ack: "Acknowledged",
        alarm_silent: "Temporarily silent",
        temp_rising: "Rising",
        temp_falling: "Falling",
        node_config_pending: "Saved · waiting for device report",
        node_config_applied: "Device configuration applied",
        node_config_rejected: "Device rejected configuration",
        option_daily: "Fixed interval",
        option_temperature_accumulation: "Temperature-based",
        option_desc_daily: "Remind on a fixed day interval within the reminder hours; when set to every 1 day, you can split into multiple meals per day.",
        option_desc_temperature_accumulation: "Fish eat more in warm water and digest slowly in cold water. Progress builds up every hour at a rate set by the water temperature, and you are reminded when it reaches the threshold. Pick a preset below to start quickly.",
        preset_label: "Preset",
        preset_custom: "Custom",
        preset_desc_custom: "Your own values. Pick a preset to start over from a recommended setting; nothing changes until you save.",
        preset_goldfish_koi: "Home cold-water fish (balanced)",
        preset_desc_goldfish_koi: "Balanced indoor cold-water guidance: daily above 20℃, every 2 days at 15–20℃, every 3 days at 12.5–15℃, every 5 days below 12.5℃, and no feeding below 10℃.",
        preset_goldfish_diet: "Cold-water lean feeding",
        preset_desc_goldfish_diet: "Conservative pace for adult goldfish or light filtration: every 2 days above 20℃, every 3 days at 15–20℃, every 4–5 days at 12.5–15℃, every 6–7 days below 12.5℃.",
        preset_small_temperate: "Medaka / minnows (small active fish)",
        preset_desc_small_temperate: "Small, active temperate fish: daily above 15℃, every 2 days at 12.5–15℃, every 4 days below 12.5℃, none below 10℃.",
        period_hours: "≈ every {n} h",
        period_days: "≈ every {n} days",
        period_never: "never",
        period_summary: "Reminder interval",
        preset_applied: "Preset filled in — save to apply",
        cfg_feed_rate_1_short: "Below 12.5℃",
        cfg_feed_rate_2_short: "12.5–15℃",
        cfg_feed_rate_3_short: "15–20℃",
        cfg_feed_rate_4_short: "Above 20℃",
        cfg_group_alarm: "Water temperature alarm",
        cfg_group_feeding: "Feeding reminder",
        cfg_row_alarm_range: "Alarm range",
        cfg_row_temp_change: "Sudden change",
        cfg_row_temp_change_hint: "Alarm when the temperature changes by more than the threshold within the window.",
        cfg_row_feed_hours: "Reminder hours",
        cfg_row_feed_hours_hint: "Not fed by the end hour counts as skipped for the day.",
        cfg_row_feed_temp: "Suitable water temp",
        cfg_row_feed_temp_hint: "Reminders pause outside this range.",
        settings_advanced: "Advanced",
        cfg_low_alarm_enabled: "Enable low temperature alarm",
        cfg_feeding_mode: "Reminder mode",
        cfg_feed_interval_days: "Interval",
        cfg_feed_interval_days_hint: "1 = daily, 2 = every other day, up to 14 days.",
        cfg_feed_meals_per_day: "Meals per day",
        cfg_feed_meals_per_day_hint: "Evenly spaced within the reminder hours (for fry or active fish).",
        cfg_feed_start_hour: "Reminder start hour",
        cfg_feed_end_hour: "Reminder end hour / auto skip",
        cfg_feed_min_temp: "Minimum reminder temperature",
        cfg_feed_max_temp: "Pause reminder at temperature",
        cfg_feed_rate_1: "Below 12.5℃, per hour",
        cfg_feed_rate_2: "12.5–15℃, per hour",
        cfg_feed_rate_3: "15–20℃, per hour",
        cfg_feed_rate_4: "Above 20℃, per hour",
        cfg_feed_rate_1_hint: "Progress added per hour at this temperature. The value on the right is the resulting reminder interval.",
        cfg_feed_threshold: "Reminder threshold",
        cfg_feed_threshold_hint: "Remind when progress reaches this; feeding resets it to zero. Keep 100 and progress reads as a percentage.",
        cfg_feed_score_cap: "Progress cap",
        cfg_feed_score_cap_hint: "Upper bound so progress cannot pile up indefinitely while you are away. Rarely needs changing.",
        cfg_skip_cycle: "Reset progress when skipped",
        cfg_skip_cycle_hint: "Off: a skip just postpones the reminder to tomorrow. On: a skip throws away this round and progress starts over.",
        cfg_temp_change_threshold: "Temperature change threshold",
        cfg_temp_change_minutes: "Temperature change window",
        // 主导航与通用
        env: "environment", sys: "system", hist: "history", settings: "settings",
        views: "views", device: "device", loading: "loading...", booting: "loading...",
        boot_retry: "retry", boot_enter_anyway: "continue anyway",
        boot_err_network: "cannot reach server, check connection and retry",
        boot_err_pi: "cannot connect to Pi: device offline or tunnel down",
        boot_err_key: "access key invalid or expired, please reopen with latest link",
        boot_err_http: "failed to load node list (HTTP {status})",
        refresh: "refresh", not_synced: "not synced",
        last_synced: "last synced at {time}", conn_lost: "connection lost, showing last known data",

        // 环境视图与卡片
        no_data_node: "no data for this node", temp: "temperature", humidity: "humidity",
        soil_moisture: "soil moisture", soil_adc_raw: "soil ADC", pressure: "pressure",
        other_metrics: "other metrics",
        camera: "camera", cam_alt: "live preview, click to capture high-res image",
        capturing_hd: "capturing hd image...", hd_capture_est: "capturing hd image... (est. 10s+)",
        cam_capturing: "camera is capturing, please wait", cam_offline: "camera hardware offline or error",
        net_disconnect: "network disconnected", fail_hd: "failed to capture hd image",
        photo_viewer: "photo viewer", hd_view: "high-res view", close: "close",
        light_title: "grow light", light_on: "grow light turned on", light_off: "grow light turned off",
        light_fail: "failed to toggle light", state_on: "ON", state_off: "OFF",
        light_offline: "offline", light_last_seen: "last seen {time}", light_no_reply: "plug not responding",
        manual_water: "manual watering", duration_s: "Duration (s):", water_btn: "Water",
        watering_cmd: "watering command sent", watering_ing: "watering...", water_fail: "failed to water",
        water_clamped: "Duration must be {min}–{max}s, adjusted",

        // 系统视图
        power_status: "power status", cpu_temp: "cpu temp", ram_used: "ram used", disk_used: "disk storage used",

        // 历史视图
        env_trends: "environmental trends", past_24h: "24h", past_7d: "7d", daily_avg: "day", watering_log: "water",
        photo_log: "photo", chart_loading: "loading...", no_data: "no data available",
        no_water_records: "no watering records found", load_failed: "failed to load, check connection",
        chart_lib_missing: "chart library unavailable",
        chart_temp: "Temp (℃)", temp_core: "Core (50%)", temp_range: "Range",
        chart_hum: "Humidity (%)", chart_soil: "Soil (%)",
        chart_pres: "Pressure (hPa)", chart_water: "Water (s)", chart_fed: "Feeding",
        table_duration: "Duration (s)", table_soil: "Soil Moisture (%)", table_pulses: "Pulses",
        table_soil_after: "Soil After (%)", table_time: "Time", syncing: "syncing...",

        // 照片时间轴与延时导出
        no_photos: "no photos yet", prev_photo: "Previous", play_timelapse: "Play Timelapse",
        next_photo: "Next", playback_speed: "Playback Speed",
        export_timelapse: "Export Timelapse", export_title: "Export Timelapse",
        export_format_label: "Export Format", format_mp4_title: "MP4 Video",
        format_mp4_desc: "High definition, smooth playback, tiny file size",
        format_gif_title: "GIF Animation", format_gif_desc: "Animated image, best for social sharing",
        recommended: "Recommended", export_quality_label: "Quality",
        quality_hd_title: "HD Original (1080p)", quality_hd_desc: "Rendered on Pi from original photos",
        quality_sd_title: "Standard / Fast (480p)", quality_sd_desc: "Rendered from thumbnails, smaller file and faster",
        export_speed_label: "Playback Speed",
        speed_1fps: "1 FPS (1.0s / day)", speed_2fps: "2 FPS (0.5s / day)",
        speed_4fps: "4 FPS (0.25s / day)", speed_8fps: "8 FPS (0.125s / day)",
        export_watermark_label: "Include date watermark",
        export_generating: "Rendering timelapse...", export_generating_hint: "Rendering on Pi server...",
        export_run_in_bg: "Run in Background", export_completed: "Export Completed",
        export_completed_toast: "Timelapse export completed! Click to download.",
        export_notif_title: "Plant Timelapse Ready",
        export_notif_body: "Your plant timelapse is ready. Click to download!",
        export_re_export: "New Export", export_download: "Download Export",
        export_download_ready: "Export Ready ({size})", export_file_size: "File Size: {size}",
        cancel: "Cancel", start_export: "Start Export",
        export_success: "Export completed and downloaded successfully", export_fail: "Export failed: {msg}",
        export_started_toast: "Export started in background. You'll be notified when ready.",
        export_in_progress: "Rendering timelapse ({percent}%)...",
        export_frames_progress: "{current} / {total} frames ({percent}%)",
        export_busy: "An export task is already in progress, please wait",
        export_gif: "GIF", exporting: "creating...", gif_start: "Synthesizing GIF timeline, please wait...",
        gif_success: "GIF downloaded successfully", gif_error: "Failed to generate GIF",
        gif_lib_missing: "GIF library loading, please try again in a moment",
        gif_sampled: "Photos sampled to {n} frames from {total} to prevent memory overflow",

        // 设置页
        auto_water: "Automatic Watering",
        threshold: "Trigger Threshold (%)", water_target: "Target Moisture (%)",
        duration: "Pulse Duration (s)", water_pulse_interval: "Pulse Interval (s)",
        water_max_pulses: "Max Pulses", water_min_interval: "Min Interval (hours)",
        water_thresholds: "Moisture Thresholds",
        water_threshold_hint: "Due to pulse settings and soil characteristics, actual moisture will generally settle higher than the target threshold.",
        water_pulse_config: "Pulse Config",
        sentence_pump: "Pump", sentence_sec_wait: "s, wait", sentence_sec: "s",
        water_limits: "Limits", sentence_max: "Max", sentence_pulses_wait: "pulses. Min wait",
        sentence_hours: "h", water_time_window: "Operating Window",
        pump_safety: "Pump Safety", pump_safety_loading: "Checking safety state...",
        pump_ready: "Watering safety is normal. Manual and automatic watering are allowed.",
        pump_manual_stopped: "Manual emergency stop active. All pump actions are paused.",
        pump_sensor_locked: "Soil reading dropped suddenly. Interlock active, waiting for stable readings ({count}/{needed}).",
        pump_both_locked: "Both manual emergency stop and sensor safety interlock are active.",
        pump_emergency_stop: "Emergency stop pump", pump_emergency_release: "Release",
        pump_stop_set: "Pump emergency stop engaged", pump_stop_released: "Manual stop released",
        pump_stop_fail: "Failed to update pump safety state",
        pump_off_fail: "Safety lock engaged, but the hardware OFF command failed",
        start_hour: "Start Hour", end_hour: "End Hour",
        soil_calibration: "Soil Auto Calibration",
        soil_calibration_desc: "Runs daily in early morning, scanning recent soil ADC history to re-estimate 100% moisture baseline.",
        calib_window_days: "Statistics Window (days)", calib_max_drift: "Max Drift per Update (%)",
        fill_light: "Fill Light", mode: "Mode", fixed_time: "Fixed Time",
        sunrise_sunset: "Sunrise & Sunset", turn_on: "Turn On", turn_off: "Turn Off",
        lat: "Latitude", lng: "Longitude", auto: "auto",
        on_offset: "On Offset (min)", off_offset: "Off Offset (min)",
        currently_scheduled: "Currently scheduled: {on} to {off}",
        photo_capture: "Photo Capture", photo_fill_light: "Fill Light While Capturing",
        daily_photo: "Daily Photo", photo_hour: "Capture Hour (0-23)",
        retake_photo: "Retake Today's Photo", retake_confirm_btn: "Click again to overwrite",
        retake_confirm: "Photo already exists for today. Click again within 3s to overwrite.",
        retaking_btn: "Capturing...", retake_success: "Photo retaken successfully",
        retake_fail: "Retake failed",
        save_cfg: "Save Configuration", saving: "saving...",
        cfg_saved: "Configuration Saved", fail_save: "Failed to save configuration",
        fail_load_cfg: "Failed to load configuration",

        // 节点设置
        node_settings_title: "Node Settings",
        node_settings_desc: "Remote parameters synced to ESP32 node via MQTT",
        cfg_temp_alarm_high: "High Temp Alarm",
        cfg_temp_alarm_low: "Low Temp Alarm",
        cfg_feed_reset_hour: "Daily Feeding Reset Hour",
        fed_yes: "Fed",
        fed_no: "Not Fed",
        fed_skipped: "Skipped",

        // 传感器额外指标
        metric_illuminance: "Illuminance", metric_lux: "Illuminance", metric_co2: "CO₂",
        metric_tvoc: "TVOC", metric_ec: "EC", metric_ph: "pH",
        metric_altitude: "Altitude", metric_gas_resistance: "Gas Resistance",
        metric_battery: "Battery", metric_battery_percent: "Battery", metric_uv_index: "UV Index",
        metric_power: "Power", metric_energy: "Energy",
        metric_pm25: "PM2.5", metric_pm10: "PM10", metric_rssi: "Signal",
        metric_wind_speed: "Wind Speed", metric_rainfall: "Rainfall", metric_noise: "Noise",
        metric_water_temp: "Water Temp", metric_fed: "Feeding Status",
    },
    zh: {
        maint_verifying: "新固件试运行中：等待主循环稳定及双向签名确认",
        maint_error_rolled_back: "新固件启动验证失败，设备已恢复旧固件。请检查下方原因后再尝试更新。",
        maint_error_outcome_unknown: "未收到最终启动或回滚确认。请检查连接和当前运行的 build，不能据此认定更新成功或已回滚。",
        maint_error_transfer_failed: "固件传输失败，更新未获确认。请检查设备日志与连接后重试。",
        maint_error_device_rejected: "设备拒绝候选固件，请检查镜像完整性、分区容量及设备日志。",
        maint_upload_failed: "上传未被接受，请修正下列问题后重试：",
        maint_reason_boot_failed_or_interrupted: "候选固件崩溃、确认前重启或提交被中断；当前正在运行旧分区。",
        maint_reason_setup_incomplete: "应用初始化未在启动验证期限内完成。",
        maint_reason_main_loop_stalled: "应用主循环在启动验证期间停止响应。",
        maint_reason_confirmation_timeout: "新固件在 120 秒内未获得树莓派签名确认（网络、密钥或服务不可用）。",
        maint_reason_image_commit_failed: "镜像校验或启动分区提交失败。",

        maint_title: "远程维护",
        maint_desc: "选择为当前节点编译的应用 firmware.bin。首次安装需 USB。此处显示应用串口输出；ROM 启动/崩溃输出仍需实体串口。",
        maint_file: "固件（.bin）",
        maint_upload: "更新固件",
        maint_progress: "固件传输进度",
        maint_logs: "串口输出（最近 300 行）",
        maint_connecting: "正在连接…",
        maint_online: "节点在线",
        maint_offline: "节点离线 / 尚未安装维护固件",
        maint_select: "请选择应用 .bin 文件（256 字节–4 MiB）。",
        maint_confirm: "将 {file} 刷入 {node}？校验完成后节点会重启。",
        maint_sending: "正在传输固件",
        maint_rebooting: "等待新固件启动确认",
        maint_succeeded: "新固件已启动确认",
        maint_failed: "更新失败",

        feeding_waiting: "暂不用喂",
        feeding_due: "该喂食了",
        feeding_fed: "已喂食",
        feeding_skipped: "已跳过",
        feeding_cold_pause: "低温暂停",
        feeding_hot_pause: "高温暂停",
        feeding_probe_fault: "探头异常",
        feeding_time_pending: "时间待同步",
        feeding_stale: "节点离线",
        feeding_progress: "进度 {pct}%",
        feeding_meal_due: "第 {n}/{total} 顿",
        feeding_meal_progress: "已喂 {fed}/{total} 顿",
        feeding_next_meal: "下顿 {time}",
        feeding_tap_record: "点击记录喂食",
        feeding_tap_or_skip: "点击记录 · 长按/右键跳过",
        feeding_tap_undo: "点击撤销",
        feeding_recorded: "已记录喂食",
        feeding_skipped_ok: "已跳过今日喂食",
        feeding_undone: "已撤销喂食记录",
        feeding_skip_undone: "已撤销跳过记录",
        feeding_sent: "指令已发送 · 等待设备回报",
        feeding_fail: "喂食操作失败",
        feeding_offline: "节点已离线",
        last_fed: "上次 {when}",
        fed_when_today: "今天 {time}",
        fed_when_yesterday: "昨天 {time}",
        fed_when_days: "{days} 天前",
        sample_age: "样本年龄：{seconds} 秒",
        alarm_probe: "探头故障报警",
        alarm_high: "高温报警",
        alarm_low: "低温报警",
        alarm_change: "温差报警",
        alarm_ack: "已确认",
        alarm_silent: "暂时静默",
        temp_rising: "升温",
        temp_falling: "降温",
        node_config_pending: "已保存 · 等待设备回报",
        node_config_applied: "设备配置已生效",
        node_config_rejected: "设备拒绝了配置",
        option_daily: "固定间隔",
        option_temperature_accumulation: "随温度调整",
        option_desc_daily: "按固定天数在提醒时段内提醒；设为每 1 天时可拆成一天多顿（适合幼鱼）。",
        option_desc_temperature_accumulation: "水温高时鱼消化快、水温低时消化慢。此模式每小时按水温累积进度，攒满阈值才提醒——水温高时更频繁、低温时隔几天提醒一次。可直接选下方预设。",
        preset_label: "预设",
        preset_custom: "自定义",
        preset_desc_custom: "当前是手动调整过的数值。选择一个预设可以回到推荐设置，保存前不会生效。",
        preset_goldfish_koi: "家用冷水鱼（均衡推荐）",
        preset_desc_goldfish_koi: "室内金鱼 / 草金 / 锦鲤等：20℃ 以上每天一次，15–20℃ 隔天一次，12.5–15℃ 约 3 天一次，12.5℃ 以下约 5 天一次，10℃ 以下停喂。",
        preset_goldfish_diet: "冷水鱼控食 / 低维护",
        preset_desc_goldfish_diet: "适合易胀气成年金鱼或轻过滤缸：20℃ 以上隔天一次，15–20℃ 约 3 天一次，12.5–15℃ 约 4–5 天一次，12.5℃ 以下约 6–7 天一次。",
        preset_small_temperate: "小型活跃温带鱼",
        preset_desc_small_temperate: "青鳉 / 白云山 / 鳑鲏等代谢较快的小鱼：15℃ 以上每天一次，12.5–15℃ 隔天一次，12.5℃ 以下约 4 天一次，10℃ 以下停喂。",
        period_hours: "≈ 每 {n} 小时",
        period_days: "≈ 每 {n} 天",
        period_never: "不提醒",
        period_summary: "提醒间隔",
        preset_applied: "已填入预设，点击保存配置后生效",
        cfg_feed_rate_1_short: "低于 12.5℃",
        cfg_feed_rate_2_short: "12.5–15℃",
        cfg_feed_rate_3_short: "15–20℃",
        cfg_feed_rate_4_short: "高于 20℃",
        cfg_group_alarm: "水温报警",
        cfg_group_feeding: "喂食提醒",
        cfg_row_alarm_range: "报警范围",
        cfg_row_temp_change: "骤变报警",
        cfg_row_temp_change_hint: "在设定的分钟数内，水温变化超过阈值即报警。",
        cfg_row_feed_hours: "提醒时段",
        cfg_row_feed_hours_hint: "到结束时刻还没喂，当天记为跳过。",
        cfg_row_feed_temp: "适宜水温",
        cfg_row_feed_temp_hint: "超出这个范围时暂停提醒。",
        settings_advanced: "高级",
        cfg_low_alarm_enabled: "启用低温报警",
        cfg_feeding_mode: "提醒模式",
        cfg_feed_interval_days: "间隔天数",
        cfg_feed_interval_days_hint: "1 = 每天，2 = 隔天一次，最多 14 天。",
        cfg_feed_meals_per_day: "每日次数",
        cfg_feed_meals_per_day_hint: "在提醒时段内自动均分餐次（适合幼鱼一天多顿）。",
        cfg_feed_start_hour: "提醒开始小时",
        cfg_feed_end_hour: "提醒结束小时／自动跳过",
        cfg_feed_min_temp: "允许提醒最低水温",
        cfg_feed_max_temp: "暂停提醒水温上界",
        cfg_feed_rate_1: "低于 12.5℃ 每小时加分",
        cfg_feed_rate_2: "12.5–15℃ 每小时加分",
        cfg_feed_rate_3: "15–20℃ 每小时加分",
        cfg_feed_rate_4: "高于 20℃ 每小时加分",
        cfg_feed_rate_1_hint: "在该水温下每小时给进度加多少分，右侧是折算出的提醒间隔。",
        cfg_feed_threshold: "提醒阈值",
        cfg_feed_threshold_hint: "进度攒到这个数就提醒，喂食后清零。保持 100 时进度就是百分比。",
        cfg_feed_score_cap: "进度上限",
        cfg_feed_score_cap_hint: "防止长时间没喂时进度无限累积，一般不用改。",
        cfg_skip_cycle: "跳过时清零进度",
        cfg_skip_cycle_hint: "关闭：跳过只是推迟到明天再提醒。开启：跳过等于这一轮作废，进度从零重新攒。",
        cfg_temp_change_threshold: "温差报警阈值",
        cfg_temp_change_minutes: "温差检测窗口",
        // 主导航与通用
        env: "环境", sys: "系统", hist: "历史", settings: "设置",
        views: "视图", device: "设备", loading: "加载中...", booting: "加载中...",
        boot_retry: "重试", boot_enter_anyway: "仍然进入",
        boot_err_network: "连不上服务器，请检查网络连接后重试",
        boot_err_pi: "无法连接到树莓派：设备可能已离线，或隧道未运行",
        boot_err_key: "访问密钥无效或已过期，请用最新的分享链接重新打开",
        boot_err_http: "设备列表加载失败（HTTP {status}）",
        refresh: "刷新", not_synced: "未同步",
        last_synced: "最后同步时间: {time}", conn_lost: "连接已断开，显示最后一次数据",

        // 环境视图与卡片
        no_data_node: "该节点暂无数据", temp: "温度", humidity: "湿度",
        soil_moisture: "土壤湿度", soil_adc_raw: "土壤 ADC", pressure: "气压",
        other_metrics: "其它指标",
        camera: "相机", cam_alt: "实时画面，点击获取高清抓拍",
        capturing_hd: "正在拍摄高清图片...", hd_capture_est: "正在拍摄高清图片... (约10秒+)",
        cam_capturing: "相机正在拍摄中，请稍后再试", cam_offline: "相机硬件离线或故障",
        net_disconnect: "网络已断开", fail_hd: "获取高清图片失败",
        photo_viewer: "照片查看器", hd_view: "高清视图", close: "关闭",
        light_title: "补光灯", light_on: "补光灯已开启", light_off: "补光灯已关闭",
        light_fail: "补光灯切换失败", state_on: "开", state_off: "关",
        light_offline: "离线", light_last_seen: "上次在线 {time}", light_no_reply: "插座无响应",
        manual_water: "手动浇水", duration_s: "时长 (秒):", water_btn: "浇水",
        watering_cmd: "指令已发送", watering_ing: "正在浇水...", water_fail: "浇水失败",
        water_clamped: "浇水时长需在 {min}–{max} 秒之间，已自动调整",

        // 系统视图
        power_status: "电源状态", cpu_temp: "处理器温度", ram_used: "内存使用率", disk_used: "存储使用率",

        // 历史视图
        env_trends: "环境趋势", past_24h: "24h", past_7d: "7天", daily_avg: "日均", watering_log: "浇水",
        photo_log: "照片", chart_loading: "图表数据加载中...", no_data: "暂无数据",
        no_water_records: "暂无浇水记录", load_failed: "加载失败，请检查连接",
        chart_lib_missing: "图表组件加载失败",
        chart_temp: "温度 (℃)", temp_core: "核心 (50%)", temp_range: "范围",
        chart_hum: "湿度 (%)", chart_soil: "土壤 (%)",
        chart_pres: "气压 (hPa)", chart_water: "浇水 (秒)", chart_fed: "喂食",
        table_duration: "时长 (秒)", table_soil: "土壤湿度 (%)", table_pulses: "脉冲数",
        table_soil_after: "浇后湿度 (%)", table_time: "时间", syncing: "同步中...",

        // 照片时间轴与延时导出
        no_photos: "暂无照片", prev_photo: "上一张", play_timelapse: "播放延时",
        next_photo: "下一张", playback_speed: "播放速度",
        export_timelapse: "导出延时", export_title: "导出延时摄影",
        export_format_label: "导出格式", format_mp4_title: "MP4 视频",
        format_mp4_desc: "全平台兼容，高画质，体积极小，播放极其流畅",
        format_gif_title: "GIF 动图", format_gif_desc: "动态图片，适合社交分享与动图展示",
        recommended: "推荐", export_quality_label: "画面质量",
        quality_hd_title: "高清原图 (1080p)", quality_hd_desc: "树莓派端基于高清原图流式合成，画面清晰细腻",
        quality_sd_title: "标清快速 (480p)", quality_sd_desc: "使用缩略图合成，文件更小、生成速度更快",
        export_speed_label: "播放速度",
        speed_1fps: "1 FPS (1.0秒 / 天)", speed_2fps: "2 FPS (0.5秒 / 天)",
        speed_4fps: "4 FPS (0.25秒 / 天)", speed_8fps: "8 FPS (0.125秒 / 天)",
        export_watermark_label: "包含日期水印",
        export_generating: "正在合成延时...", export_generating_hint: "由树莓派服务端流式合成中，无需下载海量原图...",
        export_run_in_bg: "后台运行", export_completed: "导出完成",
        export_completed_toast: "延时已生成！点击立即下载",
        export_notif_title: "延时摄影已生成",
        export_notif_body: "植物延时已合成完毕，点击即可下载！",
        export_re_export: "重新导出", export_download: "下载文件",
        export_download_ready: "已有生成好的文件 ({size})", export_file_size: "文件大小: {size}",
        cancel: "取消", start_export: "开始导出",
        export_success: "导出完成，已触发下载", export_fail: "导出失败: {msg}",
        export_started_toast: "已在后台开始导出，完成后将通知您",
        export_in_progress: "正在后台合成延时 ({percent}%)...",
        export_frames_progress: "{current} / {total} 帧 ({percent}%)",
        export_busy: "当前已有导出任务正在进行中，请稍候",
        export_gif: "导出 GIF", exporting: "合成中...", gif_start: "正在合成延时动图，请稍候...",
        gif_success: "GIF 动图已生成", gif_error: "GIF 合成失败，请重试",
        gif_lib_missing: "动图组件准备中，请稍后再试",
        gif_sampled: "照片较多，已从 {total} 张中均匀抽取 {n} 张合成",

        // 设置页
        auto_water: "自动浇水",
        threshold: "触发湿度下限 (%)", water_target: "目标湿度上限 (%)",
        duration: "单次脉冲时长 (秒)", water_pulse_interval: "脉冲间隔 (秒)",
        water_max_pulses: "最大脉冲数", water_min_interval: "最小间隔 (小时)",
        water_thresholds: "湿度阈值",
        water_threshold_hint: "由于脉冲设置和土壤特性，实际湿度一般都会高于设定的目标阈值。",
        water_pulse_config: "脉冲配置",
        sentence_pump: "单次抽水", sentence_sec_wait: "秒，等待", sentence_sec: "秒",
        water_limits: "限制", sentence_max: "最多连续", sentence_pulses_wait: "次脉冲。之后至少等待",
        sentence_hours: "小时", water_time_window: "允许运行时间段",
        pump_safety: "水泵安全", pump_safety_loading: "正在检查安全状态…",
        pump_ready: "安全状态正常，允许手动与自动浇水。",
        pump_manual_stopped: "人工急停已开启，水泵所有供水动作已暂停。",
        pump_sensor_locked: "土壤读数骤降触发联锁，等待读数回稳（已确认 {count}/{needed} 次）。",
        pump_both_locked: "人工急停与传感器联锁同时生效中，供水动作已暂停。",
        pump_emergency_stop: "水泵急停", pump_emergency_release: "解除",
        pump_stop_set: "水泵急停已启用", pump_stop_released: "人工急停已解除",
        pump_stop_fail: "水泵安全状态更新失败",
        pump_off_fail: "安全锁已启用，但硬件断电指令下发失败",
        start_hour: "开始时间 (整点)", end_hour: "结束时间 (整点)",
        soil_calibration: "土壤自动校准",
        soil_calibration_desc: "每天凌晨离线扫描近期土壤 ADC 历史，重新估计 100% 湿度基准。",
        calib_window_days: "统计窗口 (天)", calib_max_drift: "单次最大漂移 (%)",
        fill_light: "补光灯", mode: "模式", fixed_time: "定时",
        sunrise_sunset: "日出 & 日落", turn_on: "开启时间", turn_off: "关闭时间",
        lat: "纬度", lng: "经度", auto: "自动",
        on_offset: "开启偏移 (分钟)", off_offset: "关闭偏移 (分钟)",
        currently_scheduled: "当前计划: {on} 至 {off}",
        photo_capture: "拍照", photo_fill_light: "拍照时开启补光灯",
        daily_photo: "每日照片", photo_hour: "每日拍照时刻 (整点)",
        retake_photo: "重拍当日照片", retake_confirm_btn: "再次点击以覆盖",
        retake_confirm: "当日已有照片，再次点击确认覆盖",
        retaking_btn: "拍摄中...", retake_success: "当日照片已重新拍摄",
        retake_fail: "重拍失败",
        save_cfg: "保存配置", saving: "保存中...",
        cfg_saved: "配置已保存", fail_save: "配置保存失败",
        fail_load_cfg: "配置读取失败",

        // 节点设置
        node_settings_title: "节点设置",
        node_settings_desc: "通过 MQTT 实时同步到 ESP32 节点的运行参数",
        cfg_temp_alarm_high: "高温报警阈值",
        cfg_temp_alarm_low: "低温报警阈值",
        cfg_feed_reset_hour: "每日喂食重置时刻",
        fed_yes: "已喂食",
        fed_no: "未喂食",
        fed_skipped: "已跳过",

        // 传感器额外指标
        metric_illuminance: "光照强度", metric_lux: "光照强度", metric_co2: "二氧化碳",
        metric_tvoc: "挥发性有机物", metric_ec: "电导率", metric_ph: "酸碱度",
        metric_altitude: "海拔", metric_gas_resistance: "气体电阻",
        metric_battery: "电量", metric_battery_percent: "电量", metric_uv_index: "紫外线指数",
        metric_power: "功率", metric_energy: "用电量",
        metric_pm25: "PM2.5", metric_pm10: "PM10", metric_rssi: "信号强度",
        metric_wind_speed: "风速", metric_rainfall: "降雨量", metric_noise: "噪音",
        metric_water_temp: "水温", metric_fed: "喂食状态",
    }
};

export const LANG_KEY = "dewy_lang";
export const SUPPORTED_LANGS = ["en", "zh"];

function detectLang() {
    try {
        const saved = localStorage.getItem(LANG_KEY);
        if (SUPPORTED_LANGS.includes(saved)) return saved;
    } catch (e) {
        // 隐私模式下 localStorage 可能抛异常，退回浏览器语言即可
    }
    const nav = typeof navigator !== "undefined" ? navigator.language : "";
    return (nav && nav.startsWith("zh")) ? "zh" : "en";
}

let currentLang = detectLang();

/** 记住语言覆盖。由 checkMagicLink 在首屏渲染前调用，所以不需要重绘。
 *
 *  返回"生效语言是否发生了变化"。
 */
export function setLang(lang) {
    if (!SUPPORTED_LANGS.includes(lang)) return false;

    // 即使与当前生效值相同也要落盘：这是用户的显式选择，不该因为"碰巧和
    // navigator.language 一致"就不被记住——否则哪天浏览器语言变了，
    // 这个选择会静默失效。落盘与"是否需要重绘"是两件事。
    try {
        localStorage.setItem(LANG_KEY, lang);
    } catch (e) {
        // 存不下就只在本次会话生效
    }

    if (lang === currentLang) return false;
    currentLang = lang;
    return true;
}

function t(key, replacements = {}) {
    let text = translations[currentLang][key] || key;
    for (let k in replacements) {
        text = text.replace(`{${k}}`, replacements[k]);
    }
    return text;
}

/** 带兜底的翻译：查不到就用调用方给的 fallback，而不是把 key 显示出来。
 *
 *  给字段名不可预知的场合用（额外指标的标签）——那里 key 是运行时才知道的，
 *  未收录是常态而非疏漏，直接显示 "metric_co2" 才是错的。
 */
export function tf(key, fallback) {
    return translations[currentLang][key] || fallback;
}

export { t };

export function applyTranslations() {
    document.querySelectorAll("[data-i18n]").forEach(el => {
        const key = el.getAttribute("data-i18n");
        if (key === "currently_scheduled") return; // Handled dynamically
        el.innerText = t(key);
    });

    document.querySelectorAll("[data-i18n-title]").forEach(el => {
        el.setAttribute("title", t(el.getAttribute("data-i18n-title")));
    });

    document.querySelectorAll("[data-i18n-placeholder]").forEach(el => {
        el.setAttribute("placeholder", t(el.getAttribute("data-i18n-placeholder")));
    });

    document.querySelectorAll("[data-i18n-aria]").forEach(el => {
        el.setAttribute("aria-label", t(el.getAttribute("data-i18n-aria")));
    });

    document.querySelectorAll("[data-i18n-alt]").forEach(el => {
        el.setAttribute("alt", t(el.getAttribute("data-i18n-alt")));
    });

    // 让屏幕阅读器与浏览器用对语言
    document.documentElement.lang = currentLang;
}
