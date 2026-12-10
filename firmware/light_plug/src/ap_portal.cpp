#include "ap_portal.h"
#include "plug_log.h"
#include "plug_policy.h"
#include <DNSServer.h>
#include <ESP8266WebServer.h>
#include <ESP8266WiFi.h>
#include <Updater.h>

#ifndef AP_PASSWORD
#define AP_PASSWORD "dewyplug"
#endif
#ifndef DEWY_FW_VERSION
#define DEWY_FW_VERSION "dewy-plug-1.0.2"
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

struct PortalStrings {
    const char* html_lang;
    const char* title;
    const char* dev_info;
    const char* node_lbl;
    const char* fw_lbl;
    const char* reset_lbl;
    const char* pins_lbl;
    const char* net_title;
    const char* ssid_lbl;
    const char* pass_lbl;
    const char* pass_ph;
    const char* host_lbl;
    const char* port_lbl;
    const char* cid_lbl;
    const char* topic_lbl;
    const char* save_btn;
    const char* ota_title;
    const char* ota_btn;
    const char* exit_btn;
    const char* err_required;
    const char* err_fs;
    const char* msg_saved;
    const char* msg_rebooting;
    const char* msg_ota_ok;
    const char* msg_ota_fail;
};

static const PortalStrings kStrings[3] = {
    // En (default)
    {
        "en", "Dewy Plug Configuration", "Device Info", "Node", "Firmware", "Reset", "Pins",
        "Wi-Fi & MQTT", "Wi-Fi SSID", "Wi-Fi Password (leave blank to keep)", "Leave blank to keep",
        "MQTT Host", "MQTT Port", "Client ID", "Topic", "Save & Reboot",
        "Firmware Update (OTA)", "Upload & Flash (.bin)", "Exit & Reboot",
        "Required fields cannot be empty", "Failed to save to LittleFS",
        "Configuration saved. Rebooting...", "Exiting setup and rebooting...",
        "Firmware updated successfully. Rebooting...", "OTA failed: ",
    },
    // Zh
    {
        "zh-CN", "Dewy Plug 配置", "设备信息", "节点", "固件", "重启原因", "引脚",
        "Wi-Fi 与 MQTT", "Wi-Fi 名称 (SSID)", "Wi-Fi 密码（留空保持不变）", "留空不改",
        "MQTT 地址", "MQTT 端口", "Client ID", "主 Topic", "保存并重启",
        "固件更新 (OTA)", "上传并刷入固件 (.bin)", "退出并重启",
        "必填项不能为空", "写入 LittleFS 失败",
        "配置已保存，正在重启...", "正在退出配置并重启...",
        "固件刷入成功，正在重启...", "OTA 失败：",
    },
    // Ja
    {
        "ja", "Dewy Plug 設定", "デバイス情報", "ノード", "ファームウェア", "リセット理由", "ピン",
        "Wi-Fi・MQTT 設定", "Wi-Fi SSID", "Wi-Fi パスワード（空欄で維持）", "空欄のまま変更しない",
        "MQTT ホスト", "MQTT ポート", "クライアント ID", "トピック", "保存して再起動",
        "ファームウェア更新 (OTA)", "アップロードして書き込む (.bin)", "終了して再起動",
        "必須項目を入力してください", "LittleFS への保存に失敗しました",
        "設定を保存しました。再起動しています...", "設定を終了して再起動しています...",
        "ファームウェアを更新しました。再起動しています...", "OTA 失敗: ",
    },
};

static const PortalStrings& current_strings() {
    String q = g_server ? g_server->arg(F("lang")) : String();
    plug::PortalLang lang;
    if (q == F("zh")) lang = plug::PortalLang::Zh;
    else if (q == F("ja")) lang = plug::PortalLang::Ja;
    else if (q == F("en")) lang = plug::PortalLang::En;
    else {
        String hdr = g_server ? g_server->header(F("Accept-Language")) : String();
        lang = plug::detect_portal_lang(hdr.c_str());
    }
    return kStrings[static_cast<uint8_t>(lang)];
}

