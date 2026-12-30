#include <Arduino.h>
#include <user_interface.h>
#include "ap_portal.h"
#include "hardware.h"
#include "network.h"
#include "plug_log.h"
#include "plug_maint.h"
#include "plug_policy.h"
#include "storage.h"

PlugLog plug_log;

static RuntimeConfig g_cfg;
static plug::PlugController g_ctrl;
static bool g_safe_mode = false;
static bool g_boot_marked_stable = false;

static bool is_abnormal_reset(uint32_t reason) {
    return reason == REASON_WDT_RST ||
           reason == REASON_EXCEPTION_RST ||
           reason == REASON_SOFT_WDT_RST;
}

static bool is_soft_reboot(uint32_t reason) {
    return reason == REASON_SOFT_RESTART || is_abnormal_reset(reason);
}

void setup() {
    Serial.begin(115200);
    delay(20);

    const rst_info* ri = ESP.getResetInfoPtr();
    uint32_t reason = ri ? ri->reason : REASON_DEFAULT_RST;

    bool fs_ok = storage_init();
    storage_load_config(g_cfg);
    storage_load_schedule(g_ctrl.schedule);

    uint8_t watchdog_reboots = 0;
    uint8_t crash_streak = 0;

    plug::RtcSnapshot rtc{};
    bool has_rtc = is_soft_reboot(reason) && storage_read_rtc(rtc);
    if (has_rtc) {
        watchdog_reboots = rtc.watchdog_reboots;
        crash_streak = rtc.crash_streak;
        if (is_abnormal_reset(reason)) {
            if (crash_streak < 250) ++crash_streak;
        }
        if (crash_streak >= plug::kBootLoopThreshold) {
            g_safe_mode = true;
        } else {
            // 软重启恢复原继电器状态与连续时钟（实测单次软重启漏计 ~0.7–0.8s，取 1s 最准）
            g_ctrl.restore_from_rtc(rtc, millis(), 1);
        }
    } else {
        // 物理冷启动：默认关灯（OFF），清空旧 RTC 状态
        storage_clear_rtc();
    }

    // 立即记录本次启动状态，若在 15 秒内崩溃，下次启动可计数进入安全模式
    plug::RtcSnapshot boot_snap = g_ctrl.capture_rtc(millis(), crash_streak, watchdog_reboots);
    storage_write_rtc(boot_snap);

    if (!g_safe_mode) {
        hardware_apply_pins(g_cfg.pins, g_ctrl.relay_on());
    } else {
        // 安全模式下仍初始化硬件引脚并将继电器强制置 OFF，确保不会悬空误吸合，
        // 同时保留 5 秒长按物理按键进入配网 AP 的硬件恢复入口。
        hardware_apply_pins(g_cfg.pins, false);
    }

    plug_log.logf("Boot fs=%d reason=%s safe=%d wd=%u crash=%u relay=%d",
                  fs_ok ? 1 : 0,
                  ESP.getResetReason().c_str(),
                  g_safe_mode ? 1 : 0,
                  watchdog_reboots,
                  crash_streak,
                  g_ctrl.relay_on() ? 1 : 0);

    network_init(g_cfg, g_ctrl, g_safe_mode, watchdog_reboots, crash_streak);
}

void loop() {
    uint32_t now_ms = millis();

    if (!g_boot_marked_stable && now_ms >= plug::kBootStableMs) {
        g_boot_marked_stable = true;
        network_mark_boot_stable();
    }

    hardware_tick_gpio_pulse(now_ms);

    // 按键检测优先于网络循环，确保弱网重连/发包期间短按与 5 秒长按依然准时响应；
    // 安全模式下屏蔽短按切灯，但保留 5 秒长按进入 AP 配网/刷机恢复。
    if (!ap_portal_active()) {
        ButtonEvent ev = hardware_poll_button(now_ms);
        if (ev == ButtonEvent::ShortPress && !g_safe_mode) {
            g_ctrl.handle_button_toggle(now_ms, network_mqtt_connected());
            hardware_set_relay(g_ctrl.relay_on());
            network_save_rtc_snapshot(now_ms);
            plug_log.logf("Button toggle -> %s", g_ctrl.relay_on() ? "ON" : "OFF");
            if (network_report_relay_state("button")) {
                g_ctrl.mark_button_synced();
                network_save_rtc_snapshot(now_ms);
            }
        } else if (ev == ButtonEvent::LongPress) {
            plug_log.logf("Button 5s long press -> entering AP portal");
            network_save_rtc_snapshot(now_ms);
            ap_portal_start(g_cfg);
        }
    }

    network_loop(now_ms);

    if (!g_safe_mode) {
        if (!ap_portal_active()) {
            if (g_ctrl.tick(now_ms, network_mqtt_connected())) {
                hardware_set_relay(g_ctrl.relay_on());
                network_save_rtc_snapshot(now_ms);
                plug_log.logf("Auto/pulse -> relay %s (auto=%d)",
                              g_ctrl.relay_on() ? "ON" : "OFF",
                              g_ctrl.autonomous_mode() ? 1 : 0);
                network_report_relay_state(g_ctrl.autonomous_mode() ? "auto" : "pulse");
            }
        } else if (g_ctrl.pulse_active() && g_ctrl.tick(now_ms, false)) {
            // 即使在拍照脉冲期间切入 AP 配网，也保证脉冲到期后及时熄灭补光灯
            hardware_set_relay(g_ctrl.relay_on());
        }
    }

    plug::LedPattern pat = g_ctrl.blue_led_pattern(
        ap_portal_active(), network_wifi_connected(), network_mqtt_connected());
    hardware_render_blue_led(pat, now_ms);

    if (ap_portal_active() || plug_maint_ota_active()) {
        yield();
    } else {
        // 空闲时短暂让出 CPU，显著降低封闭插座壳体发热并保持 500Hz 按键/指示灯响应
        delay(2);
    }
}
