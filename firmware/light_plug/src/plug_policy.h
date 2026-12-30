#pragma once

#include <cstddef>
#include <cstdint>
#include <cstdlib>
#include <cstring>

namespace plug {

constexpr uint32_t kOfflineTakeoverMs = 180u * 1000u;     // 断连 3 分钟后离线自治接管
constexpr uint32_t kWifiResetDisconnectedMs = 45u * 1000u; // Wi-Fi 断开 45s 主动重建
constexpr uint32_t kWifiResetMqttStuckMs = 120u * 1000u;   // Wi-Fi 假连但 MQTT 120s 不通重建
constexpr uint32_t kWifiResetCooldownMs = 60u * 1000u;
constexpr uint32_t kWatchdogRebootBaseMs = 300u * 1000u;   // 连续失联 5 分钟软重启
constexpr uint32_t kWatchdogRebootSlowMs = 600u * 1000u;   // 连续重启 >=3 次后放宽到 10 分钟
constexpr uint8_t kWatchdogSlowThreshold = 3;
constexpr uint8_t kBootLoopThreshold = 3;                  // 开机 15s 内连续异常复位 3 次进安全模式
constexpr uint32_t kBootStableMs = 15u * 1000u;
constexpr uint32_t kMinBackoffMs = 1000u;
constexpr uint32_t kMaxBackoffMs = 30000u;
constexpr uint32_t kPulseMinSec = 1u;
constexpr uint32_t kPulseMaxSec = 30u;
constexpr uint32_t kReconnectSyncGuardMs = 1500u;          // 离线按键重连后忽略旧 retained 指令的保护窗口
constexpr uint32_t kRtcMagic = 0x44455759u;                // "DEWY"
constexpr uint16_t kRtcVersion = 1u;
constexpr uint32_t kRtcFlagButtonUnsynced = 1u;
constexpr uint32_t kRtcFlagPhotoAutoActive = 2u;
constexpr uint32_t kRtcFlagPhotoRestoreOn = 4u;

// 仅开放 ESP-12F 安全可用引脚：严格排除 Flash (6..11) 与串口 (1, 3)。
constexpr int8_t kSafePins[] = {0, 2, 4, 5, 12, 13, 14, 15, 16};
constexpr size_t kSafePinCount = sizeof(kSafePins) / sizeof(kSafePins[0]);

inline bool is_safe_pin(int8_t pin) {
    for (size_t i = 0; i < kSafePinCount; ++i) {
        if (kSafePins[i] == pin) return true;
    }
    return false;
}

inline bool is_valid_optional_pin(int8_t pin) {
    return pin == -1 || is_safe_pin(pin);
}

enum class PortalLang : uint8_t {
    En = 0,
    Zh = 1,
    Ja = 2,
};

// 根据浏览器 Accept-Language 头部选定首选语言：默认英语，支持中文 (zh) 与日语 (ja)。
inline PortalLang detect_portal_lang(const char* accept_lang) {
    if (!accept_lang || !accept_lang[0]) return PortalLang::En;
    const char* p = accept_lang;
    while (*p) {
        while (*p == ' ' || *p == ',' || *p == '\t') ++p;
        if (!*p) break;
        const char* start = p;
        while (*p && *p != ',' && *p != ';') ++p;
        size_t len = static_cast<size_t>(p - start);
        if (len >= 2) {
            char c0 = start[0] >= 'A' && start[0] <= 'Z' ? static_cast<char>(start[0] + 32) : start[0];
            char c1 = start[1] >= 'A' && start[1] <= 'Z' ? static_cast<char>(start[1] + 32) : start[1];
            bool sep = (len == 2) || start[2] == '-' || start[2] == '_' || start[2] == ' ';
            if (sep) {
                if (c0 == 'z' && c1 == 'h') return PortalLang::Zh;
                if (c0 == 'j' && c1 == 'a') return PortalLang::Ja;
                if (c0 == 'e' && c1 == 'n') return PortalLang::En;
            }
        }
        while (*p && *p != ',') ++p;
    }
    return PortalLang::En;
}

// 安全的毫秒时间差：既兼容 49.7 天 uint32_t 回绕（不因 24.85 天 int32 符号翻转归零），
// 又防止同帧内回调推进 millis() 导致 now_ms < since_ms（回退 <= 60s）时无符号减法下溢。
inline uint32_t elapsed_since(uint32_t now_ms, uint32_t since_ms) {
    uint32_t back = since_ms - now_ms;
    if (back != 0u && back <= 60000u) return 0u;
    return now_ms - since_ms;
}

struct PinConfig {
    int8_t relay_pin = 4;
    bool relay_active_low = false;
    int8_t blue_led_pin = 13;
    bool blue_led_active_low = false;
    int8_t red_led_pin = -1;
    bool red_led_active_low = false;
    int8_t button_pin = 12;
    bool button_active_low = true;

