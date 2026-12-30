#include "plug_maint.h"
#include "hardware.h"
#include "plug_log.h"
#include <ArduinoJson.h>
#include <Updater.h>
#include <bearssl/bearssl_hash.h>
#include <bearssl/bearssl_hmac.h>
#include <cstring>

#ifndef DEWY_NODE_ID
#define DEWY_NODE_ID "main"
#endif
#ifndef DEWY_BOARD
#define DEWY_BOARD "esp12e"
#endif
#ifndef DEWY_BUILD_ID
#define DEWY_BUILD_ID "00000000000000000000000000000000"
#endif
#ifndef DEWY_MAINTENANCE_KEY
#define DEWY_MAINTENANCE_KEY ""
#endif
#ifndef DEWY_FW_VERSION
#define DEWY_FW_VERSION "dewy-plug-1.0.7"
#endif

// 嵌入 .bin Flash 的身份标记（放 PROGMEM 不占 RAM，且在 init 中通过
// pgm_read_byte 运行时读取，防止 GCC 常量折叠 strlen 导致标记被 --gc-sections 裁掉）。
extern const char kDewyPlugMarkers[] PROGMEM =
    "DEWY_PLUG_TARGET:" DEWY_NODE_ID ":" DEWY_BOARD "\0"
    "DEWY_PLUG_OTA:1\0"
    "DEWY_PLUG_BUILD:" DEWY_BUILD_ID "\0";

static RuntimeConfig* g_cfg = nullptr;
static PlugMqttPublishFn g_pub = nullptr;
static PlugSaveRebootFn g_reboot = nullptr;
static PlugPinsUpdatedFn g_pins_cb = nullptr;
static PlugTelemetryFn g_tel_fn = nullptr;
// 放静态存储而非 4KB ESP8266 cont 栈上，避免 OTA 写片 + BearSSL + JSON 叠加爆栈
static uint8_t g_ota_chunk_buf[800]{};

static char g_boot_id[17]{};
static uint32_t g_last_heartbeat_ms = 0;
static uint32_t g_last_meta_sync_ms = 0;
static bool g_meta_sync_config_next = false;
static uint32_t g_last_log_pop_ms = 0;
static uint8_t g_sync_stage = 0;  // 0=空闲, 1=待发身份, 2=待发配置, 3=待发遥测
static uint32_t g_sync_next_ms = 0;
static bool g_pending_config_sync = false;

// OTA 会话状态
static bool g_ota_active = false;
static String g_ota_session;
static uint32_t g_ota_size = 0;
static uint32_t g_ota_offset = 0;
static String g_ota_sha256;
static uint32_t g_ota_last_activity_ms = 0;
static br_sha256_context g_ota_sha_ctx{};

static bool g_pending_reboot = false;
static uint32_t g_reboot_at_ms = 0;
static const char* g_reboot_reason = "remote";

static void bytes_to_hex(const uint8_t* in, size_t len, char* out) {
    static const char kHex[] = "0123456789abcdef";
    for (size_t i = 0; i < len; ++i) {
        out[i * 2] = kHex[(in[i] >> 4) & 0x0Fu];
        out[i * 2 + 1] = kHex[in[i] & 0x0Fu];
    }
    out[len * 2] = '\0';
}

static void hmac_sha256_hex(const char* key, const char* body, size_t body_len, char out[65]) {
    br_hmac_key_context kc;
    br_hmac_context hc;
    br_hmac_key_init(&kc, &br_sha256_vtable, key, strlen(key));
    br_hmac_init(&hc, &kc, 0);
    br_hmac_update(&hc, body, body_len);
    uint8_t digest[32];
    br_hmac_out(&hc, digest);
    bytes_to_hex(digest, sizeof(digest), out);
}

static bool ct_equal(const char* a, const char* b) {
    size_t la = strlen(a);
    size_t lb = strlen(b);
    if (la != lb) return false;
    uint8_t diff = 0;
    for (size_t i = 0; i < la; ++i) {
        diff |= static_cast<uint8_t>(a[i] ^ b[i]);
    }
    return diff == 0;
}

static int b64_val(char c) {
    if (c >= 'A' && c <= 'Z') return c - 'A';
    if (c >= 'a' && c <= 'z') return c - 'a' + 26;
    if (c >= '0' && c <= '9') return c - '0' + 52;
    if (c == '+') return 62;
    if (c == '/') return 63;
    return -1;
}

