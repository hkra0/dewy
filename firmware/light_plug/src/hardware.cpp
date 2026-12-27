#include "hardware.h"

static plug::PinConfig g_pins{};
static bool g_pins_applied = false;
static bool g_relay_on = false;
static bool g_blue_lit = false;
static bool g_blue_initialized = false;

// 按键消抖与长按状态（50ms 消抖，5s 长按进配网 AP）
static bool g_btn_raw_last = false;
static bool g_btn_stable = false;
static uint32_t g_btn_change_ms = 0;
static uint32_t g_btn_press_start_ms = 0;
static bool g_btn_long_fired = false;

// GPIO 脉冲探测状态
static bool g_probe_active = false;
static int8_t g_probe_pin = -1;
static uint32_t g_probe_end_ms = 0;

static void write_pin_logic(int8_t pin, bool active, bool active_low) {
    if (!plug::is_safe_pin(pin)) return;
    digitalWrite(pin, (active ^ active_low) ? HIGH : LOW);
}

static void configure_input_pin(int8_t pin) {
    if (!plug::is_safe_pin(pin)) return;
    if (pin == 16) {
        pinMode(pin, INPUT);
    } else {
        pinMode(pin, INPUT_PULLUP);
    }
}

static bool is_assigned_output(int8_t pin) {
    return pin >= 0 && (pin == g_pins.relay_pin || pin == g_pins.blue_led_pin || pin == g_pins.red_led_pin);
}

static void restore_pin_after_probe(int8_t pin) {
    if (!plug::is_safe_pin(pin)) return;
    if (pin == g_pins.relay_pin) {
        pinMode(pin, OUTPUT);
        write_pin_logic(pin, g_relay_on, g_pins.relay_active_low);
    } else if (pin == g_pins.red_led_pin) {
        pinMode(pin, OUTPUT);
        write_pin_logic(pin, g_relay_on, g_pins.red_led_active_low);
    } else if (pin == g_pins.blue_led_pin) {
        pinMode(pin, OUTPUT);
        write_pin_logic(pin, g_blue_lit, g_pins.blue_led_active_low);
    } else if (pin == g_pins.button_pin) {
        configure_input_pin(pin);
    } else {
        configure_input_pin(pin);
    }
}

void hardware_apply_pins(const plug::PinConfig& pins, bool relay_on) {
    if (g_probe_active) {
        int8_t old = g_probe_pin;
        g_probe_active = false;
        g_probe_pin = -1;
        configure_input_pin(old);
    }

    // 运行期重配引脚时，把不再承担输出角色的旧输出引脚退回输入，避免原继电器/LED 引脚持续带电锁死。
    if (g_pins_applied) {
        const int8_t old_outputs[3] = { g_pins.relay_pin, g_pins.red_led_pin, g_pins.blue_led_pin };
        for (int8_t p : old_outputs) {
            if (!plug::is_safe_pin(p)) continue;
            if (p != pins.relay_pin && p != pins.red_led_pin && p != pins.blue_led_pin) {
                configure_input_pin(p);
            }
        }
    }

    g_pins = pins;
    g_pins_applied = true;
    g_relay_on = relay_on;
    g_blue_initialized = false;

    if (plug::is_safe_pin(g_pins.relay_pin)) {
        write_pin_logic(g_pins.relay_pin, g_relay_on, g_pins.relay_active_low);
        pinMode(g_pins.relay_pin, OUTPUT);
        write_pin_logic(g_pins.relay_pin, g_relay_on, g_pins.relay_active_low);
    }
    if (plug::is_safe_pin(g_pins.red_led_pin) && g_pins.red_led_pin != g_pins.relay_pin) {
        write_pin_logic(g_pins.red_led_pin, g_relay_on, g_pins.red_led_active_low);
        pinMode(g_pins.red_led_pin, OUTPUT);
        write_pin_logic(g_pins.red_led_pin, g_relay_on, g_pins.red_led_active_low);
    }
    if (plug::is_safe_pin(g_pins.blue_led_pin)) {
        pinMode(g_pins.blue_led_pin, OUTPUT);
        write_pin_logic(g_pins.blue_led_pin, false, g_pins.blue_led_active_low);
    }
    if (plug::is_safe_pin(g_pins.button_pin)) {
        configure_input_pin(g_pins.button_pin);
    }

    g_btn_raw_last = false;
    g_btn_stable = false;
    g_btn_long_fired = false;
}

