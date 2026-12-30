#include "network.h"
#include "ap_portal.h"
#include "hardware.h"
#include "plug_log.h"
#include "plug_maint.h"
#include <ArduinoJson.h>
#include <ESP8266WiFi.h>
#include <PubSubClient.h>
#include <ctime>

#ifndef DEWY_FW_VERSION
#define DEWY_FW_VERSION "dewy-plug-1.0.7"
#endif
#ifndef DEWY_NTP_SERVER_1
#define DEWY_NTP_SERVER_1 "pool.ntp.org"
#endif
#ifndef DEWY_NTP_SERVER_2
#define DEWY_NTP_SERVER_2 "time.cloudflare.com"
#endif

static RuntimeConfig* g_cfg = nullptr;
static plug::PlugController* g_ctrl = nullptr;
static plug::ReconnectPolicy g_reconnect;
static WiFiClient g_wifi_client;
static PubSubClient g_mqtt(g_wifi_client);

static bool g_safe_mode = false;
static uint8_t g_watchdog_reboots = 0;
static uint8_t g_crash_streak = 0;
static bool g_was_wifi = false;
static uint32_t g_last_status_pub_ms = 0;
static uint32_t g_last_ntp_check_ms = 0;
static uint32_t g_last_rtc_save_ms = 0;
static bool g_ntp_configured = false;

// PubSubClient 收发共用内部缓冲区：禁止在 on_mqtt_callback 内同步调用 publish()，
// 否则会覆写正在处理的报文/PUBACK 导致 broker 报 malformed packet 断连。
static bool g_pending_maint = false;
static uint8_t g_pending_maint_buf[2048]{};
static size_t g_pending_maint_len = 0;
static bool g_pending_relay_report = false;

static PlugTelemetry build_telemetry(uint32_t now_ms) {
    PlugTelemetry t;
    t.relay_on = g_ctrl->relay_on();
    t.autonomous_mode = g_ctrl->autonomous_mode();
    t.safe_mode = g_safe_mode;
    t.time_valid = g_ctrl->clock.valid();
    t.now_epoch = t.time_valid ? g_ctrl->clock.now_epoch(now_ms) : 0;
    t.rssi = WiFi.status() == WL_CONNECTED ? WiFi.RSSI() : 0;
    t.uptime_s = now_ms / 1000u;
    t.watchdog_reboots = g_watchdog_reboots;
    t.crash_streak = g_crash_streak;
    t.ip = WiFi.status() == WL_CONNECTED ? WiFi.localIP().toString() : "";
    t.schedule = g_ctrl->schedule;
    t.pins = g_cfg->pins;
    return t;
}

static bool mqtt_publish_raw(const char* topic, const char* payload, bool retain) {
    if (!g_mqtt.connected()) return false;
    bool ok = g_mqtt.publish(topic, payload, retain);
    if (!ok) {
        // PubSubClient 弱网部分写入超时不会自动断连；直接关闭底层 TCP（不调用 disconnect()
        // 避免向残缺帧尾追加 MQTTDISCONNECT 字节），防止下一次发布拼接进半截包触发 broker 报 malformed packet。
        g_wifi_client.stop();
    }
    return ok;
}

static void publish_lwt_status(uint32_t now_ms) {
    if (!g_mqtt.connected()) return;
    JsonDocument doc;
    doc["online"] = true;
    doc["state"] = g_ctrl->relay_on() ? "ON" : "OFF";
    doc["mode"] = g_safe_mode ? "safe_mode" : (g_ctrl->autonomous_mode() ? "autonomous" : "online");
    doc["rssi"] = WiFi.RSSI();
    doc["ip"] = WiFi.localIP().toString();
    doc["uptime_s"] = now_ms / 1000u;
    doc["fw"] = DEWY_FW_VERSION;
    doc["build"] = plug_maint_build_id();
    doc["time_valid"] = g_ctrl->clock.valid();
    doc["schedule_valid"] = g_ctrl->schedule.valid;
    if (g_ctrl->pulse_active()) doc["pulse"] = true;
    doc["reset_reason"] = ESP.getResetReason();

    String out;
    serializeJson(doc, out);
    String topic = g_cfg->topic + "/status";
    if (mqtt_publish_raw(topic.c_str(), out.c_str(), true)) {
        g_last_status_pub_ms = now_ms;
    }
}

bool network_report_relay_state(const char* source) {
    if (!g_mqtt.connected() || !g_cfg || !g_ctrl) return false;
    JsonDocument doc;
    doc["information"] = g_ctrl->relay_on() ? "n1" : "f1";
    doc["id"] = g_cfg->client_id;
    if (source && source[0]) {
        doc["source"] = source;
    }
    String out;
    serializeJson(doc, out);
    if (!mqtt_publish_raw(g_cfg->topic.c_str(), out.c_str(), false)) {
        return false;
    }
    publish_lwt_status(millis());
    return true;
}