    bool valid() const {
        if (!is_valid_optional_pin(relay_pin) ||
            !is_valid_optional_pin(blue_led_pin) ||
            !is_valid_optional_pin(red_led_pin) ||
            !is_valid_optional_pin(button_pin)) {
            return false;
        }
        // 允许 red_led_pin 与 relay_pin 共用（部分插座硬件将红灯并联在继电器脚上），
        // 但禁止其它任何两个已启用引脚冲突，避免把输出脚配置成按键输入或短路。
        auto conflict = [](int8_t a, int8_t b) { return a >= 0 && a == b; };
        if (conflict(relay_pin, blue_led_pin) ||
            conflict(relay_pin, button_pin) ||
            conflict(blue_led_pin, red_led_pin) ||
            conflict(blue_led_pin, button_pin) ||
            conflict(red_led_pin, button_pin)) {
            return false;
        }
        return true;
    }
};

struct ScheduleConfig {
    bool valid = false;
    bool enabled = true;
    uint16_t on_min = 450;   // 07:30
    uint16_t off_min = 1290; // 21:30
    int32_t tz_offset = 28800;
    bool photo_enabled = false;
    uint16_t photo_on_min = 716;  // 11:56
    uint16_t photo_off_min = 724; // 12:04

    bool has_autonomous_task() const {
        return valid && (enabled || photo_enabled);
    }

    bool equals_persistent(const ScheduleConfig& o) const {
        return valid == o.valid &&
               enabled == o.enabled &&
               on_min == o.on_min &&
               off_min == o.off_min &&
               tz_offset == o.tz_offset &&
               photo_enabled == o.photo_enabled &&
               (!photo_enabled || (photo_on_min == o.photo_on_min && photo_off_min == o.photo_off_min));
    }
};

struct ManualOverride {
    bool active = false;
    bool desired_on = false;
    int64_t until_epoch = 0;
};

enum class LedPattern : uint8_t {
    SolidOn = 0,       // Wi-Fi + MQTT 在线
    FastBlink = 1,     // 正在连接 / 重连（~200ms 周期）
    SlowBlink = 2,     // 未连接 / 离线自治（~1500ms 周期）
    DoubleBlink = 3,   // 配网 AP 热点（闪两下停顿）
};

// 按毫秒时间计算蓝灯当前亮灭（用于主循环非阻塞渲染）
inline bool led_pattern_lit(LedPattern pattern, uint32_t now_ms) {
    switch (pattern) {
        case LedPattern::SolidOn:
            return true;
        case LedPattern::FastBlink:
            return (now_ms % 240u) < 120u;
        case LedPattern::SlowBlink:
            return (now_ms % 1500u) < 750u;
        case LedPattern::DoubleBlink: {
            uint32_t phase = now_ms % 1500u;
            return (phase < 150u) || (phase >= 300u && phase < 450u);
        }
    }
    return false;
}

inline uint32_t crc32_compute(const uint8_t* data, size_t len) {
    uint32_t crc = 0xFFFFFFFFu;
    for (size_t i = 0; i < len; ++i) {
        crc ^= data[i];
        for (int b = 0; b < 8; ++b) {
            crc = (crc >> 1) ^ (0xEDB88320u & (0u - (crc & 1u)));
        }
    }
    return ~crc;
}

// 跨软重启保留在 ESP8266 RTC User Memory 中的快照（零 Flash 磨损）
// 字段按自然对齐排布，总长严格 40 字节（10 个 32-bit 块，在 32 位 ESP8266 与 64 位主机一致，无隐式填充）。
struct RtcSnapshot {
    uint32_t magic = kRtcMagic;
    uint16_t version = kRtcVersion;
    uint8_t relay_on = 0;
    uint8_t time_valid = 0;
    uint8_t manual_active = 0;
    uint8_t manual_desired = 0;
    uint8_t crash_streak = 0;
    uint8_t watchdog_reboots = 0;
    uint32_t flags = 0;
    int64_t saved_epoch = 0;
    int64_t manual_until = 0;
    uint32_t crc32 = 0;
    uint32_t pad = 0;

