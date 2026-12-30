#include <unity.h>
#include "plug_policy.h"

using namespace plug;

void setUp() {}
void tearDown() {}

// 2026-12-07 00:00:00 CST (+08:00) = 2026-12-06 16:00:00 UTC = 1796572800
static constexpr int64_t kDayStartUtc = 1796572800LL;

static int64_t cst_epoch(int hour, int minute, int second = 0) {
    return kDayStartUtc + hour * 3600 + minute * 60 + second;
}

void test_safe_pin_whitelist() {
    TEST_ASSERT_TRUE(is_safe_pin(0));
    TEST_ASSERT_TRUE(is_safe_pin(4));
    TEST_ASSERT_TRUE(is_safe_pin(12));
    TEST_ASSERT_TRUE(is_safe_pin(16));
    // Flash pins 6..11 & UART 1,3 must be rejected
    TEST_ASSERT_FALSE(is_safe_pin(1));
    TEST_ASSERT_FALSE(is_safe_pin(3));
    for (int8_t p = 6; p <= 11; ++p) {
        TEST_ASSERT_FALSE(is_safe_pin(p));
    }
    TEST_ASSERT_TRUE(is_valid_optional_pin(-1));
    TEST_ASSERT_FALSE(is_valid_optional_pin(17));
}

void test_light_window_normal_and_midnight_wrap() {
    TEST_ASSERT_TRUE(is_in_light_window(468, 468, 1082));
    TEST_ASSERT_TRUE(is_in_light_window(720, 468, 1082));
    TEST_ASSERT_FALSE(is_in_light_window(1082, 468, 1082));
    TEST_ASSERT_FALSE(is_in_light_window(300, 468, 1082));

    // 跨午夜：22:00 (1320) -> 06:00 (360)
    TEST_ASSERT_TRUE(is_in_light_window(1320, 1320, 360));
    TEST_ASSERT_TRUE(is_in_light_window(60, 1320, 360));
    TEST_ASSERT_FALSE(is_in_light_window(360, 1320, 360));
    TEST_ASSERT_FALSE(is_in_light_window(720, 1320, 360));

    // 相等时不点亮
    TEST_ASSERT_FALSE(is_in_light_window(500, 500, 500));
}

void test_next_boundary_epoch() {
    // 07:48 (468) - 18:02 (1082)
    TEST_ASSERT_EQUAL_INT64(cst_epoch(7, 48), compute_next_boundary_epoch(cst_epoch(7, 0), 28800, 468, 1082));
    TEST_ASSERT_EQUAL_INT64(cst_epoch(18, 2), compute_next_boundary_epoch(cst_epoch(7, 48), 28800, 468, 1082));
    TEST_ASSERT_EQUAL_INT64(cst_epoch(7, 48) + 86400, compute_next_boundary_epoch(cst_epoch(18, 2), 28800, 468, 1082));
}

void test_commands_and_pulse_fill_light() {
    PlugController ctrl;
    TEST_ASSERT_FALSE(ctrl.relay_on());

    // 拍照临时补光 4 秒（原本灭灯 -> 亮 4 秒后自动灭）
    auto r = ctrl.handle_command("c1=4", 1000);
    TEST_ASSERT_EQUAL(CommandAction::Pulse, r.action);
    TEST_ASSERT_TRUE(r.relay_changed);
    TEST_ASSERT_TRUE(ctrl.relay_on());
    TEST_ASSERT_TRUE(ctrl.pulse_active());

    TEST_ASSERT_FALSE(ctrl.tick(4999, true));
    TEST_ASSERT_TRUE(ctrl.relay_on());
    TEST_ASSERT_TRUE(ctrl.tick(5000, true));
    TEST_ASSERT_FALSE(ctrl.relay_on());
    TEST_ASSERT_FALSE(ctrl.pulse_active());

    // 超过 30 秒被钳制到 30 秒
    r = ctrl.handle_command("c1=999", 10000);
    TEST_ASSERT_EQUAL_UINT32(30, r.pulse_sec);

    // 脉冲期间显式开灯 -> 取消自动灭灯
    r = ctrl.handle_command("a1", 12000);
    TEST_ASSERT_FALSE(ctrl.pulse_active());
    TEST_ASSERT_FALSE(ctrl.tick(50000, true));
    TEST_ASSERT_TRUE(ctrl.relay_on());

    // 原本开着灯时收到脉冲 -> 到期保持开灯
    r = ctrl.handle_command("c1=2", 60000);
    TEST_ASSERT_FALSE(r.relay_changed);
    TEST_ASSERT_FALSE(ctrl.tick(62500, true));
    TEST_ASSERT_TRUE(ctrl.relay_on());

    // 未知指令和回报包忽略
    r = ctrl.handle_command("n1", 70000);
    TEST_ASSERT_EQUAL(CommandAction::Ignored, r.action);
}

