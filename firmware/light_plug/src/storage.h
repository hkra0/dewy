#pragma once

#include <Arduino.h>
#include "plug_policy.h"

struct RuntimeConfig {
    String wifi_ssid;
    String wifi_pass;
    String mqtt_host;
    uint16_t mqtt_port = 1883;
    String client_id;
    String topic;
    plug::PinConfig pins;
};

bool storage_init();
void storage_load_config(RuntimeConfig& cfg);
bool storage_save_config(const RuntimeConfig& cfg);
void storage_load_schedule(plug::ScheduleConfig& sched);
bool storage_save_schedule(const plug::ScheduleConfig& sched);

bool storage_read_rtc(plug::RtcSnapshot& snap);
void storage_write_rtc(const plug::RtcSnapshot& snap);
void storage_clear_rtc();