    void finalize() {
        magic = kRtcMagic;
        version = kRtcVersion;
        pad = 0;
        crc32 = crc32_compute(reinterpret_cast<const uint8_t*>(this),
                              offsetof(RtcSnapshot, crc32));
    }

    bool verify() const {
        if (magic != kRtcMagic || version != kRtcVersion) return false;
        uint32_t expected = crc32_compute(reinterpret_cast<const uint8_t*>(this),
                                          offsetof(RtcSnapshot, crc32));
        return expected == crc32;
    }
};

inline uint16_t local_minute_of_day(int64_t epoch_utc, int32_t tz_offset) {
    int64_t local_sec = epoch_utc + static_cast<int64_t>(tz_offset);
    int64_t sec_in_day = local_sec % 86400;
    if (sec_in_day < 0) sec_in_day += 86400;
    return static_cast<uint16_t>(sec_in_day / 60);
}

inline bool is_in_light_window(uint16_t cur_min, uint16_t on_min, uint16_t off_min) {
    if (on_min == off_min) return false;
    if (on_min < off_min) {
        return cur_min >= on_min && cur_min < off_min;
    }
    return cur_min >= on_min || cur_min < off_min;
}

// 与 Python core/logic/light.py::compute_next_boundary 语义一致
inline int64_t compute_next_boundary_epoch(int64_t now_epoch, int32_t tz_offset,
                                           uint16_t on_min, uint16_t off_min) {
    int64_t local_sec = now_epoch + static_cast<int64_t>(tz_offset);
    int64_t sec_in_day = local_sec % 86400;
    if (sec_in_day < 0) sec_in_day += 86400;
    int64_t day_start_utc = now_epoch - sec_in_day;
    uint16_t cur_min = static_cast<uint16_t>(sec_in_day / 60);

    uint16_t b0 = on_min < off_min ? on_min : off_min;
    uint16_t b1 = on_min < off_min ? off_min : on_min;
    if (b0 > cur_min) return day_start_utc + static_cast<int64_t>(b0) * 60;
    if (b1 > cur_min) return day_start_utc + static_cast<int64_t>(b1) * 60;
    return day_start_utc + 86400 + static_cast<int64_t>(b0) * 60;
}

class SoftClock {
public:
    void sync(int64_t epoch_utc, uint32_t now_ms) {
        if (epoch_utc < 1700000000LL) return;
        base_epoch_ = epoch_utc;
        base_ms_ = now_ms;
        valid_ = true;
    }

    bool valid() const { return valid_; }