void test_offline_autonomous_takeover_and_manual_override() {
    PlugController ctrl;
    ScheduleConfig sc{true, true, 468, 1082, 28800};  // 07:48 - 18:02
    // 18:00 同步日程，灯当前开着
    TEST_ASSERT_TRUE(ctrl.apply_schedule(sc, cst_epoch(18, 0), 0, false, 0));
    // 仅 epoch 变化不触发 Flash 重写
    TEST_ASSERT_FALSE(ctrl.apply_schedule(sc, cst_epoch(18, 0, 10), 0, false, 10000));

    ctrl.handle_command("a1", 10000);
    TEST_ASSERT_TRUE(ctrl.relay_on());

    // 18:00:10 断网；18:02:10（离线 120s < 180s）仍不抢控制权
    ctrl.tick(10000, false);
    TEST_ASSERT_FALSE(ctrl.tick(130000, false));
    TEST_ASSERT_FALSE(ctrl.autonomous_mode());
    TEST_ASSERT_TRUE(ctrl.relay_on());

    // 18:03:10（离线 180s >= 180s，且已过 18:02）自动接管关灯！
    TEST_ASSERT_TRUE(ctrl.tick(190000, false));
    TEST_ASSERT_TRUE(ctrl.autonomous_mode());
    TEST_ASSERT_FALSE(ctrl.relay_on());

    // 离线期间按物理按键开灯 -> 进入本地手动覆盖至明天 07:48
    ctrl.handle_button_toggle(200000, false);
    TEST_ASSERT_TRUE(ctrl.relay_on());
    TEST_ASSERT_TRUE(ctrl.manual.active);
    TEST_ASSERT_TRUE(ctrl.button_override_unsynced());
    TEST_ASSERT_EQUAL_INT64(cst_epoch(7, 48) + 86400, ctrl.manual.until_epoch);

    // 覆盖期内保持亮灯
    TEST_ASSERT_FALSE(ctrl.tick(260000, false));
    TEST_ASSERT_TRUE(ctrl.relay_on());

    // 恢复联网后退出离线自治
    ctrl.tick(270000, true);
    TEST_ASSERT_FALSE(ctrl.autonomous_mode());
}

void test_online_button_sets_local_manual_override_for_disconnect_resilience() {
    PlugController ctrl;
    ScheduleConfig sc{true, true, 468, 1082, 28800};  // 07:48 - 18:02
    ctrl.apply_schedule(sc, cst_epoch(22, 0), 0, false, 1000);
    ctrl.handle_command("b1", 1000);
    TEST_ASSERT_FALSE(ctrl.relay_on());

    // 在线按物理按键开灯：即使立刻写入本地手动覆盖，防止按键后突发断网在离线自治期间被关掉
    ctrl.handle_button_toggle(2000, true);
    TEST_ASSERT_TRUE(ctrl.relay_on());
    TEST_ASSERT_TRUE(ctrl.manual.active);
    TEST_ASSERT_TRUE(ctrl.manual.desired_on);
    TEST_ASSERT_EQUAL_INT64(cst_epoch(7, 48) + 86400, ctrl.manual.until_epoch);
    TEST_ASSERT_TRUE(ctrl.button_override_unsynced());

    // 在线上报成功 -> 清除未同步标记，但本地 manual 覆盖保留
    ctrl.mark_button_synced();
    TEST_ASSERT_FALSE(ctrl.button_override_unsynced());
    TEST_ASSERT_TRUE(ctrl.manual.active);

    // 随即断网超 3 分钟进入离线自治 -> 仍保持亮灯
    ctrl.tick(3000, false);
    TEST_ASSERT_FALSE(ctrl.tick(200000, false));
    TEST_ASSERT_TRUE(ctrl.autonomous_mode());
    TEST_ASSERT_TRUE(ctrl.relay_on());
}

