#pragma once

#include <Arduino.h>
#include "plug_policy.h"
#include "storage.h"

using PlugMqttPublishFn = bool (*)(const char* topic, const char* payload, bool retain);
using PlugSaveRebootFn = void (*)(const char* reason);
using PlugPinsUpdatedFn = void (*)();
using PlugTelemetryFn = struct PlugTelemetry (*)(uint32_t now_ms);

struct PlugTelemetry {
    bool relay_on = false;
    bool autonomous_mode = false;
    bool safe_mode = false;
    bool time_valid = false;
    int64_t now_epoch = 0;
    int rssi = 0;
    uint32_t uptime_s = 0;
    uint8_t watchdog_reboots = 0;
    uint8_t crash_streak = 0;
    String ip;
    plug::ScheduleConfig schedule;
    plug::PinConfig pins;
};

void plug_maint_init(RuntimeConfig& cfg,
                     PlugMqttPublishFn pub_fn,
                     PlugSaveRebootFn reboot_fn,
                     PlugPinsUpdatedFn pins_cb,
                     PlugTelemetryFn tel_fn);

void plug_maint_on_connected();
void plug_maint_notify_schedule_changed();
void plug_maint_handle_message(const uint8_t* payload, size_t length);
void plug_maint_tick(uint32_t now_ms, bool mqtt_connected);
bool plug_maint_ota_active();
void plug_maint_abort_ota(const char* reason);
void plug_maint_abort_updater();
bool plug_maint_enabled();
const char* plug_maint_build_id();
const char* plug_maint_boot_id();