    int64_t now_epoch(uint32_t now_ms) {
        if (!valid_) return 0;
        uint32_t elapsed_ms = elapsed_since(now_ms, base_ms_);
        if (elapsed_ms >= 1000u) {
            uint32_t elapsed_sec = elapsed_ms / 1000u;
            base_epoch_ += static_cast<int64_t>(elapsed_sec);
            base_ms_ += elapsed_sec * 1000u;
        }
        return base_epoch_;
    }

private:
    bool valid_ = false;
    int64_t base_epoch_ = 0;
    uint32_t base_ms_ = 0;
};

enum class CommandAction : uint8_t {
    Ignored = 0,
    SetOn = 1,
    SetOff = 2,
    Query = 3,
    Pulse = 4,
};

struct CommandResult {
    CommandAction action = CommandAction::Ignored;
    bool relay_changed = false;
    bool should_report = false;
    uint32_t pulse_sec = 0;
};

class PlugController {
public:
    SoftClock clock;
    ScheduleConfig schedule;
    ManualOverride manual;

    bool relay_on() const { return relay_on_; }
    bool autonomous_mode() const { return autonomous_mode_; }
    bool pulse_active() const { return pulse_active_; }
    bool photo_auto_active() const { return photo_auto_active_; }
    bool button_override_unsynced() const { return button_override_unsynced_; }

    void mark_button_synced() {
        button_override_unsynced_ = false;
        reconnect_sync_active_ = false;
    }

    void begin_reconnect_sync(uint32_t now_ms) {
        mqtt_connect_epoch_guard_ = true;
        mqtt_connect_ms_ = now_ms;
        if (manual.active && clock.valid() && clock.now_epoch(now_ms) >= manual.until_epoch) {
            manual.active = false;
            manual.until_epoch = 0;
            button_override_unsynced_ = false;
            reconnect_sync_active_ = false;
            return;
        }
        if (button_override_unsynced_) {
            reconnect_sync_active_ = true;
            reconnect_sync_start_ms_ = now_ms;
        }
    }

    void restore_from_rtc(const RtcSnapshot& snap, uint32_t now_ms, int64_t boot_drift_sec = 1) {
        relay_on_ = snap.relay_on != 0;
        if (snap.time_valid && snap.saved_epoch >= 1700000000LL) {
            clock.sync(snap.saved_epoch + boot_drift_sec, now_ms);
        }
        if (snap.manual_active) {
            manual.active = true;
            manual.desired_on = snap.manual_desired != 0;
            manual.until_epoch = snap.manual_until;
        }
        if (snap.flags & kRtcFlagButtonUnsynced) {
            button_override_unsynced_ = true;
            button_epoch_ = snap.time_valid ? snap.saved_epoch : 0;
        }
        if (snap.flags & kRtcFlagPhotoAutoActive) {
            photo_auto_active_ = true;
            photo_auto_restore_on_ = (snap.flags & kRtcFlagPhotoRestoreOn) != 0;
        }
    }

    RtcSnapshot capture_rtc(uint32_t now_ms, uint8_t crash_streak, uint8_t watchdog_reboots) {
        RtcSnapshot snap{};
        snap.relay_on = relay_on_ ? 1 : 0;
        snap.time_valid = clock.valid() ? 1 : 0;
        snap.saved_epoch = clock.valid() ? clock.now_epoch(now_ms) : 0;
        snap.manual_active = manual.active ? 1 : 0;
        snap.manual_desired = manual.desired_on ? 1 : 0;
        snap.manual_until = manual.until_epoch;
        snap.crash_streak = crash_streak;
        snap.watchdog_reboots = watchdog_reboots;
        snap.flags = (button_override_unsynced_ ? kRtcFlagButtonUnsynced : 0u) |
                     (photo_auto_active_ ? kRtcFlagPhotoAutoActive : 0u) |
                     (photo_auto_restore_on_ ? kRtcFlagPhotoRestoreOn : 0u);
        snap.finalize();
        return snap;
    }