void test_offline_button_reconnect_guards_against_stale_retained_messages() {
    PlugController ctrl;
    ScheduleConfig sc{true, true, 468, 1082, 28800};  // 07:48 - 18:02
    ctrl.apply_schedule(sc, cst_epoch(22, 0), 0, false, 1000);
    ctrl.handle_command("b1", 1000);

    // 22:05 离线期间按物理按键开灯
    ctrl.handle_button_toggle(301000, false);
    TEST_ASSERT_TRUE(ctrl.relay_on());
    TEST_ASSERT_TRUE(ctrl.button_override_unsynced());

    // 22:10 重新连上 MQTT：开启重连同步保护窗口
    ctrl.begin_reconnect_sync(601000);
    TEST_ASSERT_TRUE(ctrl.button_override_unsynced());

    // broker 立刻推来旧的 retained "b1" -> 在保护窗口内被忽略，不闪灭
    auto stale_cmd = ctrl.handle_command("b1", 601050);
    TEST_ASSERT_EQUAL(CommandAction::Ignored, stale_cmd.action);
    TEST_ASSERT_TRUE(ctrl.relay_on());

    // broker 立刻推来旧的 retained schedule (manual_until=0) -> 保留本地 manual 覆盖
    ctrl.apply_schedule(sc, cst_epoch(22, 10), 0, false, 601060);
    TEST_ASSERT_TRUE(ctrl.manual.active);
    TEST_ASSERT_TRUE(ctrl.manual.desired_on);

    // Pi 收到 source="button" 后下发新的 retained "a1" 与新 schedule -> 确认同步并结束保护窗口
    auto synced_cmd = ctrl.handle_command("a1", 601100);
    TEST_ASSERT_EQUAL(CommandAction::SetOn, synced_cmd.action);
    TEST_ASSERT_FALSE(ctrl.button_override_unsynced());
    ctrl.apply_schedule(sc, cst_epoch(22, 10, 1), cst_epoch(7, 48) + 86400, true, 601110);
    TEST_ASSERT_TRUE(ctrl.manual.active);

    // 之后网页手动关灯 "b1" 立刻生效
    auto web_off = ctrl.handle_command("b1", 601200);
    TEST_ASSERT_EQUAL(CommandAction::SetOff, web_off.action);
    TEST_ASSERT_TRUE(web_off.relay_changed);
    TEST_ASSERT_FALSE(ctrl.relay_on());

    // 保护窗口超时（超过 kReconnectSyncGuardMs）也会自动放行后续指令
    ctrl.handle_button_toggle(700000, false);
    TEST_ASSERT_TRUE(ctrl.relay_on());
    ctrl.begin_reconnect_sync(710000);
    auto after_timeout = ctrl.handle_command("b1", 710000 + kReconnectSyncGuardMs);
    TEST_ASSERT_EQUAL(CommandAction::SetOff, after_timeout.action);
    TEST_ASSERT_FALSE(ctrl.relay_on());
    TEST_ASSERT_FALSE(ctrl.button_override_unsynced());
}

void test_expired_offline_button_does_not_guard_on_reconnect() {
    PlugController ctrl;
    ScheduleConfig sc{true, true, 468, 1082, 28800};  // 07:48 - 18:02
    ctrl.apply_schedule(sc, cst_epoch(7, 46), 0, false, 1000);
    ctrl.handle_command("b1", 1000);

    // 07:46:30 离线按键开灯（边界为 07:48:00），07:48:30 重连（仅离线 2 分钟，未进自治但边界已过）
    ctrl.handle_button_toggle(31000, false);
    TEST_ASSERT_TRUE(ctrl.button_override_unsynced());
    ctrl.begin_reconnect_sync(151000);
    TEST_ASSERT_FALSE(ctrl.manual.active);
    TEST_ASSERT_FALSE(ctrl.button_override_unsynced());
}