void network_save_rtc_snapshot(uint32_t now_ms) {
    if (!g_ctrl) return;
    plug::RtcSnapshot snap = g_ctrl->capture_rtc(now_ms, g_crash_streak, g_watchdog_reboots);
    storage_write_rtc(snap);
    g_last_rtc_save_ms = now_ms;
}

void network_save_rtc_and_reboot(const char* reason) {
    bool is_wd = (reason && strcmp(reason, "watchdog") == 0);
    uint8_t next_wd = is_wd ? static_cast<uint8_t>(g_watchdog_reboots < 250 ? g_watchdog_reboots + 1 : 250) : 0;
    // 优雅重启（远程重启/OTA/看门狗重启）不属于开机崩溃，清零 crash_streak
    plug::RtcSnapshot snap = g_ctrl->capture_rtc(millis(), 0, next_wd);
    storage_write_rtc(snap);
    plug_log.logf("Rebooting (%s), relay=%d time_valid=%d",
                  reason ? reason : "unknown", snap.relay_on, snap.time_valid);
    delay(80);
    ESP.restart();
}

void network_mark_boot_stable() {
    if (g_crash_streak != 0) {
        g_crash_streak = 0;
        plug::RtcSnapshot snap = g_ctrl->capture_rtc(millis(), 0, g_watchdog_reboots);
        storage_write_rtc(snap);
    }
}

static void on_pins_updated() {
    if (!g_safe_mode) {
        hardware_apply_pins(g_cfg->pins, g_ctrl->relay_on());
    }
}

static void on_mqtt_callback(char* topic, byte* payload, unsigned int length) {
    if (!g_cfg || !g_ctrl || !payload || length == 0) return;
    uint32_t now_ms = millis();

    String maint_topic = g_cfg->topic + "/plug/set";
    if (maint_topic.equals(topic)) {
        if (length <= sizeof(g_pending_maint_buf)) {
            memcpy(g_pending_maint_buf, payload, length);
            g_pending_maint_len = length;
            g_pending_maint = true;
        }
        return;
    }

    if (g_safe_mode) return;

    String sched_topic = g_cfg->topic + "/schedule";
    if (sched_topic.equals(topic)) {
        JsonDocument doc;
        if (deserializeJson(doc, payload, length)) return;
        uint16_t on_min = doc["on_min"] | 450;
        uint16_t off_min = doc["off_min"] | 1290;
        if (on_min >= 1440 || off_min >= 1440) return;

        plug::ScheduleConfig incoming;
        incoming.valid = true;
        incoming.enabled = doc["enabled"] | true;
        incoming.on_min = on_min;
        incoming.off_min = off_min;
        incoming.tz_offset = doc["tz_offset"] | 28800;

        bool photo_en = doc["photo_enabled"] | false;
        uint16_t photo_on = doc["photo_on_min"] | 0;
        uint16_t photo_off = doc["photo_off_min"] | 0;
        if (photo_en && photo_on < 1440 && photo_off < 1440 && photo_on != photo_off) {
            incoming.photo_enabled = true;
            incoming.photo_on_min = photo_on;
            incoming.photo_off_min = photo_off;
        }

        int64_t epoch = doc["epoch"] | 0LL;
        int64_t manual_until = doc["manual_until"] | 0LL;
        const char* desired = doc["desired"] | "";
        bool manual_desired = strcmp(desired, "ON") == 0;

        bool changed = g_ctrl->apply_schedule(incoming, epoch, manual_until, manual_desired, now_ms);
        if (changed) {
            storage_save_schedule(g_ctrl->schedule);
            plug_maint_notify_schedule_changed();
            if (incoming.photo_enabled) {
                plug_log.logf("Schedule updated: en=%d %02u:%02u-%02u:%02u photo=%02u:%02u-%02u:%02u",
                              incoming.enabled ? 1 : 0,
                              incoming.on_min / 60, incoming.on_min % 60,
                              incoming.off_min / 60, incoming.off_min % 60,
                              incoming.photo_on_min / 60, incoming.photo_on_min % 60,
                              incoming.photo_off_min / 60, incoming.photo_off_min % 60);
            } else {
                plug_log.logf("Schedule updated: en=%d %02u:%02u-%02u:%02u",
                              incoming.enabled ? 1 : 0,
                              incoming.on_min / 60, incoming.on_min % 60,
                              incoming.off_min / 60, incoming.off_min % 60);
            }
        }
        return;
    }

    if (g_cfg->topic.equals(topic)) {
        JsonDocument doc;
        if (deserializeJson(doc, payload, length)) return;
        // 关键防回环：只响应包含 command 的指令包，忽略自身发出的 information 回报包
        if (!doc["command"].is<const char*>()) return;
        const char* cmd = doc["command"].as<const char*>();
        auto res = g_ctrl->handle_command(cmd, now_ms);
        if (res.relay_changed) {
            hardware_set_relay(g_ctrl->relay_on());
            network_save_rtc_snapshot(now_ms);
            plug_log.logf("Cmd %s -> relay %s", cmd, g_ctrl->relay_on() ? "ON" : "OFF");
        }
        if (res.should_report) {
            g_pending_relay_report = true;
        }
    }
}