static String lang_query_suffix() {
    String q = g_server ? g_server->arg(F("lang")) : String();
    if (q == F("zh") || q == F("ja") || q == F("en")) {
        return String(F("?lang=")) + q;
    }
    return String();
}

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
    const PortalStrings& s = current_strings();
    String qs = lang_query_suffix();

    String page;
    page.reserve(2800);
    page += F("<!doctype html><html lang="); page += s.html_lang;
    page += F("><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><title>");
    page += s.title;
    page += F("</title><style>"
              "body{font-family:system-ui,-apple-system,sans-serif;max-width:440px;margin:18px auto;padding:0 14px;background:#f7f8fa;color:#1f2937}"
              ".top{display:flex;justify-content:space-between;align-items:center;margin-bottom:12px}"
              ".top h1{margin:0;font-size:19px}.langs a{font-size:12px;color:#4b5563;text-decoration:none;margin-left:8px}"
              ".c{background:#fff;border-radius:12px;padding:16px;margin-bottom:14px;box-shadow:0 1px 4px rgba(0,0,0,.08)}"
              "h2{margin:0 0 10px;font-size:16px}label{display:block;font-size:13px;margin:8px 0 4px;color:#4b5563}"
              "input{width:100%;box-sizing:border-box;padding:8px 10px;border:1px solid #d1d5db;border-radius:8px;font-size:14px}"
              "button{width:100%;margin-top:12px;padding:10px;border:0;border-radius:8px;background:#2563eb;color:#fff;font-size:14px;cursor:pointer}"
              ".sec{background:#6b7280}.meta{font-size:12px;color:#6b7280;line-height:1.65}"
              "</style></head><body>");

    page += F("<div class=top><h1>"); page += s.title;
    page += F("</h1><div class=langs><a href='/?lang=en'>EN</a><a href='/?lang=zh'>中文</a><a href='/?lang=ja'>日本語</a></div></div>");

    page += F("<div class=c><h2>"); page += s.dev_info; page += F("</h2><div class=meta>");
    page += s.node_lbl; page += F(": "); page += html_escape(DEWY_NODE_ID);
    page += F(" · "); page += s.fw_lbl; page += F(": "); page += html_escape(DEWY_FW_VERSION);
    page += F("<br>MAC: "); page += WiFi.macAddress();
    page += F(" · "); page += s.reset_lbl; page += F(": "); page += html_escape(ESP.getResetReason());
    page += F("<br>"); page += s.pins_lbl; page += F(": R="); page += String(g_cfg->pins.relay_pin);
    page += F(" B="); page += String(g_cfg->pins.blue_led_pin);
    page += F(" D="); page += String(g_cfg->pins.red_led_pin);
    page += F(" K="); page += String(g_cfg->pins.button_pin);
    page += F("</div></div>");

    page += F("<div class=c><h2>"); page += s.net_title;
    page += F("</h2><form method=POST action='/save"); page += qs; page += F("'>");
    page += F("<label>"); page += s.ssid_lbl; page += F("</label><input name=ssid required value=\"");
    page += html_escape(g_cfg->wifi_ssid);
    page += F("\"><label>"); page += s.pass_lbl; page += F("</label><input name=pass type=password placeholder=\"");
    page += s.pass_ph;
    page += F("\"><label>"); page += s.host_lbl; page += F("</label><input name=host required value=\"");
    page += html_escape(g_cfg->mqtt_host);
    page += F("\"><label>"); page += s.port_lbl; page += F("</label><input name=port type=number value=\"");
    page += String(g_cfg->mqtt_port);
    page += F("\"><label>"); page += s.cid_lbl; page += F("</label><input name=cid required value=\"");
    page += html_escape(g_cfg->client_id);
    page += F("\"><label>"); page += s.topic_lbl; page += F("</label><input name=topic required value=\"");
    page += html_escape(g_cfg->topic);
    page += F("\"><button type=submit>"); page += s.save_btn; page += F("</button></form></div>");

    page += F("<div class=c><h2>"); page += s.ota_title;
    page += F("</h2><form method=POST action='/update"); page += qs;
    page += F("' enctype=multipart/form-data><input type=file name=firmware accept=.bin required><button type=submit>");
    page += s.ota_btn; page += F("</button></form></div>");

    page += F("<div class=c><form method=POST action='/reboot"); page += qs;
    page += F("'><button class=sec type=submit>"); page += s.exit_btn;
    page += F("</button></form></div></body></html>");
    g_server->send(200, F("text/html; charset=utf-8"), page);
}

static void handle_save() {
    touch_activity();
    const PortalStrings& s = current_strings();
    String ssid = g_server->arg(F("ssid"));
    String pass = g_server->arg(F("pass"));
    String host = g_server->arg(F("host"));
    String port = g_server->arg(F("port"));
    String cid = g_server->arg(F("cid"));
    String topic = g_server->arg(F("topic"));

    ssid.trim(); host.trim(); cid.trim(); topic.trim();
    if (ssid.isEmpty() || host.isEmpty() || cid.isEmpty() || topic.isEmpty()) {
        g_server->send(400, F("text/plain; charset=utf-8"), s.err_required);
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
        g_server->send(500, F("text/plain; charset=utf-8"), s.err_fs);
        return;
    }
    plug_log.logf("AP saved config ssid=%s host=%s topic=%s", ssid.c_str(), host.c_str(), topic.c_str());
    g_server->send(200, F("text/html; charset=utf-8"), String(F("<h3>")) + s.msg_saved + F("</h3>"));
    schedule_reboot(800);
}

static void handle_reboot() {
    touch_activity();
    const PortalStrings& s = current_strings();
    g_server->send(200, F("text/html; charset=utf-8"), String(F("<h3>")) + s.msg_rebooting + F("</h3>"));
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
    const PortalStrings& s = current_strings();
    g_server->sendHeader(F("Connection"), F("close"));
    if (g_ota_ok) {
        g_server->send(200, F("text/html; charset=utf-8"), String(F("<h3>")) + s.msg_ota_ok + F("</h3>"));
        schedule_reboot(1200);
    } else {
        g_server->send(400, F("text/plain; charset=utf-8"), String(s.msg_ota_fail) + g_ota_err);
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
    WiFi.setSleepMode(WIFI_NONE_SLEEP);
    WiFi.setOutputPower(20.5f);
    char ap_name[32];
    snprintf(ap_name, sizeof(ap_name), "DewyPlug-%04X", static_cast<unsigned>(ESP.getChipId() & 0xFFFFu));
    const char* pass = strlen(AP_PASSWORD) >= 8 ? AP_PASSWORD : nullptr;
    WiFi.softAP(ap_name, pass);

    g_dns = new DNSServer();
    g_dns->start(53, "*", WiFi.softAPIP());

    g_server = new ESP8266WebServer(80);
    g_server->collectHeaders("Accept-Language");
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
