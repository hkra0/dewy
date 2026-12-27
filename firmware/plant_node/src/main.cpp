#include <Arduino.h>
#include <esp_task_wdt.h>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include "config.h"
#include "sensors.h"
#include "led.h"
#include "feeding.h"
#include "network.h"
#include "temperature_alarm.h"
#include "maintenance.h"

static uint32_t lastSend=0;
static char lastStatus[224]{};

void setup() {
    Serial.begin(115200);
    // 在启动任何依赖 localtime_r/mktime 的模块或网络任务前设置一次时区，
    // 防止网络任务在另一核调用 setenv("TZ") 触发数据竞争或缓存出 UTC 时间戳。
    setenv("TZ", DEWY_TZ, 1);
    tzset();
    maintenance_init();
    config_init(); led_init(); feeding_init(); sensors_init(); network_init();
    esp_task_wdt_add(nullptr);
}

void loop() {
    esp_task_wdt_reset();
    // Network I/O runs on its own task. Hardware interaction never waits for a broker.
    network_loop();
    const uint32_t now=millis();
    auto water=sensors_water();
    sensors_tick();
    auto readings=sensors_read();
    temperature_alarm_update(water);
    auto policySample=water;
    if(temperature_alarms.events[aqua::Probe].active) policySample.pause=aqua::Sample::Fault;
    else if(temperature_alarms.events[aqua::High].active) policySample.pause=aqua::Sample::Hot;
    else if(temperature_alarms.events[aqua::Low].active) policySample.pause=aqua::Sample::Cold;
    feeding_update(policySample);
    auto f=feeding_get_state();
    led_update(f.prompting,water.value,water.valid,feeding_get_touch_overlay());
    // Stack buffer eliminates ~3,000 String heap allocations/sec at 200 Hz.
    char status[224];
    int pos=snprintf(status,sizeof(status),"%s|%s|%d|%d|%d|%d|%s",
                     f.status ? f.status : "",
                     f.fed_time.c_str(),
                     f.next_date,
                     f.meals_fed,
                     f.meals_skipped,
                     f.meals_target,
                     f.next_meal_time.c_str());
    for(int i=0;i<aqua::AlarmCount && pos>0 && size_t(pos)<sizeof(status);i++) {
        const auto& e=temperature_alarms.events[i];
        int n=snprintf(status+pos,sizeof(status)-size_t(pos),"|%d%d%d%lu",
                       e.active ? 1 : 0,
                       e.acknowledged ? 1 : 0,
                       e.silenced ? 1 : 0,
                       static_cast<unsigned long>(e.id));
        if(n>0) pos+=n;
    }
    if(strcmp(status,lastStatus)!=0 || uint32_t(now-lastSend)>=SENSOR_INTERVAL_MS) {
        // Copies data into a queue; the network task publishes the newest snapshot.
        network_publish_data(readings,f); lastSend=now;
        strncpy(lastStatus,status,sizeof(lastStatus)-1);
        lastStatus[sizeof(lastStatus)-1]='\0';
    }
    maintenance_loop_heartbeat();
    delay(5); // ~200 Hz smooth loop for Oklab motion & Sigma-Delta dithering
}
