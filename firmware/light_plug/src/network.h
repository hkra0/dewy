#pragma once

#include <Arduino.h>
#include "plug_policy.h"
#include "storage.h"

void network_init(RuntimeConfig& cfg,
                  plug::PlugController& ctrl,
                  bool safe_mode,
                  uint8_t watchdog_reboots,
                  uint8_t crash_streak);
void network_loop(uint32_t now_ms);
bool network_wifi_connected();
bool network_mqtt_connected();
bool network_report_relay_state(const char* source = nullptr);
void network_save_rtc_snapshot(uint32_t now_ms);
void network_save_rtc_and_reboot(const char* reason);
void network_mark_boot_stable();