void test_rtc_snapshot_preserves_unsynced_button_across_watchdog_reboot() {
    PlugController before;
    ScheduleConfig sc{true, true, 468, 1082, 28800};
    before.apply_schedule(sc, cst_epoch(22, 0), 0, false, 1000);
    before.handle_button_toggle(2000, false);
    TEST_ASSERT_TRUE(before.button_override_unsynced());

    auto snap = before.capture_rtc(302000, 0, 1);
    TEST_ASSERT_EQUAL_UINT32(40u, static_cast<uint32_t>(sizeof(RtcSnapshot)));
    TEST_ASSERT_TRUE(snap.verify());
    TEST_ASSERT_TRUE((snap.flags & kRtcFlagButtonUnsynced) != 0);

    PlugController after;
    after.schedule = sc;
    after.restore_from_rtc(snap, 0, 2);
    TEST_ASSERT_TRUE(after.relay_on());
    TEST_ASSERT_TRUE(after.manual.active);
    TEST_ASSERT_TRUE(after.button_override_unsynced());
}

void test_rtc_snapshot_survives_soft_reboot_with_clock_and_relay() {
    PlugController before;
    ScheduleConfig sc{true, true, 468, 1082, 28800};
    before.apply_schedule(sc, cst_epoch(17, 55), 0, false, 1000);
    before.handle_command("a1", 1000);

    // 过了 5 分钟（18:00）触发看门狗软重启前保存 RTC 快照
    auto snap = before.capture_rtc(301000, 0, 1);
    TEST_ASSERT_TRUE(snap.verify());
    TEST_ASSERT_EQUAL_UINT8(1, snap.relay_on);
    TEST_ASSERT_EQUAL_INT64(cst_epoch(18, 0), snap.saved_epoch);

    // 篡改任一字节校验失败
    TEST_ASSERT_EQUAL_UINT32(40u, static_cast<uint32_t>(sizeof(RtcSnapshot)));
    TEST_ASSERT_EQUAL_UINT32(0u, static_cast<uint32_t>(sizeof(RtcSnapshot) % 4u));
    auto corrupted = snap;
    corrupted.relay_on = 0;
    TEST_ASSERT_FALSE(corrupted.verify());

    // 新实例恢复：保持亮灯、恢复连续时钟（含 2s 启动偏移），继续离线 3 分钟到 18:03 自动灭灯
    PlugController after;
    after.schedule = sc;
    after.restore_from_rtc(snap, 0, 2);
    TEST_ASSERT_TRUE(after.relay_on());
    TEST_ASSERT_TRUE(after.clock.valid());
    TEST_ASSERT_EQUAL_INT64(cst_epoch(18, 0, 2), after.clock.now_epoch(0));

    after.tick(0, false);
    TEST_ASSERT_TRUE(after.tick(180000, false));
    TEST_ASSERT_FALSE(after.relay_on());
}