    CommandResult handle_command(const char* cmd, uint32_t now_ms) {
        CommandResult res{};
        if (!cmd || !cmd[0]) return res;

        if (std::strcmp(cmd, "a1") == 0) {
            if (reconnect_guard_active(now_ms)) {
                if (!relay_on_) return res;  // 忽略重连瞬间 broker 下发的旧 retained 指令
                mark_button_synced();
            }
            res.action = CommandAction::SetOn;
            res.should_report = true;
            pulse_active_ = false;
            photo_auto_active_ = false;
            photo_auto_restore_on_ = false;
            if (!relay_on_) {
                relay_on_ = true;
                res.relay_changed = true;
            }
            return res;
        }
        if (std::strcmp(cmd, "b1") == 0) {
            if (reconnect_guard_active(now_ms)) {
                if (relay_on_) return res;   // 忽略重连瞬间 broker 下发的旧 retained 指令
                mark_button_synced();
            }
            res.action = CommandAction::SetOff;
            res.should_report = true;
            pulse_active_ = false;
            photo_auto_active_ = false;
            photo_auto_restore_on_ = false;
            if (relay_on_) {
                relay_on_ = false;
                res.relay_changed = true;
            }
            return res;
        }
        if (std::strcmp(cmd, "q1") == 0) {
            res.action = CommandAction::Query;
            res.should_report = true;
            return res;
        }
        if (std::strncmp(cmd, "c1=", 3) == 0) {
            char* endp = nullptr;
            long val = std::strtol(cmd + 3, &endp, 10);
            if (endp == cmd + 3 || *endp != '\0' || val <= 0) {
                return res;
            }
            uint32_t sec = static_cast<uint32_t>(val);
            if (sec < kPulseMinSec) sec = kPulseMinSec;
            if (sec > kPulseMaxSec) sec = kPulseMaxSec;
            res.action = CommandAction::Pulse;
            res.pulse_sec = sec;
            res.should_report = true;
            // 若灯原本就亮着，拍照补光结束后保持原状，不误灭；
            // 若刚因离线拍照窗口临时点亮，脉冲结束后应恢复到临时点亮前的原态。
            if (!pulse_active_) {
                pulse_restore_on_ = photo_auto_active_ ? photo_auto_restore_on_ : relay_on_;
            }
            photo_auto_active_ = false;
            photo_auto_restore_on_ = false;
            pulse_active_ = true;
            pulse_end_ms_ = now_ms + sec * 1000u;
            if (!relay_on_) {
                relay_on_ = true;
                res.relay_changed = true;
            }
            return res;
        }
        return res;
    }

    // 处理来自树莓派的 <topic>/schedule；返回持久化字段是否变更（决定是否写 LittleFS）
    bool apply_schedule(const ScheduleConfig& incoming, int64_t epoch_utc,
                        int64_t manual_until, bool manual_desired, uint32_t now_ms) {
        bool guard = reconnect_guard_active(now_ms);
        bool connect_guard = false;
        if (mqtt_connect_epoch_guard_) {
            if (elapsed_since(now_ms, mqtt_connect_ms_) < kReconnectSyncGuardMs) {
                connect_guard = true;
            } else {
                mqtt_connect_epoch_guard_ = false;
            }
        }
        if (epoch_utc >= 1700000000LL) {
            bool allow_clock_sync = true;
            if (guard && clock.valid() && button_epoch_ > 0 && epoch_utc < button_epoch_) {
                allow_clock_sync = false;
            }
            // 刚订阅时 broker 推送的 retained schedule 可能滞后数分钟；
            // 已有有效 RTC/NTP 时钟时绝不用更旧的 epoch 将时钟倒拨。
            if (allow_clock_sync && connect_guard && clock.valid() && epoch_utc < clock.now_epoch(now_ms)) {
                allow_clock_sync = false;
            }
            if (allow_clock_sync) {
                clock.sync(epoch_utc, now_ms);
            }
        }
        if (guard) {
            // 离线按键重连保护窗口内：仅采纳确认了本次按键状态的日程，防止旧 retained 日程清掉本地覆盖
            if (manual_until > 0 && manual_desired == relay_on_) {
                manual.active = true;
                manual.until_epoch = manual_until;
                manual.desired_on = manual_desired;
                mark_button_synced();
            }
        } else if (manual_until > 0) {
            manual.active = true;
            manual.until_epoch = manual_until;
            manual.desired_on = manual_desired;
        } else {
            manual.active = false;
            manual.until_epoch = 0;
        }
        bool changed = !schedule.equals_persistent(incoming);
        if (changed) {
            schedule = incoming;
        }
        return changed;
    }