static int base64_decode(const char* src, size_t src_len, uint8_t* dst, size_t dst_cap) {
    if (src_len % 4 != 0) return -1;
    size_t out = 0;
    for (size_t i = 0; i < src_len; i += 4) {
        int a = b64_val(src[i]);
        int b = b64_val(src[i + 1]);
        int c = src[i + 2] == '=' ? -2 : b64_val(src[i + 2]);
        int d = src[i + 3] == '=' ? -2 : b64_val(src[i + 3]);
        if (a < 0 || b < 0 || c == -1 || d == -1) return -1;
        if (out >= dst_cap) return -1;
        dst[out++] = static_cast<uint8_t>((a << 2) | (b >> 4));
        if (c != -2) {
            if (out >= dst_cap) return -1;
            dst[out++] = static_cast<uint8_t>(((b & 0x0F) << 4) | (c >> 2));
            if (d != -2) {
                if (out >= dst_cap) return -1;
                dst[out++] = static_cast<uint8_t>(((c & 0x03) << 6) | d);
            }
        } else if (d != -2) {
            return -1;
        }
    }
    return static_cast<int>(out);
}

static uint32_t max_ota_space() {
    uint32_t free_sp = ESP.getFreeSketchSpace();
    return free_sp > 0x1000u ? ((free_sp - 0x1000u) & 0xFFFFF000u) : 0u;
}

void plug_maint_abort_updater() {
    if (!Update.isRunning()) return;
    // ESP8266 Updater 无 abort()：写满最后字节（Update.isFinished()==true）后直接调用 Update.end()
    // 会通过校验并写入 eboot_command 提交被拒绝/中止的固件！
    // 注入 32 字符非十六进制 MD5 强制走 UPDATE_ERROR_MD5 -> _reset()，确保绝不触碰 eboot。
    Update.setMD5("!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!");
    Update.end(false);
}

static void abort_ota_local(const char* reason) {
    if (!g_ota_active) return;
    plug_maint_abort_updater();
    g_ota_active = false;
    g_ota_session = "";
    g_ota_size = 0;
    g_ota_offset = 0;
    g_ota_sha256 = "";
    plug_log.logf("OTA aborted: %s", reason);
}

void plug_maint_abort_ota(const char* reason) {
    abort_ota_local(reason ? reason : "aborted");
}

static bool send_signed_doc(const JsonDocument& doc) {
    if (!plug_maint_enabled() || !g_pub || !g_cfg) return false;
    String body;
    serializeJson(doc, body);

    char mac[65];
    hmac_sha256_hex(DEWY_MAINTENANCE_KEY, body.c_str(), body.length(), mac);

    JsonDocument env;
    env["body"] = body;
    env["mac"] = mac;
    String wire;
    serializeJson(env, wire);

    String topic = g_cfg->topic + "/plug/state";
    return g_pub(topic.c_str(), wire.c_str(), false);
}

static bool publish_ota_ack(const char* ack_op,
                            const char* session = nullptr,
                            int32_t offset = -1,
                            const char* err = nullptr) {
    if (!plug_maint_enabled() || !g_pub || !g_cfg) return false;
    JsonDocument doc;
    doc["boot"] = g_boot_id;
    if (ack_op) doc["ack"] = ack_op;
    if (session && session[0]) doc["session"] = session;
    if (offset >= 0) doc["offset"] = offset;
    if (err && err[0]) doc["error"] = err;
    return send_signed_doc(doc);
}

static bool publish_compact_report(const PlugTelemetry& tel, const char* log_line = nullptr) {
    if (!plug_maint_enabled() || !g_pub || !g_cfg) return false;
    JsonDocument doc;
    doc["boot"] = g_boot_id;
    doc["free_heap"] = ESP.getFreeHeap();
    doc["uptime"] = tel.uptime_s;
    doc["rssi"] = tel.rssi;
    doc["state"] = tel.relay_on ? "ON" : "OFF";
    doc["mode"] = tel.safe_mode ? "safe_mode" : (tel.autonomous_mode ? "autonomous" : "online");
    doc["time_valid"] = tel.time_valid;
    if (tel.time_valid) doc["epoch"] = tel.now_epoch;
    doc["dropped_logs"] = plug_log.dropped();
    if (log_line && log_line[0]) doc["log"] = log_line;
    return send_signed_doc(doc);
}