void test_reconnect_backoff_wifi_reset_and_watchdog_reboot() {
    ReconnectPolicy p;
    TEST_ASSERT_TRUE(p.should_try_mqtt(0));
    p.on_mqtt_attempt_failed(0);
    TEST_ASSERT_EQUAL_UINT32(2000, p.current_mqtt_backoff_ms());
    TEST_ASSERT_FALSE(p.should_try_mqtt(1500));
    TEST_ASSERT_TRUE(p.should_try_mqtt(2000));

    for (int i = 0; i < 6; ++i) p.on_mqtt_attempt_failed(2000 + i * 30000);
    TEST_ASSERT_EQUAL_UINT32(30000, p.current_mqtt_backoff_ms());

    // Wi-Fi 假连接但 MQTT 120s 不通 -> 触发 Wi-Fi 重建并进入 60s 冷却
    p.observe_links(1000, true, false);
    TEST_ASSERT_FALSE(p.should_reset_wifi(120999, true, false));
    TEST_ASSERT_TRUE(p.should_reset_wifi(121000, true, false));
    TEST_ASSERT_FALSE(p.should_reset_wifi(150000, true, false));

    // MQTT 失联 5 分钟 -> 触发看门狗重启；OTA 或 AP 期间抑制
    TEST_ASSERT_FALSE(p.should_watchdog_reboot(300999, false, false, false, 0));
    TEST_ASSERT_TRUE(p.should_watchdog_reboot(301000, false, false, false, 0));
    TEST_ASSERT_FALSE(p.should_watchdog_reboot(301000, false, true, false, 0));
    TEST_ASSERT_FALSE(p.should_watchdog_reboot(301000, false, false, true, 0));

    // 连续重启 >= 3 次后放宽到 10 分钟
    TEST_ASSERT_FALSE(p.should_watchdog_reboot(301000, false, false, false, 3));
    TEST_ASSERT_TRUE(p.should_watchdog_reboot(601000, false, false, false, 3));

    // 连上后复位退避
    p.on_mqtt_connected(700000);
    TEST_ASSERT_EQUAL_UINT32(1000, p.current_mqtt_backoff_ms());
}

void test_led_double_blink_pattern() {
    // 闪两下（0..150, 300..450）然后休息（450..1500）
    TEST_ASSERT_TRUE(led_pattern_lit(LedPattern::DoubleBlink, 50));
    TEST_ASSERT_FALSE(led_pattern_lit(LedPattern::DoubleBlink, 200));
    TEST_ASSERT_TRUE(led_pattern_lit(LedPattern::DoubleBlink, 350));
    TEST_ASSERT_FALSE(led_pattern_lit(LedPattern::DoubleBlink, 500));
    TEST_ASSERT_FALSE(led_pattern_lit(LedPattern::DoubleBlink, 1400));
}

void test_elapsed_since_prevents_underflow_and_handles_wrap() {
    // 同一帧内 millis() 被回调推进导致 now_ms < since_ms 时必须返回 0 而非下溢成 49 天
    TEST_ASSERT_EQUAL_UINT32(0u, elapsed_since(50000u, 50050u));
    TEST_ASSERT_EQUAL_UINT32(150u, elapsed_since(50150u, 50000u));
    // 正常 32 位回绕
    TEST_ASSERT_EQUAL_UINT32(20u, elapsed_since(10u, 0xFFFFFFF6u));

    SoftClock clk;
    clk.sync(cst_epoch(12, 0), 50050u);
    // 用略早的 now_ms 查询不会跳到 49 天后
    TEST_ASSERT_EQUAL_INT64(cst_epoch(12, 0), clk.now_epoch(50000u));
    TEST_ASSERT_EQUAL_INT64(cst_epoch(12, 0, 5), clk.now_epoch(55050u));
}

void test_portal_language_detection() {
    TEST_ASSERT_EQUAL(PortalLang::En, detect_portal_lang(nullptr));
    TEST_ASSERT_EQUAL(PortalLang::En, detect_portal_lang(""));
    TEST_ASSERT_EQUAL(PortalLang::En, detect_portal_lang("fr-FR,de;q=0.8"));
    TEST_ASSERT_EQUAL(PortalLang::En, detect_portal_lang("en-US,zh-CN;q=0.9"));
    TEST_ASSERT_EQUAL(PortalLang::Zh, detect_portal_lang("zh-CN,zh;q=0.9,en;q=0.8"));
    TEST_ASSERT_EQUAL(PortalLang::Zh, detect_portal_lang("ZH-TW,en;q=0.7"));
    TEST_ASSERT_EQUAL(PortalLang::Ja, detect_portal_lang("ja-JP,ja;q=0.9,en;q=0.8"));
    TEST_ASSERT_EQUAL(PortalLang::Ja, detect_portal_lang("fr,ja;q=0.8"));
}

