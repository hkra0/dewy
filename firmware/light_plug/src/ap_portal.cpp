#include "ap_portal.h"
#include "plug_log.h"
#include <DNSServer.h>
#include <ESP8266WebServer.h>
#include <ESP8266WiFi.h>
#include <Updater.h>

#ifndef AP_PASSWORD
#define AP_PASSWORD "dewyplug"
#endif
#ifndef DEWY_FW_VERSION
#define DEWY_FW_VERSION "dewy-plug-1.0.0"
#endif
#ifndef DEWY_NODE_ID
#define DEWY_NODE_ID "main"
#endif

static constexpr uint32_t kApIdleTimeoutMs = 10u * 60u * 1000u;  // 10 分钟无访问自动退回 STA

static ESP8266WebServer* g_server = nullptr;
static DNSServer* g_dns = nullptr;
static RuntimeConfig* g_cfg = nullptr;
static bool g_active = false;
static bool g_ota_busy = false;
static bool g_ota_ok = false;
static String g_ota_err;
static uint32_t g_last_activity_ms = 0;
static bool g_pending_reboot = false;
static uint32_t g_reboot_at_ms = 0;

static String html_escape(const String& s) {
    String out;
    out.reserve(s.length() + 8);
    for (size_t i = 0; i < s.length(); ++i) {
        char c = s[i];
        if (c == '&') out += F("&amp;");
        else if (c == '<') out += F("&lt;");
        else if (c == '>') out += F("&gt;");
        else if (c == '"') out += F("&quot;");
        else out += c;
    }
    return out;
}

static void touch_activity() {
    g_last_activity_ms = millis();
}

static void schedule_reboot(uint32_t delay_ms = 800) {
    g_pending_reboot = true;
    g_reboot_at_ms = millis() + delay_ms;
}

static void handle_root() {
    touch_activity();
    String page;
    page.reserve(2400);
    page += F("<!doctype html><html><head><meta charset=utf-8>"
              "<meta name=viewport content='width=device-width,initial-scale=1'>"
              "<title>Dewy Plug Setup</title><style>"
              "body{font-family:system-ui,sans-serif;max-width:440px;margin:20px auto;padding:0 14px;background:#f7f8fa;color:#1f2937}"
              ".c{background:#fff;border-radius:12px;padding:16px;margin-bottom:14px;box-shadow:0 1px 4px rgba(0,0,0,.08)}"
              "h2{margin:0 0 12px;font-size:17px}label{display:block;font-size:13px;margin:8px 0 4px;color:#4b5563}"
              "input{width:100%;box-sizing:border-box;padding:8px 10px;border:1px solid #d1d5db;border-radius:8px;font-size:14px}"
              "button{width:100%;margin-top:12px;padding:10px;border:0;border-radius:8px;background:#2563eb;color:#fff;font-size:14px;cursor:pointer}"
              ".sec{background:#6b7280}.meta{font-size:12px;color:#6b7280;line-height:1.6}"
              "</style></head><body>");

    page += F("<div class=c><h2>Dewy Plug 应急配网</h2><div class=meta>");
    page += F("节点: "); page += html_escape(DEWY_NODE_ID);
    page += F(" · 固件: "); page += html_escape(DEWY_FW_VERSION);
    page += F("<br>MAC: "); page += WiFi.macAddress();
    page += F(" · 重启原因: "); page += html_escape(ESP.getResetReason());
    page += F("<br>引脚 R="); page += String(g_cfg->pins.relay_pin);
    page += F(" B="); page += String(g_cfg->pins.blue_led_pin);
    page += F(" D="); page += String(g_cfg->pins.red_led_pin);
    page += F(" K="); page += String(g_cfg->pins.button_pin);
    page += F("</div></div>");

    page += F("<div class=c><h2>Wi-Fi 与 MQTT 设置</h2><form method=POST action=/save>");
    page += F("<label>Wi-Fi SSID</label><input name=ssid required value=\"");
    page += html_escape(g_cfg->wifi_ssid);
    page += F("\"><label>Wi-Fi 密码（留空保持不变）</label><input name=pass type=password placeholder='留空不改'>");
    page += F("<label>MQTT Host</label><input name=host required value=\"");
    page += html_escape(g_cfg->mqtt_host);
    page += F("\"><label>MQTT Port</label><input name=port type=number value=\"");
    page += String(g_cfg->mqtt_port);
    page += F("\"><label>Client ID</label><input name=cid required value=\"");
    page += html_escape(g_cfg->client_id);
    page += F("\"><label>主 Topic</label><input name=topic required value=\"");
    page += html_escape(g_cfg->topic);
    page += F("\"><button type=submit>保存并重启</button></form></div>");

    page += F("<div class=c><h2>应急本地固件更新 (OTA)</h2>"
              "<form method=POST action=/update enctype=multipart/form-data>"
              "<input type=file name=firmware accept=.bin required>"
              "<button type=submit>上传并刷入固件 (.bin)</button></form></div>");

    page += F("<div class=c><form method=POST action=/reboot>"
              "<button class=sec type=submit>退出热点并重启</button></form></div></body></html>");
    g_server->send(200, F("text/html; charset=utf-8"), page);
}

