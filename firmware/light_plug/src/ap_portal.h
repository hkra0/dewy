#pragma once

#include <Arduino.h>
#include "storage.h"

// 仅在长按 5 秒或 Wi-Fi 未配置时动态启动应急配网热点与本地 HTTP 门户。
// 平时 STA 模式零内存占用、不开放任何端口。
void ap_portal_start(RuntimeConfig& cfg);
void ap_portal_loop(uint32_t now_ms);
bool ap_portal_active();
bool ap_portal_ota_in_progress();