    // 物理按键短按：立刻翻转继电器；无论在线或离线，有有效日程与时钟时均进入本地手动覆盖至下一边界
    bool handle_button_toggle(uint32_t now_ms, bool mqtt_connected) {
        (void)mqtt_connected;
        bool was_photo_auto = photo_auto_active_;
        pulse_active_ = false;
        photo_auto_active_ = false;
        photo_auto_restore_on_ = false;
        relay_on_ = !relay_on_;
        // 若用户在离线拍照补光窗内手动按键关灯，本次窗口内不再自动拉回亮灯
        if (was_photo_auto && !relay_on_) {
            photo_button_muted_ = true;
        } else if (relay_on_) {
            photo_button_muted_ = false;
        }
        button_override_unsynced_ = true;
        reconnect_sync_active_ = false;
        button_epoch_ = clock.valid() ? clock.now_epoch(now_ms) : 0;
        if (schedule.valid && schedule.enabled && clock.valid()) {
            manual.active = true;
            manual.desired_on = relay_on_;
            manual.until_epoch = compute_next_boundary_epoch(
                button_epoch_, schedule.tz_offset, schedule.on_min, schedule.off_min);
        }
        return true;
    }

    // 主循环周期推进：处理脉冲到期与离线自治切换；返回继电器状态是否发生变化
    bool tick(uint32_t now_ms, bool mqtt_connected) {
        bool changed = false;

        if (pulse_active_ && static_cast<int32_t>(now_ms - pulse_end_ms_) >= 0) {
            pulse_active_ = false;
            if (relay_on_ != pulse_restore_on_) {
                relay_on_ = pulse_restore_on_;
                changed = true;
            }
        }

        // 若离线拍照补光已开启（含跨软重启恢复或窗内重连），窗外或被禁用时务必归还原开关态，
        // 避免日常定时关闭时因窗内重连导致补光灯常亮不灭。
        if (photo_auto_active_ && !pulse_active_) {
            bool still_in_photo = false;
            if (schedule.valid && schedule.photo_enabled && clock.valid()) {
                uint16_t cur_min = local_minute_of_day(clock.now_epoch(now_ms), schedule.tz_offset);
                still_in_photo = is_in_light_window(cur_min, schedule.photo_on_min, schedule.photo_off_min);
            }
            if (!still_in_photo) {
                photo_auto_active_ = false;
                bool restore = photo_auto_restore_on_;
                photo_auto_restore_on_ = false;
                if (mqtt_connected || !schedule.enabled) {
                    if (relay_on_ != restore) {
                        relay_on_ = restore;
                        changed = true;
                    }
                }
            }
        }

        if (mqtt_connected) {
            disconnected_tracked_ = false;
            offline_takeover_reached_ = false;
            autonomous_mode_ = false;
            photo_button_muted_ = false;
            reconnect_guard_active(now_ms);
            return changed;
        }

        if (!disconnected_tracked_) {
            disconnected_tracked_ = true;
            offline_takeover_reached_ = false;
            disconnected_since_ms_ = now_ms;
        }

        if (!offline_takeover_reached_) {
            uint32_t offline_ms = elapsed_since(now_ms, disconnected_since_ms_);
            if (offline_ms < kOfflineTakeoverMs) {
                return changed;
            }
            offline_takeover_reached_ = true;
        }
        if (pulse_active_) {
            return changed;
        }

        if (!schedule.has_autonomous_task() || !clock.valid()) {
            autonomous_mode_ = false;
            return changed;
        }

        autonomous_mode_ = true;
        int64_t now_ep = clock.now_epoch(now_ms);
        if (manual.active && now_ep >= manual.until_epoch) {
            manual.active = false;
            manual.until_epoch = 0;
            button_override_unsynced_ = false;
        }

        uint16_t cur_min = local_minute_of_day(now_ep, schedule.tz_offset);
        bool raw_photo_window = schedule.photo_enabled &&
            is_in_light_window(cur_min, schedule.photo_on_min, schedule.photo_off_min);
        if (!raw_photo_window) {
            photo_button_muted_ = false;
        }
        bool in_photo_window = raw_photo_window && !photo_button_muted_;

        if (in_photo_window) {
            if (!photo_auto_active_) {
                photo_auto_active_ = true;
                photo_auto_restore_on_ = schedule.enabled
                    ? (manual.active
                        ? manual.desired_on
                        : is_in_light_window(cur_min, schedule.on_min, schedule.off_min))
                    : relay_on_;
            }
            if (!relay_on_) {
                relay_on_ = true;
                changed = true;
            }
            return changed;
        }

        if (schedule.enabled) {
            bool desired = manual.active
                ? manual.desired_on
                : is_in_light_window(cur_min, schedule.on_min, schedule.off_min);
            if (relay_on_ != desired) {
                relay_on_ = desired;
                changed = true;
            }
        }
        return changed;
    }

