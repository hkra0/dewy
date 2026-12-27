#pragma once
#include <Arduino.h>
#include "aqua_model.h"
#include "led.h"

struct FeedingState {
    bool is_fed=false;
    String fed_time;
    const char* status="time_pending";
    float score=0;
    int next_date=0;
    bool prompting=false;
    int meals_fed=0, meals_skipped=0, meals_target=1;
    String next_meal_time;
};

struct FeedingRemoteCommand {
    char action[16]{};
    int action_date=0;
    int64_t fed_utc=0;
    float score=0.f;
};

void feeding_init();
void feeding_update(const aqua::Sample& sample);
void feeding_remote_command(const FeedingRemoteCommand& cmd);
FeedingState feeding_get_state();
LedTouchOverlay feeding_get_touch_overlay();