// 严格单 TCP MSS（< 536B）拆分报告：身份 / 配置 / GPIO，杜绝弱网多段大包超时重连循环
static bool publish_identity_report(const PlugTelemetry& tel,
                                    const char* ack_op = nullptr,
                                    const char* session = nullptr) {
    if (!plug_maint_enabled() || !g_pub || !g_cfg) return false;
    JsonDocument doc;
    doc["boot"] = g_boot_id;
    doc["target"] = DEWY_NODE_ID;
    doc["board"] = DEWY_BOARD;
    doc["build"] = DEWY_BUILD_ID;
    doc["fw"] = DEWY_FW_VERSION;
    doc["ota_protocol"] = "DEWY_PLUG_OTA:1";
    doc["ota_max"] = max_ota_space();
    doc["ip"] = tel.ip;
    doc["reset_reason"] = ESP.getResetReason();
    doc["watchdog_reboots"] = tel.watchdog_reboots;
    doc["crash_streak"] = tel.crash_streak;
    if (ack_op) doc["ack"] = ack_op;
    if (session && session[0]) doc["session"] = session;
    return send_signed_doc(doc);
}

static bool publish_config_report(const PlugTelemetry& tel,
                                  bool include_schedule = true,
                                  const char* ack_op = nullptr,
                                  const char* session = nullptr) {
    if (!plug_maint_enabled() || !g_pub || !g_cfg) return false;
    JsonDocument doc;
    doc["boot"] = g_boot_id;
    if (include_schedule) {
        JsonObject sc = doc["schedule"].to<JsonObject>();
        sc["valid"] = tel.schedule.valid;
        sc["enabled"] = tel.schedule.enabled;
        sc["on_min"] = tel.schedule.on_min;
        sc["off_min"] = tel.schedule.off_min;
        sc["tz_offset"] = tel.schedule.tz_offset;
        if (tel.schedule.photo_enabled) {
            sc["photo_en"] = true;
            sc["photo_on"] = tel.schedule.photo_on_min;
            sc["photo_off"] = tel.schedule.photo_off_min;
        }
    }
    JsonObject pins = doc["pins"].to<JsonObject>();
    pins["relay_pin"] = tel.pins.relay_pin;
    pins["relay_active_low"] = tel.pins.relay_active_low;
    pins["blue_led_pin"] = tel.pins.blue_led_pin;
    pins["blue_led_active_low"] = tel.pins.blue_led_active_low;
    pins["red_led_pin"] = tel.pins.red_led_pin;
    pins["red_led_active_low"] = tel.pins.red_led_active_low;
    pins["button_pin"] = tel.pins.button_pin;
    pins["button_active_low"] = tel.pins.button_active_low;
    if (ack_op) doc["ack"] = ack_op;
    if (session && session[0]) doc["session"] = session;
    return send_signed_doc(doc);
}

static bool publish_gpio_report(const char* ack_op = nullptr, const char* session = nullptr) {
    if (!plug_maint_enabled() || !g_pub || !g_cfg) return false;
    JsonDocument doc;
    doc["boot"] = g_boot_id;
    int8_t levels[plug::kSafePinCount];
    hardware_read_safe_pins(levels);
    JsonObject gpio = doc["gpio"].to<JsonObject>();
    for (size_t i = 0; i < plug::kSafePinCount; ++i) {
        char k[6];
        snprintf(k, sizeof(k), "%d", static_cast<int>(plug::kSafePins[i]));
        gpio[k] = levels[i];
    }
    if (ack_op) doc["ack"] = ack_op;
    if (session && session[0]) doc["session"] = session;
    return send_signed_doc(doc);
}

bool plug_maint_enabled() {
    return strlen(DEWY_MAINTENANCE_KEY) >= 32;
}

const char* plug_maint_build_id() {
    return DEWY_BUILD_ID;
}

const char* plug_maint_boot_id() {
    return g_boot_id;
}

bool plug_maint_ota_active() {
    return g_ota_active;
}

void plug_maint_init(RuntimeConfig& cfg,
                     PlugMqttPublishFn pub_fn,
                     PlugSaveRebootFn reboot_fn,
                     PlugPinsUpdatedFn pins_cb,
                     PlugTelemetryFn tel_fn) {
    g_cfg = &cfg;
    g_pub = pub_fn;
    g_reboot = reboot_fn;
    g_pins_cb = pins_cb;
    g_tel_fn = tel_fn;

    // 运行时读取 Flash 标记首字节，强制链接器将完整身份标记保留进最终 .bin
    volatile uint8_t keep = pgm_read_byte(kDewyPlugMarkers);
    (void)keep;

    uint8_t raw[8];
    for (size_t i = 0; i < sizeof(raw); ++i) {
        raw[i] = static_cast<uint8_t>(ESP.random() & 0xFFu);
    }
    bytes_to_hex(raw, sizeof(raw), g_boot_id);
}