void test_long_uptime_beyond_25_days_and_duplicate_pin_rejection() {
    // 超过 24.85 天 (0x80000000 ms) 后不能因 int32 符号溢出而永久停止重连或退出离线自治
    constexpr uint32_t kDay26Ms = 26u * 86400u * 1000u; // > 2^31 ms
    TEST_ASSERT_EQUAL_UINT32(kDay26Ms, elapsed_since(kDay26Ms, 0u));

    ReconnectPolicy p;
    p.on_mqtt_attempt_failed(1000u);
    p.on_mqtt_connected(2000u);
    // 连续稳定运行 26 天后断线，必须立刻尝试重连而非卡死 24.85 天
    TEST_ASSERT_TRUE(p.should_try_mqtt(kDay26Ms));
    p.observe_links(kDay26Ms, true, false);
    TEST_ASSERT_TRUE(p.should_reset_wifi(kDay26Ms + kWifiResetMqttStuckMs, true, false));
    // 再次经过 26 天后，之前的冷却时间戳不能溢出卡死 Wi-Fi 重置
    uint32_t day52 = kDay26Ms + kDay26Ms;
    p.observe_links(day52, true, false);
    TEST_ASSERT_TRUE(p.should_reset_wifi(day52 + kWifiResetMqttStuckMs, true, false));

    // 离线自治持续超过 25 天后依然保持接管
    PlugController ctrl;
    ScheduleConfig sc{true, true, 468, 1082, 28800};
    ctrl.apply_schedule(sc, cst_epoch(18, 0), 0, false, 0u);
    ctrl.handle_command("a1", 0u);
    ctrl.tick(0u, false);
    TEST_ASSERT_TRUE(ctrl.tick(kOfflineTakeoverMs, false));
    TEST_ASSERT_TRUE(ctrl.autonomous_mode());
    ctrl.tick(kDay26Ms, false);
    TEST_ASSERT_TRUE(ctrl.autonomous_mode());

    // 引脚冲突校验：禁止 relay/blue/button 复用同一引脚，但允许 red_led 与 relay 硬件并联共用
    PinConfig ok;
    TEST_ASSERT_TRUE(ok.valid());
    ok.red_led_pin = ok.relay_pin;
    TEST_ASSERT_TRUE(ok.valid());

    PinConfig dup_btn;
    dup_btn.button_pin = dup_btn.relay_pin;
    TEST_ASSERT_FALSE(dup_btn.valid());

    PinConfig dup_blue;
    dup_blue.blue_led_pin = dup_blue.relay_pin;
    TEST_ASSERT_FALSE(dup_blue.valid());

    PinConfig dup_red_btn;
    dup_red_btn.red_led_pin = dup_red_btn.button_pin;
    TEST_ASSERT_FALSE(dup_red_btn.valid());
}