static void handle_save() {
    touch_activity();
    String ssid = g_server->arg(F("ssid"));
    String pass = g_server->arg(F("pass"));
    String host = g_server->arg(F("host"));
    String port = g_server->arg(F("port"));
    String cid = g_server->arg(F("cid"));
    String topic = g_server->arg(F("topic"));

    ssid.trim(); host.trim(); cid.trim(); topic.trim();
    if (ssid.isEmpty() || host.isEmpty() || cid.isEmpty() || topic.isEmpty()) {
        g_server->send(400, F("text/plain; charset=utf-8"), F("必填项不能为空"));
        return;
    }

    g_cfg->wifi_ssid = ssid;
    if (!pass.isEmpty()) g_cfg->wifi_pass = pass;
    g_cfg->mqtt_host = host;
    int p = port.toInt();
    if (p > 0 && p <= 65535) g_cfg->mqtt_port = static_cast<uint16_t>(p);
    g_cfg->client_id = cid;
    g_cfg->topic = topic;

    if (!storage_save_config(*g_cfg)) {
        g_server->send(500, F("text/plain; charset=utf-8"), F("写入 LittleFS 失败"));
        return;
    }
    plug_log.logf("AP saved config ssid=%s host=%s topic=%s", ssid.c_str(), host.c_str(), topic.c_str());
    g_server->send(200, F("text/html; charset=utf-8"), F("<h3>配置已保存，正在重启...</h3>"));
    schedule_reboot(800);
}

static void handle_reboot() {
    touch_activity();
    g_server->send(200, F("text/html; charset=utf-8"), F("<h3>正在退出热点并重启...</h3>"));
    schedule_reboot(500);
}

static void handle_ota_upload() {
    touch_activity();
    HTTPUpload& upload = g_server->upload();
    if (upload.status == UPLOAD_FILE_START) {
        g_ota_busy = true;
        g_ota_ok = false;
        g_ota_err = "";
        uint32_t max_space = (ESP.getFreeSketchSpace() - 0x1000u) & 0xFFFFF000u;
        if (!Update.begin(max_space, U_FLASH)) {
            g_ota_err = Update.getErrorString();
            g_ota_busy = false;
        }
    } else if (upload.status == UPLOAD_FILE_WRITE && g_ota_busy) {
        if (Update.write(upload.buf, upload.currentSize) != upload.currentSize) {
            g_ota_err = Update.getErrorString();
            g_ota_busy = false;
        }
    } else if (upload.status == UPLOAD_FILE_END && g_ota_busy) {
        if (Update.end(true)) {
            g_ota_ok = true;
        } else {
            g_ota_err = Update.getErrorString();
        }
        g_ota_busy = false;
    } else if (upload.status == UPLOAD_FILE_ABORTED) {
        Update.end();
        g_ota_busy = false;
        g_ota_err = F("aborted");
    }
    yield();
}

static void handle_ota_done() {
    touch_activity();
    if (g_ota_ok) {
        g_server->send(200, F("text/html; charset=utf-8"), F("<h3>固件刷入成功，正在重启...</h3>"));
        schedule_reboot(800);
    } else {
        g_server->send(400, F("text/plain; charset=utf-8"), String(F("OTA 失败: ")) + g_ota_err);
    }
}

void ap_portal_start(RuntimeConfig& cfg) {
    if (g_active) return;
    g_cfg = &cfg;
    g_active = true;
    g_pending_reboot = false;
    g_last_activity_ms = millis();

    WiFi.disconnect(false);
    WiFi.mode(WIFI_AP);
    char ap_name[32];
    snprintf(ap_name, sizeof(ap_name), "DewyPlug-%04X", static_cast<unsigned>(ESP.getChipId() & 0xFFFFu));
    const char* pass = strlen(AP_PASSWORD) >= 8 ? AP_PASSWORD : nullptr;
    WiFi.softAP(ap_name, pass);

    g_dns = new DNSServer();
    g_dns->start(53, "*", WiFi.softAPIP());

    g_server = new ESP8266WebServer(80);
    g_server->on(F("/"), HTTP_GET, handle_root);
    g_server->on(F("/save"), HTTP_POST, handle_save);
    g_server->on(F("/reboot"), HTTP_POST, handle_reboot);
    g_server->on(F("/update"), HTTP_POST, handle_ota_done, handle_ota_upload);
    g_server->onNotFound(handle_root);
    g_server->begin();

    plug_log.logf("AP portal started: %s (%s)", ap_name, WiFi.softAPIP().toString().c_str());
}

void ap_portal_loop(uint32_t now_ms) {
    if (!g_active) return;
    if (g_dns) g_dns->processNextRequest();
    if (g_server) g_server->handleClient();

    now_ms = millis();
    if (g_pending_reboot && static_cast<int32_t>(now_ms - g_reboot_at_ms) >= 0) {
        ESP.restart();
    }
    if (!g_ota_busy && plug::elapsed_since(now_ms, g_last_activity_ms) >= kApIdleTimeoutMs) {
        plug_log.logf("AP portal idle timeout, rebooting to STA");
        ESP.restart();
    }
}

bool ap_portal_active() {
    return g_active;
}

bool ap_portal_ota_in_progress() {
    return g_ota_busy;
}
