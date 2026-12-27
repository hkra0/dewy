#include "maintenance.h"
#include "led.h"
#include "config.h"
#include "temperature_alarm.h"
#include <FastLED.h>

static CRGB leds[NUM_LEDS];
static aqua::led::Engine engine;

void led_init() {
    FastLED.addLeds<WS2812B, WS2812B_PIN, GRB>(leds, NUM_LEDS);
    // Keep FastLED at full 8-bit scale and disable its internal dither (which is a no-op at 255);
    // aqua::led::Engine performs floating-point Gamma 2.2 + white balance + Sigma-Delta dithering.
    FastLED.setBrightness(255);
    FastLED.setDither(DISABLE_DITHER);
    leds[0] = CRGB::Black;
    FastLED.show();
    RemoteSerial.println("💡 WS2812B RGB 灯初始化成功 (Oklab 物理动效 + Sigma-Delta 时间抖动)");
}

void led_trigger_temp_flash(float water_temp, bool water_temp_ok) {
    engine.trigger_temp_preview(millis(), rtConfig, water_temp, water_temp_ok);
}

void led_trigger_effect(aqua::led::EffectKind effect) {
    engine.trigger_effect(effect, millis());
}

void led_update(bool prompting, float water_temp, bool water_temp_ok, const LedTouchOverlay& touch) {
    aqua::led::Inputs in;
    in.now_ms = millis();
    in.alarm = temperature_alarms.showing(local_time_now());
    in.prompting = touch.holding ? touch.prompting_at_press : prompting;
    in.holding = touch.holding;
    in.hold_intent = touch.hold_intent;
    in.morph_progress = touch.morph_progress;
    in.water_temp = water_temp;
    in.water_temp_ok = water_temp_ok;

    auto out = engine.render(in, rtConfig);
    static uint8_t lastR = 255, lastG = 255, lastB = 255;
    static uint32_t lastShowMs = 0;
    // Skip redundant WS2812B RMT/interrupt-disabled refreshes when color is unchanged (e.g. steady black).
    if (out.r != lastR || out.g != lastG || out.b != lastB || uint32_t(in.now_ms - lastShowMs) >= 1000UL) {
        leds[0] = CRGB(out.r, out.g, out.b);
        FastLED.show();
        lastR = out.r;
        lastG = out.g;
        lastB = out.b;
        lastShowMs = in.now_ms;
    }
}