void plug_maint_on_connected() {
    if (!plug_maint_enabled()) return;
    // 连上后按 400ms 错峰发三个单 MSS 小包（身份 → 配置 → 遥测），全程不触发多段大包
    uint32_t now = millis();
    g_last_heartbeat_ms = now;
    g_last_meta_sync_ms = now;
    g_last_log_pop_ms = now;
    g_sync_stage = 1;
    g_sync_next_ms = now + 400u;
}

void plug_maint_notify_schedule_changed() {
    g_pending_config_sync = true;
}

void plug_maint_handle_message(const uint8_t* payload, size_t length) {
    if (!plug_maint_enabled() || !payload || length == 0 || length > 2000 || !g_tel_fn) return;

    JsonDocument env;
    if (deserializeJson(env, payload, length)) return;
    const char* body = env["body"] | "";
    const char* mac = env["mac"] | "";
    if (!body[0] || strlen(mac) != 64) return;

    char expected[65];
    hmac_sha256_hex(DEWY_MAINTENANCE_KEY, body, strlen(body), expected);
    if (!ct_equal(expected, mac)) {
        plug_log.logf("Rejected unsigned/bad-HMAC plug command");
        return;
    }

    JsonDocument cmd;
    if (deserializeJson(cmd, body)) return;
    const char* op = cmd["op"] | "";
    const char* boot = cmd["boot"] | "";
    const char* session = cmd["session"] | "";

    if (strcmp(op, "ping") == 0) {
        publish_identity_report(g_tel_fn(millis()), "ping", session);
        g_sync_stage = 2;
        g_sync_next_ms = millis() + 300u;
        return;
    }

    // 所有写操作与 OTA 必须携带非空且匹配的当前 boot_id，防止旧指令或空 boot 重放
    if (!boot[0] || strcmp(boot, g_boot_id) != 0) {
        publish_ota_ack(op, session, -1, "boot_id_mismatch");
        return;
    }

    if (strcmp(op, "gpio_read") == 0) {
        publish_gpio_report("gpio_read", session);
        return;
    }

    if (strcmp(op, "gpio_pulse") == 0) {
        int8_t pin = cmd["pin"] | -1;
        bool high = cmd["high"] | true;
        uint32_t ms = cmd["ms"] | 2000u;
        if (!hardware_start_gpio_pulse(pin, high, ms, millis())) {
            publish_ota_ack("gpio_pulse", session, -1, "unsafe_pin");
            return;
        }
        plug_log.logf("GPIO pulse pin=%d high=%d ms=%lu", pin, high ? 1 : 0, static_cast<unsigned long>(ms));
        publish_gpio_report("gpio_pulse", session);
        return;
    }

    if (strcmp(op, "set_pins") == 0) {
        plug::PinConfig next = g_cfg->pins;
        if (cmd["relay_pin"].is<int>()) next.relay_pin = cmd["relay_pin"].as<int8_t>();
        if (cmd["relay_active_low"].is<bool>()) next.relay_active_low = cmd["relay_active_low"].as<bool>();
        if (cmd["blue_led_pin"].is<int>()) next.blue_led_pin = cmd["blue_led_pin"].as<int8_t>();
        if (cmd["blue_led_active_low"].is<bool>()) next.blue_led_active_low = cmd["blue_led_active_low"].as<bool>();
        if (cmd["red_led_pin"].is<int>()) next.red_led_pin = cmd["red_led_pin"].as<int8_t>();
        if (cmd["red_led_active_low"].is<bool>()) next.red_led_active_low = cmd["red_led_active_low"].as<bool>();
        if (cmd["button_pin"].is<int>()) next.button_pin = cmd["button_pin"].as<int8_t>();
        if (cmd["button_active_low"].is<bool>()) next.button_active_low = cmd["button_active_low"].as<bool>();

        if (!next.valid()) {
            publish_ota_ack("set_pins", session, -1, "unsafe_pin");
            return;
        }
        g_cfg->pins = next;
        if (!storage_save_config(*g_cfg)) {
            publish_ota_ack("set_pins", session, -1, "save_failed");
            return;
        }
        if (g_pins_cb) g_pins_cb();
        plug_log.logf("Saved pins R=%d B=%d D=%d K=%d",
                      next.relay_pin, next.blue_led_pin, next.red_led_pin, next.button_pin);
        PlugTelemetry updated = g_tel_fn(millis());
        updated.pins = next;
        publish_config_report(updated, false, "set_pins", session);
        return;
    }

    if (strcmp(op, "reboot") == 0) {
        plug_log.logf("Remote reboot requested");
        publish_ota_ack("reboot", session);
        g_pending_reboot = true;
        g_reboot_reason = "remote";
        g_reboot_at_ms = millis() + 300u;
        return;
    }

    if (strcmp(op, "abort") == 0) {
        if (g_ota_active && session[0] && g_ota_session != session) {
            publish_ota_ack("abort", session, -1, "session_mismatch");
            return;
        }
        abort_ota_local("remote_abort");
        publish_ota_ack("abort", session, 0);
        return;
    }

    if (strcmp(op, "begin") == 0) {
        const char* target = cmd["target"] | "";
        const char* board = cmd["board"] | "";
        const char* md5 = cmd["md5"] | "";
        const char* sha256 = cmd["sha256"] | "";
        uint32_t size = cmd["size"] | 0u;

        if (g_ota_active && g_ota_session == session && g_ota_offset == 0 && g_ota_size == size) {
            publish_ota_ack("begin", session, 0);
            return;
        }
        if (strcmp(target, DEWY_NODE_ID) != 0 || strcmp(board, DEWY_BOARD) != 0) {
            publish_ota_ack("begin", session, 0, "target_mismatch");
            return;
        }
        if (size < 256 || size > max_ota_space() || strlen(md5) != 32 || strlen(sha256) != 64) {
            publish_ota_ack("begin", session, 0, "invalid_begin_params");
            return;
        }
        if (g_ota_active) abort_ota_local("superseded");

        if (!Update.begin(size, U_FLASH)) {
            publish_ota_ack("begin", session, 0, "update_begin_failed");
            return;
        }
        if (!Update.setMD5(md5)) {
            Update.end();
            publish_ota_ack("begin", session, 0, "update_md5_failed");
            return;
        }
        br_sha256_init(&g_ota_sha_ctx);
        g_ota_active = true;
        g_ota_session = session;
        g_ota_size = size;
        g_ota_offset = 0;
        g_ota_sha256 = sha256;
        g_ota_last_activity_ms = millis();
        plug_log.logf("OTA begin size=%lu", static_cast<unsigned long>(size));
        publish_ota_ack("begin", session, 0);
        return;
    }

    if (strcmp(op, "chunk") == 0) {
        if (!g_ota_active || g_ota_session != session) {
            publish_ota_ack("chunk", session, -1, "no_active_session");
            return;
        }
        if (!cmd["offset"].is<uint32_t>()) {
            publish_ota_ack("chunk", session, static_cast<int32_t>(g_ota_offset), "missing_offset");
            return;
        }
        uint32_t offset = cmd["offset"].as<uint32_t>();
        const char* b64 = cmd["data"] | "";
        int decoded = base64_decode(b64, strlen(b64), g_ota_chunk_buf, sizeof(g_ota_chunk_buf));
        if (decoded <= 0) {
            publish_ota_ack("chunk", session, static_cast<int32_t>(g_ota_offset), "bad_base64");
            return;
        }
        g_ota_last_activity_ms = millis();

        // 幂等重发保护：若刚好重发了上一块，直接 ACK 不重复写
        if (offset < g_ota_offset && offset + static_cast<uint32_t>(decoded) == g_ota_offset) {
            publish_ota_ack("chunk", session, static_cast<int32_t>(g_ota_offset));
            return;
        }
        if (offset != g_ota_offset || g_ota_offset + static_cast<uint32_t>(decoded) > g_ota_size) {
            publish_ota_ack("chunk", session, static_cast<int32_t>(g_ota_offset), "offset_mismatch");
            return;
        }
        if (Update.write(g_ota_chunk_buf, static_cast<size_t>(decoded)) != static_cast<size_t>(decoded)) {
            abort_ota_local("flash_write_failed");
            publish_ota_ack("chunk", session, -1, "flash_write_failed");
            return;
        }
        br_sha256_update(&g_ota_sha_ctx, g_ota_chunk_buf, static_cast<size_t>(decoded));
        g_ota_offset += static_cast<uint32_t>(decoded);
        publish_ota_ack("chunk", session, static_cast<int32_t>(g_ota_offset));
        return;
    }

    if (strcmp(op, "end") == 0) {
        if (!g_ota_active || g_ota_session != session) {
            publish_ota_ack("end", session, -1, "no_active_session");
            return;
        }
        if (g_ota_offset != g_ota_size) {
            abort_ota_local("incomplete_image");
            publish_ota_ack("end", session, -1, "incomplete_image");
            return;
        }
        uint8_t digest[32];
        br_sha256_out(&g_ota_sha_ctx, digest);
        char actual_sha[65];
        bytes_to_hex(digest, sizeof(digest), actual_sha);
        if (!ct_equal(actual_sha, g_ota_sha256.c_str())) {
            abort_ota_local("sha256_mismatch");
            publish_ota_ack("end", session, -1, "sha256_mismatch");
            return;
        }
        if (!Update.end(true)) {
            abort_ota_local("update_end_failed");
            publish_ota_ack("end", session, -1, "update_end_failed");
            return;
        }
        g_ota_active = false;
        plug_log.logf("OTA verified & committed (%lu bytes), rebooting",
                      static_cast<unsigned long>(g_ota_size));
        publish_ota_ack("end", session, static_cast<int32_t>(g_ota_offset));
        g_pending_reboot = true;
        g_reboot_reason = "ota";
        g_reboot_at_ms = millis() + 350u;
        return;
    }
}