void hardware_set_relay(bool on) {
    g_relay_on = on;
    if (plug::is_safe_pin(g_pins.relay_pin) && !(g_probe_active && g_probe_pin == g_pins.relay_pin)) {
        write_pin_logic(g_pins.relay_pin, on, g_pins.relay_active_low);
    }
    if (plug::is_safe_pin(g_pins.red_led_pin) && g_pins.red_led_pin != g_pins.relay_pin &&
        !(g_probe_active && g_probe_pin == g_pins.red_led_pin)) {
        write_pin_logic(g_pins.red_led_pin, on, g_pins.red_led_active_low);
    }
}

void hardware_render_blue_led(plug::LedPattern pattern, uint32_t now_ms) {
    if (!plug::is_safe_pin(g_pins.blue_led_pin)) return;
    if (g_probe_active && g_probe_pin == g_pins.blue_led_pin) return;
    bool lit = plug::led_pattern_lit(pattern, now_ms);
    if (!g_blue_initialized || lit != g_blue_lit) {
        g_blue_initialized = true;
        g_blue_lit = lit;
        write_pin_logic(g_pins.blue_led_pin, lit, g_pins.blue_led_active_low);
    }
}

ButtonEvent hardware_poll_button(uint32_t now_ms) {
    if (!plug::is_safe_pin(g_pins.button_pin)) return ButtonEvent::None;
    if (g_probe_active && g_probe_pin == g_pins.button_pin) return ButtonEvent::None;

    bool level = digitalRead(g_pins.button_pin) == HIGH;
    bool pressed = g_pins.button_active_low ? !level : level;

    if (pressed != g_btn_raw_last) {
        g_btn_raw_last = pressed;
        g_btn_change_ms = now_ms;
    }

    if (plug::elapsed_since(now_ms, g_btn_change_ms) >= 50u && pressed != g_btn_stable) {
        g_btn_stable = pressed;
        if (g_btn_stable) {
            g_btn_press_start_ms = now_ms;
            g_btn_long_fired = false;
        } else {
            if (!g_btn_long_fired && plug::elapsed_since(now_ms, g_btn_press_start_ms) >= 50u) {
                return ButtonEvent::ShortPress;
            }
        }
    }

    if (g_btn_stable && !g_btn_long_fired &&
        plug::elapsed_since(now_ms, g_btn_press_start_ms) >= 5000u) {
        g_btn_long_fired = true;
        return ButtonEvent::LongPress;
    }

    return ButtonEvent::None;
}

bool hardware_button_busy(uint32_t now_ms) {
    if (!g_btn_raw_last && !g_btn_stable) return false;
    // 防物理按键卡死长期阻塞网络：最多让路 7 秒（正常长按 5 秒即进 AP）
    if (g_btn_stable && plug::elapsed_since(now_ms, g_btn_press_start_ms) >= 7000u) {
        return false;
    }
    return true;
}

void hardware_read_safe_pins(int8_t levels[plug::kSafePinCount]) {
    for (size_t i = 0; i < plug::kSafePinCount; ++i) {
        int8_t pin = plug::kSafePins[i];
        if (!is_assigned_output(pin) && !(g_probe_active && g_probe_pin == pin)) {
            configure_input_pin(pin);
        }
        levels[i] = digitalRead(pin) == HIGH ? 1 : 0;
    }
}

bool hardware_start_gpio_pulse(int8_t pin, bool high, uint32_t duration_ms, uint32_t now_ms) {
    if (!plug::is_safe_pin(pin)) return false;
    if (duration_ms < 200u) duration_ms = 200u;
    if (duration_ms > 10000u) duration_ms = 10000u;

    if (g_probe_active && g_probe_pin != pin) {
        restore_pin_after_probe(g_probe_pin);
    }

    pinMode(pin, OUTPUT);
    digitalWrite(pin, high ? HIGH : LOW);
    g_probe_active = true;
    g_probe_pin = pin;
    g_probe_end_ms = now_ms + duration_ms;
    return true;
}

void hardware_tick_gpio_pulse(uint32_t now_ms) {
    if (!g_probe_active) return;
    if (static_cast<int32_t>(now_ms - g_probe_end_ms) >= 0) {
        int8_t pin = g_probe_pin;
        g_probe_active = false;
        g_probe_pin = -1;
        restore_pin_after_probe(pin);
    }
}

bool hardware_gpio_pulse_active() {
    return g_probe_active;
}
