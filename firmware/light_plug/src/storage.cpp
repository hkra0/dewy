#include "storage.h"
#include <ArduinoJson.h>
#include <LittleFS.h>

#ifndef WIFI_SSID
#define WIFI_SSID ""
#endif
#ifndef WIFI_PASSWORD
#define WIFI_PASSWORD ""
#endif
#ifndef MQTT_HOST
#define MQTT_HOST ""
#endif
#ifndef MQTT_PORT
#define MQTT_PORT 1883
#endif
#ifndef MQTT_CLIENT_ID
#define MQTT_CLIENT_ID "dewy_plug"
#endif
#ifndef MQTT_TOPIC
#define MQTT_TOPIC "dewy_light"
#endif

static constexpr const char* kConfigPath = "/config.json";
static constexpr const char* kSchedulePath = "/schedule.json";
// ESP.rtcUserMemoryWrite 已自动跳过 256B 系统区（从 0x60001200 开始，共 128 个 4B 块）；
// eboot OTA 命令占用用户区前 128 字节（块 0..31），因此快照必须放在块 32 之后，
// 否则 OTA 重启前写 RTC 快照会破坏 eboot_command 导致 bootloader 忽略新固件并回退旧版本。
static constexpr uint32_t kRtcOffsetBlocks = 64;  // 字节偏移 256..295（总容量 512B）
static_assert(kRtcOffsetBlocks >= 32, "Must stay clear of eboot_command (RTC user blocks 0..31)");
static_assert(kRtcOffsetBlocks * 4 + sizeof(plug::RtcSnapshot) <= 512, "RtcSnapshot exceeds RTC user memory");

static bool write_json_atomic(const char* path, const JsonDocument& doc) {
    String tmp = String(path) + ".tmp";
    File f = LittleFS.open(tmp, "w");
    if (!f) return false;
    size_t written = serializeJson(doc, f);
    f.flush();
    f.close();
    if (written == 0) {
        LittleFS.remove(tmp);
        return false;
    }
    // LittleFS 支持原子覆盖重命名；不先 remove(path)，避免写盘瞬间断电丢失旧配置。
    if (LittleFS.rename(tmp, path)) {
        return true;
    }
    LittleFS.remove(path);
    return LittleFS.rename(tmp, path);
}

static bool load_json_file(const char* path, JsonDocument& doc) {
    File f = LittleFS.open(path, "r");
    if (f) {
        DeserializationError err = deserializeJson(doc, f);
        f.close();
        if (!err) return true;
    }
    // 若主文件损坏或缺失，尝试从遗留的 .tmp 文件恢复
    String tmp = String(path) + ".tmp";
    File tf = LittleFS.open(tmp, "r");
    if (!tf) return false;
    DeserializationError err = deserializeJson(doc, tf);
    tf.close();
    if (err) return false;
    LittleFS.rename(tmp, path);
    return true;
}

bool storage_init() {
    if (LittleFS.begin()) return true;
    // 偶发挂载失败先重试一次，避免误格式化抹掉已有 Wi-Fi/引脚配置
    delay(20);
    if (LittleFS.begin()) return true;
    // 首次刷入从卖家固件切换过来时文件系统区可能未格式化，尝试格式化一次
    if (LittleFS.format() && LittleFS.begin()) return true;
    return false;
}

static void apply_compile_defaults(RuntimeConfig& cfg) {
    cfg.wifi_ssid = WIFI_SSID;
    cfg.wifi_pass = WIFI_PASSWORD;
    cfg.mqtt_host = MQTT_HOST;
    cfg.mqtt_port = MQTT_PORT;
    cfg.client_id = MQTT_CLIENT_ID;
    cfg.topic = MQTT_TOPIC;
    cfg.pins = plug::PinConfig{};
}

void storage_load_config(RuntimeConfig& cfg) {
    apply_compile_defaults(cfg);
    JsonDocument doc;
    if (!load_json_file(kConfigPath, doc)) {
        return;
    }

    if (doc["wifi_ssid"].is<const char*>() && strlen(doc["wifi_ssid"]) > 0) {
        cfg.wifi_ssid = doc["wifi_ssid"].as<const char*>();
    }
    if (doc["wifi_pass"].is<const char*>()) {
        cfg.wifi_pass = doc["wifi_pass"].as<const char*>();
    }
    if (doc["mqtt_host"].is<const char*>() && strlen(doc["mqtt_host"]) > 0) {
        cfg.mqtt_host = doc["mqtt_host"].as<const char*>();
    }
    if (doc["mqtt_port"].is<uint16_t>()) {
        uint16_t p = doc["mqtt_port"].as<uint16_t>();
        if (p > 0) cfg.mqtt_port = p;
    }
    if (doc["client_id"].is<const char*>() && strlen(doc["client_id"]) > 0) {
        cfg.client_id = doc["client_id"].as<const char*>();
    }
    if (doc["topic"].is<const char*>() && strlen(doc["topic"]) > 0) {
        cfg.topic = doc["topic"].as<const char*>();
    }

    plug::PinConfig loaded = cfg.pins;
    if (doc["relay_pin"].is<int>()) loaded.relay_pin = doc["relay_pin"].as<int8_t>();
    if (doc["relay_active_low"].is<bool>()) loaded.relay_active_low = doc["relay_active_low"].as<bool>();
    if (doc["blue_led_pin"].is<int>()) loaded.blue_led_pin = doc["blue_led_pin"].as<int8_t>();
    if (doc["blue_led_active_low"].is<bool>()) loaded.blue_led_active_low = doc["blue_led_active_low"].as<bool>();
    if (doc["red_led_pin"].is<int>()) loaded.red_led_pin = doc["red_led_pin"].as<int8_t>();
    if (doc["red_led_active_low"].is<bool>()) loaded.red_led_active_low = doc["red_led_active_low"].as<bool>();
    if (doc["button_pin"].is<int>()) loaded.button_pin = doc["button_pin"].as<int8_t>();
    if (doc["button_active_low"].is<bool>()) loaded.button_active_low = doc["button_active_low"].as<bool>();
    if (loaded.valid()) {
        cfg.pins = loaded;
    }
}