void plug_maint_tick(uint32_t now_ms, bool mqtt_connected) {
    // 总是取最新 millis()，防止同轮内前面回调耗时推进了时间戳导致下溢
    now_ms = millis();
    if (g_pending_reboot && static_cast<int32_t>(now_ms - g_reboot_at_ms) >= 0) {
        g_pending_reboot = false;
        if (g_reboot) g_reboot(g_reboot_reason);
        else ESP.restart();
        return;
    }

    if (g_ota_active && plug::elapsed_since(now_ms, g_ota_last_activity_ms) >= 60000u) {
        abort_ota_local("idle_timeout");
    }

    if (!plug_maint_enabled() || !mqtt_connected || !g_tel_fn) return;
    if (hardware_button_busy(now_ms)) return;

    // OTA 期间不额外发送同步、日志与心跳，把全部空口留给分片与 185B 精简 ACK
    if (g_ota_active) return;

    // 连上 / ping 后交错发送单 MSS 同步包（每包 < 480B，间隔 400ms）
    if (g_sync_stage > 0) {
        if (static_cast<int32_t>(now_ms - g_sync_next_ms) >= 0) {
            uint8_t stage = g_sync_stage;
            g_last_heartbeat_ms = millis();
            g_last_log_pop_ms = g_last_heartbeat_ms;
            PlugTelemetry tel = g_tel_fn(g_last_heartbeat_ms);
            if (stage == 1) {
                g_sync_stage = 2;
                g_sync_next_ms = g_last_heartbeat_ms + 400u;
                publish_identity_report(tel);
            } else if (stage == 2) {
                g_sync_stage = 3;
                g_sync_next_ms = g_last_heartbeat_ms + 400u;
                g_pending_config_sync = false;
                publish_config_report(tel);
            } else {
                g_sync_stage = 0;
                publish_compact_report(tel);
            }
        }
        return;
    }

    if (g_pending_config_sync) {
        g_pending_config_sync = false;
        g_last_heartbeat_ms = millis();
        publish_config_report(g_tel_fn(g_last_heartbeat_ms));
        return;
    }

    // 优先把积压的日志行逐行推出（精简包 ~285B 单 MSS，每 250ms 最多 1 行）
    if (plug::elapsed_since(now_ms, g_last_log_pop_ms) >= 250u) {
        char line[PlugLog::kLineLen];
        if (plug_log.pop(line, sizeof(line))) {
            g_last_log_pop_ms = millis();
            g_last_heartbeat_ms = g_last_log_pop_ms;
            publish_compact_report(g_tel_fn(g_last_log_pop_ms), line);
            return;
        }
    }

    // 每 10 秒发一次单 MSS 精简心跳；每 60 秒轮流补发身份/配置单 MSS 包，供服务端重启后自愈
    if (plug::elapsed_since(now_ms, g_last_heartbeat_ms) >= 10000u) {
        g_last_heartbeat_ms = millis();
        PlugTelemetry tel = g_tel_fn(g_last_heartbeat_ms);
        if (plug::elapsed_since(now_ms, g_last_meta_sync_ms) >= 60000u) {
            g_last_meta_sync_ms = g_last_heartbeat_ms;
            if (g_meta_sync_config_next) {
                g_meta_sync_config_next = false;
                publish_config_report(tel);
            } else {
                g_meta_sync_config_next = true;
                publish_identity_report(tel);
            }
        } else {
            publish_compact_report(tel);
        }
    }
}
