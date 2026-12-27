#pragma once
#include <Arduino.h>

// I2C 引脚定义 (AHT20 + BMP280)，可通过 build_flags 覆盖以适配不同开发板
#ifndef SDA_PIN
#define SDA_PIN          12
#endif
#ifndef SCL_PIN
#define SCL_PIN          13
#endif

// DS18B20 水温传感器引脚
#ifndef DS18B20_PIN
#define DS18B20_PIN      11
#endif

// WS2812B RGB 灯引脚与数量
#ifndef WS2812B_PIN
#define WS2812B_PIN      10
#endif
#ifndef NUM_LEDS
#define NUM_LEDS          1
#endif

// TTP223 触摸传感器引脚
#ifndef TOUCH_PIN
#define TOUCH_PIN         9
#endif

// 时区字符串（POSIX TZ），在 setup() 启动任何后台任务前设置一次，避免运行期跨核竞态
#ifndef DEWY_TZ
#define DEWY_TZ "CST-8"
#endif

// 常量
#define SENSOR_INTERVAL_MS      5000UL
#define TOUCH_DEBOUNCE_MS       80UL
#define TOUCH_HOLD_INTENT_MS    500UL
#define LONG_PRESS_MS           1800UL
#define TOUCH_COOLDOWN_MS       900UL
#define FEED_CANCEL_WINDOW_MS   15000UL

#include "aqua_model.h"
using RuntimeConfig = aqua::Config;
extern RuntimeConfig rtConfig;
void config_init();
bool config_apply(const char* json);
String config_to_json();
