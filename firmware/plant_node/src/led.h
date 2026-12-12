#pragma once
#include <Arduino.h>
#include "aqua_model.h"
#include "led_engine.h"

struct LedTouchOverlay {
    bool holding = false;
    bool prompting_at_press = false;
    aqua::HoldIntent hold_intent = aqua::HoldIntent::None;
    float morph_progress = 0.f;
};

void led_init();
void led_trigger_temp_flash(float water_temp, bool water_temp_ok);
void led_trigger_effect(aqua::led::EffectKind effect);
void led_update(bool prompting, float water_temp, bool water_temp_ok, const LedTouchOverlay& touch);