void test_offline_photo_fill_light_window_and_rtc_persistence() {
    PlugController ctrl;
    // 日常补光定时关闭，但启用了每日 10:00 的离线拍照补光窗口（09:56–10:04）
    ScheduleConfig sc{};
    sc.valid = true;
    sc.enabled = false;
    sc.on_min = 480;
    sc.off_min = 1080;
    sc.tz_offset = 28800;
    sc.photo_enabled = true;
    sc.photo_on_min = 596;   // 09:56
    sc.photo_off_min = 604;  // 10:04

    TEST_ASSERT_TRUE(ctrl.apply_schedule(sc, cst_epoch(9, 50), 0, false, 0));
    // 相同配置不重复触发 Flash 写入；修改拍照窗口触发写入
    TEST_ASSERT_FALSE(ctrl.apply_schedule(sc, cst_epoch(9, 50, 10), 0, false, 10000));
    ScheduleConfig sc2 = sc;
    sc2.photo_off_min = 605;
    TEST_ASSERT_TRUE(ctrl.apply_schedule(sc2, cst_epoch(9, 50, 20), 0, false, 20000));
    TEST_ASSERT_TRUE(ctrl.apply_schedule(sc, cst_epoch(9, 50, 30), 0, false, 30000));

    // 09:50:30 断网；3 分钟后（09:53:30）进入离线自治，此时在拍照窗外保持关灯
    ctrl.tick(30000, false);
    TEST_ASSERT_FALSE(ctrl.tick(210000, false));
    TEST_ASSERT_TRUE(ctrl.autonomous_mode());
    TEST_ASSERT_FALSE(ctrl.relay_on());

    // 09:56:00 进入离线拍照补光窗口 -> 自动亮灯
    TEST_ASSERT_TRUE(ctrl.tick(360000, false));
    TEST_ASSERT_TRUE(ctrl.relay_on());
    TEST_ASSERT_TRUE(ctrl.photo_auto_active());

    // 10:01:00 窗口内发生看门狗软重启：通过 RTC（默认 boot_drift_sec=1）无闪烁恢复亮灯与 photo_auto 标记
    auto snap = ctrl.capture_rtc(660000, 0, 1);
    TEST_ASSERT_TRUE(snap.verify());
    TEST_ASSERT_TRUE((snap.flags & kRtcFlagPhotoAutoActive) != 0);
    TEST_ASSERT_TRUE((snap.flags & kRtcFlagPhotoRestoreOn) == 0);

    PlugController after;
    after.schedule = sc;
    after.restore_from_rtc(snap, 0);
    TEST_ASSERT_TRUE(after.relay_on());
    TEST_ASSERT_TRUE(after.photo_auto_active());
    TEST_ASSERT_EQUAL_INT64(cst_epoch(10, 1, 1), after.clock.now_epoch(0));

    // 10:04:00 窗口到期（即使仍未满 3 分钟重连宽限，或此时刚好已重连 MQTT 无 retained 指令），都必须熄灯恢复原态
    TEST_ASSERT_TRUE(after.tick(180000, true));
    TEST_ASSERT_FALSE(after.relay_on());
    TEST_ASSERT_FALSE(after.photo_auto_active());

    // 若窗内重连后收到 Pi 的 c1=10 脉冲指令，脉冲到期应恢复到拍照窗前的原态（OFF）而非误判常亮
    PlugController pulse_ctrl;
    pulse_ctrl.schedule = sc;
    pulse_ctrl.restore_from_rtc(snap, 0);
    auto pr = pulse_ctrl.handle_command("c1=10", 5000);
    TEST_ASSERT_EQUAL(CommandAction::Pulse, pr.action);
    TEST_ASSERT_FALSE(pulse_ctrl.photo_auto_active());
    TEST_ASSERT_TRUE(pulse_ctrl.tick(15000, true));
    TEST_ASSERT_FALSE(pulse_ctrl.relay_on());

    // 日常定时关闭时，离线窗外手动按键开灯不能被 tick() 误灭；窗内手动按键关灯不与用户对抗
    PlugController btn_ctrl;
    btn_ctrl.apply_schedule(sc, cst_epoch(14, 0), 0, false, 0);
    btn_ctrl.tick(0, false);
    btn_ctrl.tick(kOfflineTakeoverMs, false);
    btn_ctrl.handle_button_toggle(kOfflineTakeoverMs + 1000, false);
    TEST_ASSERT_TRUE(btn_ctrl.relay_on());
    TEST_ASSERT_FALSE(btn_ctrl.tick(kOfflineTakeoverMs + 5000, false));
    TEST_ASSERT_TRUE(btn_ctrl.relay_on());

    PlugController mute_ctrl;
    mute_ctrl.apply_schedule(sc, cst_epoch(9, 53), 0, false, 0);
    mute_ctrl.tick(0, false);
    TEST_ASSERT_TRUE(mute_ctrl.tick(kOfflineTakeoverMs + 1000, false)); // 09:56:01 亮灯
    mute_ctrl.handle_button_toggle(kOfflineTakeoverMs + 5000, false);  // 用户手动按关
    TEST_ASSERT_FALSE(mute_ctrl.relay_on());
    TEST_ASSERT_FALSE(mute_ctrl.tick(kOfflineTakeoverMs + 60000, false)); // 09:57 仍保持关灯
    TEST_ASSERT_FALSE(mute_ctrl.relay_on());

    // 午夜跨日窗口 23:56–00:04
    ScheduleConfig mid = sc;
    mid.photo_on_min = 1436;
    mid.photo_off_min = 4;
    PlugController mid_ctrl;
    mid_ctrl.apply_schedule(mid, cst_epoch(23, 52), 0, false, 0);
    mid_ctrl.tick(0, false);
    TEST_ASSERT_FALSE(mid_ctrl.tick(180000, false)); // 23:55
    TEST_ASSERT_TRUE(mid_ctrl.tick(240000, false));  // 23:56 开灯
    TEST_ASSERT_FALSE(mid_ctrl.tick(480000, false)); // 00:00 保持亮灯
    TEST_ASSERT_TRUE(mid_ctrl.relay_on());
    TEST_ASSERT_TRUE(mid_ctrl.tick(720000, false));  // 00:04 熄灯
    TEST_ASSERT_FALSE(mid_ctrl.relay_on());
}

