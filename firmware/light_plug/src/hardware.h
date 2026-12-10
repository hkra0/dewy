#pragma once

#include <Arduino.h>
#include "plug_policy.h"

enum class ButtonEvent : uint8_t {
    None = 0,
    ShortPress = 1,
    LongPress = 2,
};

void hardware_apply_pins(const plug::PinConfig& pins, bool relay_on);
void hardware_set_relay(bool on);
void hardware_render_blue_led(plug::LedPattern pattern, uint32_t now_ms);
ButtonEvent hardware_poll_button(uint32_t now_ms);
bool hardware_button_busy(uint32_t now_ms);

// 安全 GPIO 探测（仅白名单引脚）
void hardware_read_safe_pins(int8_t levels[plug::kSafePinCount]);
bool hardware_start_gpio_pulse(int8_t pin, bool high, uint32_t duration_ms, uint32_t now_ms);
void hardware_tick_gpio_pulse(uint32_t now_ms);
bool hardware_gpio_pulse_active();