    LedPattern blue_led_pattern(bool ap_mode, bool wifi_connected, bool mqtt_connected) const {
        if (ap_mode) return LedPattern::DoubleBlink;
        if (wifi_connected && mqtt_connected) return LedPattern::SolidOn;
        if (autonomous_mode_) return LedPattern::SlowBlink;
        if (wifi_connected) return LedPattern::FastBlink; // Wi-Fi 已通，正在连 MQTT
        // 刚断网前 60 秒快闪（积极尝试重连），超过 60 秒慢闪（未连接）
        if (disconnected_tracked_ && !wifi_connected) {
            return wifi_connecting_fast_ ? LedPattern::FastBlink : LedPattern::SlowBlink;
        }
        return LedPattern::FastBlink;
    }

    void set_wifi_connecting_fast(bool fast) { wifi_connecting_fast_ = fast; }

private:
    bool reconnect_guard_active(uint32_t now_ms) {
        if (!button_override_unsynced_ || !reconnect_sync_active_) return false;
        if (elapsed_since(now_ms, reconnect_sync_start_ms_) >= kReconnectSyncGuardMs) {
            button_override_unsynced_ = false;
            reconnect_sync_active_ = false;
            return false;
        }
        return true;
    }

    bool relay_on_ = false;
    bool autonomous_mode_ = false;
    bool pulse_active_ = false;
    bool pulse_restore_on_ = false;
    uint32_t pulse_end_ms_ = 0;
    bool photo_auto_active_ = false;
    bool photo_auto_restore_on_ = false;
    bool photo_button_muted_ = false;
    bool disconnected_tracked_ = false;
    bool offline_takeover_reached_ = false;
    uint32_t disconnected_since_ms_ = 0;
    bool wifi_connecting_fast_ = true;
    bool button_override_unsynced_ = false;
    int64_t button_epoch_ = 0;
    bool reconnect_sync_active_ = false;
    uint32_t reconnect_sync_start_ms_ = 0;
    bool mqtt_connect_epoch_guard_ = false;
    uint32_t mqtt_connect_ms_ = 0;
};

class ReconnectPolicy {
public:
    uint32_t current_mqtt_backoff_ms() const { return mqtt_backoff_ms_; }