void test_reconnect_guard_blocks_stale_retained_schedule_clock_rewind() {
    PlugController ctrl;
    ScheduleConfig sc{true, true, 420, 1080, 28800};
    // 软重启后已有准确的 RTC 时钟 20:31:10
    ctrl.clock.sync(cst_epoch(20, 31, 10), 1000);
    ctrl.begin_reconnect_sync(5000);

    // 订阅瞬间收到 broker 残留的 8 分钟前 retained schedule (20:23:00)：绝不能倒拨时钟
    ctrl.apply_schedule(sc, cst_epoch(20, 23, 0), 0, false, 5050);
    TEST_ASSERT_EQUAL_INT64(cst_epoch(20, 31, 14), ctrl.clock.now_epoch(5050));

    // 树莓派收到 source="connect" 后立即推来新鲜 schedule (20:31:15)：立刻采纳
    ctrl.apply_schedule(sc, cst_epoch(20, 31, 15), 0, false, 5150);
    TEST_ASSERT_EQUAL_INT64(cst_epoch(20, 31, 15), ctrl.clock.now_epoch(5150));

    // 重连保护窗过期后，在线正常校时仍允许双向修正
    ctrl.apply_schedule(sc, cst_epoch(20, 31, 17), 0, false, 5000 + kReconnectSyncGuardMs + 1000);
    TEST_ASSERT_EQUAL_INT64(cst_epoch(20, 31, 17), ctrl.clock.now_epoch(5000 + kReconnectSyncGuardMs + 1000));
}

int main() {
    UNITY_BEGIN();
    RUN_TEST(test_safe_pin_whitelist);
    RUN_TEST(test_light_window_normal_and_midnight_wrap);
    RUN_TEST(test_next_boundary_epoch);
    RUN_TEST(test_commands_and_pulse_fill_light);
    RUN_TEST(test_offline_autonomous_takeover_and_manual_override);
    RUN_TEST(test_online_button_sets_local_manual_override_for_disconnect_resilience);
    RUN_TEST(test_offline_button_reconnect_guards_against_stale_retained_messages);
    RUN_TEST(test_expired_offline_button_does_not_guard_on_reconnect);
    RUN_TEST(test_rtc_snapshot_preserves_unsynced_button_across_watchdog_reboot);
    RUN_TEST(test_rtc_snapshot_survives_soft_reboot_with_clock_and_relay);
    RUN_TEST(test_reconnect_backoff_wifi_reset_and_watchdog_reboot);
    RUN_TEST(test_led_double_blink_pattern);
    RUN_TEST(test_elapsed_since_prevents_underflow_and_handles_wrap);
    RUN_TEST(test_portal_language_detection);
    RUN_TEST(test_long_uptime_beyond_25_days_and_duplicate_pin_rejection);
    RUN_TEST(test_offline_photo_fill_light_window_and_rtc_persistence);
    RUN_TEST(test_reconnect_guard_blocks_stale_retained_schedule_clock_rewind);
    return UNITY_END();
}