static void start_wifi_sta() {
    WiFi.persistent(false);
    WiFi.mode(WIFI_STA);
    WiFi.setSleepMode(WIFI_NONE_SLEEP);
    WiFi.setOutputPower(20.5f);
    WiFi.setAutoReconnect(true);
    WiFi.hostname(g_cfg->client_id);
    WiFi.begin(g_cfg->wifi_ssid.c_str(), g_cfg->wifi_pass.c_str());
    plug_log.logf("WiFi STA connecting to %s", g_cfg->wifi_ssid.c_str());
}

void network_init(RuntimeConfig& cfg,
                  plug::PlugController& ctrl,
                  bool safe_mode,
                  uint8_t watchdog_reboots,
                  uint8_t crash_streak) {
    g_cfg = &cfg;
    g_ctrl = &ctrl;
    g_safe_mode = safe_mode;
    g_watchdog_reboots = watchdog_reboots;
    g_crash_streak = crash_streak;

    // ESP8266 软件看门狗超时约 3.2s，socket 超时必须低于此阈值以防弱网阻塞触发软复位；
    // ESP8266 WiFiClient::setNoDelay() 在 connect() 之前是空操作，需用 setDefaultNoDelay(true) 生效。
    WiFiClient::setDefaultNoDelay(true);
    g_wifi_client.setTimeout(2500);
    g_mqtt.setBufferSize(2048);
    g_mqtt.setKeepAlive(45);
    g_mqtt.setSocketTimeout(2);
    g_mqtt.setCallback(on_mqtt_callback);

    plug_maint_init(cfg, mqtt_publish_raw, network_save_rtc_and_reboot, on_pins_updated, build_telemetry);

    if (cfg.wifi_ssid.isEmpty()) {
        plug_log.logf("No WiFi SSID configured, entering AP portal");
        ap_portal_start(cfg);
        return;
    }

    start_wifi_sta();
}

static void try_sync_ntp(uint32_t now_ms) {
    if (plug::elapsed_since(now_ms, g_last_ntp_check_ms) < 5000u) return;
    g_last_ntp_check_ms = now_ms;
    time_t t = time(nullptr);
    if (t >= 1700000000L) {
        g_ctrl->clock.sync(static_cast<int64_t>(t), now_ms);
    }
}