bool storage_save_config(const RuntimeConfig& cfg) {
    if (!cfg.pins.valid()) return false;
    JsonDocument doc;
    doc["wifi_ssid"] = cfg.wifi_ssid;
    doc["wifi_pass"] = cfg.wifi_pass;
    doc["mqtt_host"] = cfg.mqtt_host;
    doc["mqtt_port"] = cfg.mqtt_port;
    doc["client_id"] = cfg.client_id;
    doc["topic"] = cfg.topic;
    doc["relay_pin"] = cfg.pins.relay_pin;
    doc["relay_active_low"] = cfg.pins.relay_active_low;
    doc["blue_led_pin"] = cfg.pins.blue_led_pin;
    doc["blue_led_active_low"] = cfg.pins.blue_led_active_low;
    doc["red_led_pin"] = cfg.pins.red_led_pin;
    doc["red_led_active_low"] = cfg.pins.red_led_active_low;
    doc["button_pin"] = cfg.pins.button_pin;
    doc["button_active_low"] = cfg.pins.button_active_low;
    return write_json_atomic(kConfigPath, doc);
}

void storage_load_schedule(plug::ScheduleConfig& sched) {
    sched = plug::ScheduleConfig{};
    JsonDocument doc;
    if (!load_json_file(kSchedulePath, doc)) {
        return;
    }

    bool valid = doc["valid"] | false;
    uint16_t on_min = doc["on_min"] | 450;
    uint16_t off_min = doc["off_min"] | 1290;
    if (!valid || on_min >= 1440 || off_min >= 1440) return;

    sched.valid = true;
    sched.enabled = doc["enabled"] | true;
    sched.on_min = on_min;
    sched.off_min = off_min;
    sched.tz_offset = doc["tz_offset"] | 28800;

    bool photo_en = doc["photo_enabled"] | false;
    uint16_t photo_on = doc["photo_on_min"] | 716;
    uint16_t photo_off = doc["photo_off_min"] | 724;
    if (photo_en && photo_on < 1440 && photo_off < 1440 && photo_on != photo_off) {
        sched.photo_enabled = true;
        sched.photo_on_min = photo_on;
        sched.photo_off_min = photo_off;
    } else {
        sched.photo_enabled = false;
    }
}

bool storage_save_schedule(const plug::ScheduleConfig& sched) {
    JsonDocument doc;
    doc["valid"] = sched.valid;
    doc["enabled"] = sched.enabled;
    doc["on_min"] = sched.on_min;
    doc["off_min"] = sched.off_min;
    doc["tz_offset"] = sched.tz_offset;
    doc["photo_enabled"] = sched.photo_enabled;
    doc["photo_on_min"] = sched.photo_on_min;
    doc["photo_off_min"] = sched.photo_off_min;
    return write_json_atomic(kSchedulePath, doc);
}

bool storage_read_rtc(plug::RtcSnapshot& snap) {
    static_assert(sizeof(plug::RtcSnapshot) % 4 == 0, "RtcSnapshot must be 4-byte aligned");
    if (!ESP.rtcUserMemoryRead(kRtcOffsetBlocks, reinterpret_cast<uint32_t*>(&snap), sizeof(snap))) {
        return false;
    }
    return snap.verify();
}

void storage_write_rtc(const plug::RtcSnapshot& snap) {
    plug::RtcSnapshot copy = snap;
    copy.finalize();
    ESP.rtcUserMemoryWrite(kRtcOffsetBlocks, reinterpret_cast<uint32_t*>(&copy), sizeof(copy));
}

void storage_clear_rtc() {
    uint32_t zeros[sizeof(plug::RtcSnapshot) / 4]{};
    ESP.rtcUserMemoryWrite(kRtcOffsetBlocks, zeros, sizeof(zeros));
}
