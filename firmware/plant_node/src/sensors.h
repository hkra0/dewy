#pragma once
#include <Arduino.h>
#include "aqua_model.h"

struct SensorReadings {
    float temperature;   // 环境温度 (AHT20, ℃)
    bool  temp_ok;
    float humidity;      // 环境湿度 (AHT20, %)
    bool  hum_ok;
    float pressure;      // 气压 (BMP280, hPa)
    bool  press_ok;
    float water_temp;    // 水温 (DS18B20, ℃)
    uint32_t water_temp_age;
    bool  water_temp_ok; // 水温是否有效
};

void sensors_init();
void sensors_tick();
SensorReadings sensors_read();

aqua::Sample sensors_water();