void network_loop(uint32_t now_ms) {
    if (ap_portal_active()) {
        ap_portal_loop(now_ms);
        return;
    }

    bool wifi_ok = (WiFi.status() == WL_CONNECTED);
    bool mqtt_ok = wifi_ok && g_mqtt.connected();
    const bool btn_busy = hardware_button_busy(now_ms);

    g_reconnect.observe_links(now_ms, wifi_ok, mqtt_ok);
    g_ctrl->set_wifi_connecting_fast(g_reconnect.mqtt_down_duration_ms(now_ms) < 60000u);

    if (wifi_ok) {
        if (!g_was_wifi) {
            g_was_wifi = true;
            plug_log.logf("WiFi connected ip=%s rssi=%d", WiFi.localIP().toString().c_str(), WiFi.RSSI());
            if (!g_ntp_configured) {
                configTime(0, 0, DEWY_NTP_SERVER_1, DEWY_NTP_SERVER_2);
                g_ntp_configured = true;
            }
        }
        try_sync_ntp(now_ms);

        if (!mqtt_ok && !btn_busy && !g_cfg->mqtt_host.isEmpty() && g_reconnect.should_try_mqtt(now_ms)) {
            g_wifi_client.setTimeout(2500);
            g_mqtt.setServer(g_cfg->mqtt_host.c_str(), g_cfg->mqtt_port);
            String lwt_topic = g_cfg->topic + "/status";
            const char* lwt_msg = "{\"online\":false}";
            bool ok = g_mqtt.connect(g_cfg->client_id.c_str(),
                                     nullptr, nullptr,
                                     lwt_topic.c_str(), 1, true, lwt_msg, true);
            // g_mqtt.connect() 同步耗时可达 2.5~7s：必须刷新 now_ms，
            // 否则 1500ms 重连保护窗未收到包就已过期，且失败退避会瞬间归零形成连续阻塞。
            now_ms = millis();
            if (ok) {
                g_wifi_client.setNoDelay(true);
                g_ctrl->begin_reconnect_sync(now_ms);
                const bool unsynced_btn = g_ctrl->button_override_unsynced();
                plug_log.logf("MQTT connected host=%s:%u", g_cfg->mqtt_host.c_str(), g_cfg->mqtt_port);
                bool link_ok = true;
                if (unsynced_btn) {
                    // 离线期间按过物理按键：先回报按键事件，再订阅主题，
                    // 配合重连保护窗口避免被 broker 旧 retained 指令弹回。
                    link_ok = network_report_relay_state("button");
                }
                bool sub_ok = false;
                if (link_ok) {
                    sub_ok = g_mqtt.subscribe(g_cfg->topic.c_str()) &&
                             g_mqtt.subscribe((g_cfg->topic + "/schedule").c_str());
                    if (sub_ok && plug_maint_enabled()) {
                        sub_ok = g_mqtt.subscribe((g_cfg->topic + "/plug/set").c_str(), 0);
                    }
                }
                bool report_ok = true;
                if (link_ok && sub_ok && !unsynced_btn) {
                    // 须在首次 connect/status 上报成功且 TCP 仍存活后再清零退避与看门狗计数，
                    // 否则弱网下首次上报短写断连会反复重置 120s Wi-Fi 重建与 300s 看门狗计时器。
                    report_ok = network_report_relay_state("connect") && g_mqtt.connected();
                }
                now_ms = millis();
                if (!link_ok || !sub_ok || !report_ok || !g_mqtt.connected()) {
                    plug_log.logf("MQTT post-connect setup failed (link=%d sub=%d rep=%d), resetting session",
                                  link_ok ? 1 : 0, sub_ok ? 1 : 0, report_ok ? 1 : 0);
                    g_wifi_client.stop();
                    g_reconnect.on_mqtt_attempt_failed(now_ms);
                    mqtt_ok = false;
                } else {
                    g_reconnect.on_mqtt_connected(now_ms);
                    g_watchdog_reboots = 0;
                    plug_maint_on_connected();
                    mqtt_ok = true;
                }
            } else {
                g_reconnect.on_mqtt_attempt_failed(now_ms);
                plug_log.logf("MQTT connect failed rc=%d backoff=%lums",
                              g_mqtt.state(),
                              static_cast<unsigned long>(g_reconnect.current_mqtt_backoff_ms()));
            }
        }
        if (mqtt_ok) {
            g_mqtt.loop();
            if (g_pending_relay_report) {
                g_pending_relay_report = false;
                network_report_relay_state("cmd");
            }
            if (g_pending_maint) {
                g_pending_maint = false;
                plug_maint_handle_message(g_pending_maint_buf, g_pending_maint_len);
            }
            if (!btn_busy && !plug_maint_ota_active() && plug::elapsed_since(millis(), g_last_status_pub_ms) >= 60000u) {
                publish_lwt_status(millis());
            }
        }
    } else {
        g_was_wifi = false;
    }

    // 每 60s 刷新一次 RTC 内存快照（零 Flash 磨损），异常复位后也能恢复最新继电器状态与时钟
    if (plug::elapsed_since(now_ms, g_last_rtc_save_ms) >= 60000u) {
        network_save_rtc_snapshot(now_ms);
    }

    if (g_reconnect.should_reset_wifi(now_ms, wifi_ok, mqtt_ok)) {
        plug_log.logf("Link stuck (wifi=%d mqtt=%d), rebuilding WiFi STA", wifi_ok ? 1 : 0, mqtt_ok ? 1 : 0);
        g_mqtt.disconnect();
        WiFi.disconnect(false);
        start_wifi_sta();
    }

    if (g_reconnect.should_watchdog_reboot(now_ms, mqtt_ok,
                                           plug_maint_ota_active(), ap_portal_active(),
                                           g_watchdog_reboots)) {
        network_save_rtc_and_reboot("watchdog");
        return;
    }

    plug_maint_tick(now_ms, mqtt_ok);
}

bool network_wifi_connected() {
    return WiFi.status() == WL_CONNECTED;
}

bool network_mqtt_connected() {
    return WiFi.status() == WL_CONNECTED && g_mqtt.connected();
}