    void on_mqtt_connected(uint32_t now_ms) {
        attempted_once_ = false;
        mqtt_backoff_ms_ = kMinBackoffMs;
        mqtt_down_tracked_ = false;
        wifi_down_tracked_ = false;
        last_mqtt_attempt_ms_ = now_ms;
    }

    bool should_try_mqtt(uint32_t now_ms) const {
        if (!attempted_once_) return true;
        return elapsed_since(now_ms, last_mqtt_attempt_ms_) >= mqtt_backoff_ms_;
    }

    void on_mqtt_attempt_failed(uint32_t now_ms) {
        attempted_once_ = true;
        last_mqtt_attempt_ms_ = now_ms;
        uint32_t next = mqtt_backoff_ms_ * 2u;
        mqtt_backoff_ms_ = next > kMaxBackoffMs ? kMaxBackoffMs : next;
    }

    void observe_links(uint32_t now_ms, bool wifi_ok, bool mqtt_ok) {
        if (wifi_reset_cooldown_active_ &&
            elapsed_since(now_ms, last_wifi_reset_ms_) >= kWifiResetCooldownMs) {
            wifi_reset_cooldown_active_ = false;
        }
        if (wifi_ok) {
            wifi_down_tracked_ = false;
        } else if (!wifi_down_tracked_) {
            wifi_down_tracked_ = true;
            wifi_down_since_ms_ = now_ms;
        }

        if (mqtt_ok) {
            mqtt_down_tracked_ = false;
        } else if (!mqtt_down_tracked_) {
            mqtt_down_tracked_ = true;
            mqtt_down_since_ms_ = now_ms;
        }
    }

    bool should_reset_wifi(uint32_t now_ms, bool wifi_ok, bool mqtt_ok) {
        if (mqtt_ok) return false;
        if (wifi_reset_cooldown_active_) {
            if (elapsed_since(now_ms, last_wifi_reset_ms_) < kWifiResetCooldownMs) {
                return false;
            }
            wifi_reset_cooldown_active_ = false;
        }
        bool trigger = false;
        if (!wifi_ok && wifi_down_tracked_ &&
            elapsed_since(now_ms, wifi_down_since_ms_) >= kWifiResetDisconnectedMs) {
            trigger = true;
        } else if (wifi_ok && mqtt_down_tracked_ &&
                   elapsed_since(now_ms, mqtt_down_since_ms_) >= kWifiResetMqttStuckMs) {
            trigger = true;
        }
        if (trigger) {
            wifi_reset_cooldown_active_ = true;
            last_wifi_reset_ms_ = now_ms;
            if (!wifi_ok) wifi_down_since_ms_ = now_ms;
        }
        return trigger;
    }

    bool should_watchdog_reboot(uint32_t now_ms, bool mqtt_ok, bool ota_active,
                                bool ap_active, uint8_t watchdog_reboots) const {
        if (mqtt_ok || ota_active || ap_active || !mqtt_down_tracked_) return false;
        uint32_t threshold = watchdog_reboots >= kWatchdogSlowThreshold
            ? kWatchdogRebootSlowMs
            : kWatchdogRebootBaseMs;
        return elapsed_since(now_ms, mqtt_down_since_ms_) >= threshold;
    }

    uint32_t mqtt_down_duration_ms(uint32_t now_ms) const {
        if (!mqtt_down_tracked_) return 0;
        return elapsed_since(now_ms, mqtt_down_since_ms_);
    }

private:
    bool attempted_once_ = false;
    uint32_t mqtt_backoff_ms_ = kMinBackoffMs;
    uint32_t last_mqtt_attempt_ms_ = 0;
    bool wifi_down_tracked_ = false;
    uint32_t wifi_down_since_ms_ = 0;
    bool mqtt_down_tracked_ = false;
    uint32_t mqtt_down_since_ms_ = 0;
    bool wifi_reset_cooldown_active_ = false;
    uint32_t last_wifi_reset_ms_ = 0;
};

}  // namespace plug
