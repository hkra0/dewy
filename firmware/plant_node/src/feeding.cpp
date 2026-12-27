#include "feeding.h"
#include "config.h"
#include "led.h"
#include "maintenance.h"
#include "temperature_alarm.h"
#include <Preferences.h>
#include <ArduinoJson.h>
#include <time.h>

static aqua::Feeding policy;
static aqua::Touch touch;
static FeedingState view;
static LedTouchOverlay touch_overlay{};
static uint32_t checkpoint=0;
static float saved_score=0;
static bool legacy_pending=false;
static FeedingRemoteCommand pending_cmd{};
static bool was_holding=false;
static bool latched_prompting=false;
static aqua::HoldIntent latched_intent=aqua::HoldIntent::None;

static void save_state() {
    auto& r=policy.state;
    StaticJsonDocument<1024> d;
    d["version"]=2; d["score"]=r.score; d["evaluated"]=r.evaluated;
    d["action_date"]=r.action_date; d["next_date"]=r.next_date;
    d["fed_utc"]=r.fed_utc; d["action"]=int(r.action); d["due"]=r.due;
    d["meals_fed"]=r.meals_fed; d["meals_skipped"]=r.meals_skipped;
    d["legacy_pending"]=legacy_pending;
    d["has_before"]=policy.hasBefore;
    if(policy.hasBefore) {
        auto b=d.createNestedObject("before");
        b["score"]=policy.before.score; b["evaluated"]=policy.before.evaluated;
        b["action_date"]=policy.before.action_date; b["next_date"]=policy.before.next_date;
        b["fed_utc"]=policy.before.fed_utc; b["action"]=int(policy.before.action);
        b["due"]=policy.before.due;
        b["meals_fed"]=policy.before.meals_fed; b["meals_skipped"]=policy.before.meals_skipped;
    }
    String json; serializeJson(d,json);
    Preferences p; p.begin("feed_st",false); p.putString("v2",json); p.end();
    policy.dirty=false; checkpoint=millis(); saved_score=r.score;
}

void feeding_init() {
    pinMode(TOUCH_PIN,INPUT);
    Preferences p; p.begin("feed_st",true); String json=p.getString("v2",""); p.end();
    StaticJsonDocument<1024> d;
    if(!deserializeJson(d,json) && d["version"]==2) {
        auto& r=policy.state;
        r.score=d["score"] | 0.f; r.evaluated=d["evaluated"] | 0;
        r.action_date=d["action_date"] | 0; r.next_date=d["next_date"] | 0;
        r.fed_utc=d["fed_utc"].as<int64_t>(); r.action=aqua::Action(d["action"] | 0);
        r.due=d["due"] | false; saved_score=r.score;
        r.meals_fed=d["meals_fed"] | (r.action==aqua::Action::Fed ? 1 : 0);
        r.meals_skipped=d["meals_skipped"] | (r.action==aqua::Action::Skipped ? 1 : 0);
        legacy_pending=d["legacy_pending"] | false;
        policy.hasBefore=d["has_before"] | false;
        if(policy.hasBefore && d["before"].is<JsonObject>()) {
            JsonObject b=d["before"].as<JsonObject>();
            policy.before.score=b["score"] | 0.f; policy.before.evaluated=b["evaluated"] | 0;
            policy.before.action_date=b["action_date"] | 0; policy.before.next_date=b["next_date"] | 0;
            policy.before.fed_utc=b["fed_utc"].as<int64_t>();
            policy.before.action=aqua::Action(b["action"] | 0);
            policy.before.due=b["due"] | false;
            policy.before.meals_fed=b["meals_fed"] | 0;
            policy.before.meals_skipped=b["meals_skipped"] | 0;
        } else {
            policy.hasBefore=false;
        }
    } else {
        // A yearless legacy record cannot establish a real feeding timestamp.
        // Suppress one day's reminder conservatively, retaining the original keys.
        p.begin("feed_st",true);
        legacy_pending=p.getBool("is_fed",false) || p.getBool("is_skip",false);
        p.end();
        save_state();
    }
    temperature_alarm_init();
}

void feeding_remote_command(const FeedingRemoteCommand& cmd) {
    if(!cmd.action[0]) return;
    pending_cmd=cmd;
    pending_cmd.action[sizeof(pending_cmd.action)-1]='\0';
}

FeedingState feeding_get_state() { return view; }
LedTouchOverlay feeding_get_touch_overlay() { return touch_overlay; }

void feeding_update(const aqua::Sample& s) {
    const auto n=local_time_now();
    if(legacy_pending && n.date) {
        policy.state.action=aqua::Action::Skipped; policy.state.action_date=n.date;
        policy.state.next_date=n.tomorrow; policy.state.evaluated=n.date; policy.state.due=false;
        policy.dirty=true; legacy_pending=false;
    }
    policy.sample(rtConfig,n,s);
    policy.tick(rtConfig,n,s);

    const auto alarm=temperature_alarms.showing(n);
    const auto liveIntent=aqua::resolve_hold_intent(policy,rtConfig,n,s,FEED_CANCEL_WINDOW_MS);
    const bool longAllowed=was_holding ? (latched_intent!=aqua::HoldIntent::None)
                                       : (liveIntent!=aqua::HoldIntent::None);

    auto gesture=touch.update(digitalRead(TOUCH_PIN)==HIGH,n.ms,alarm!=aqua::None,longAllowed);
    bool nowHolding=touch.holding();
    if(nowHolding && !was_holding) {
        latched_prompting=policy.prompting(rtConfig,n,s);
        latched_intent=liveIntent;
    }
    was_holding=nowHolding;

    if(gesture==aqua::Touch::Acknowledge) {
        temperature_alarms.silence(alarm,n);
        touch.armCooldown(n.ms,TOUCH_COOLDOWN_MS);
        led_trigger_effect(aqua::led::EffectKind::AlarmAck);
    } else if(gesture==aqua::Touch::Short) {
        // Short tap only confirms feeding when the reminder breathing light is active;
        // when the LED is dark, short tap is strictly a safe, read-only water-temp view.
        if(latched_prompting && policy.prompting(rtConfig,n,s) && policy.canFeed(rtConfig,n,s)) {
            policy.feed(rtConfig,n);
            touch.armCooldown(n.ms,TOUCH_COOLDOWN_MS);
            led_trigger_effect(aqua::led::EffectKind::FeedConfirm);
        } else {
            led_trigger_temp_flash(s.value,s.valid);
        }
    } else if(gesture==aqua::Touch::Long) {
        if(latched_intent==aqua::HoldIntent::Skip) {
            if(policy.prompting(rtConfig,n,s)) {
                policy.skip(rtConfig,n);
                touch.armCooldown(n.ms,TOUCH_COOLDOWN_MS);
                led_trigger_effect(aqua::led::EffectKind::SkipConfirm);
            }
        } else if(latched_intent==aqua::HoldIntent::Feed) {
            if(policy.canFeed(rtConfig,n,s)) {
                policy.feed(rtConfig,n);
                touch.armCooldown(n.ms,TOUCH_COOLDOWN_MS);
                led_trigger_effect(aqua::led::EffectKind::FeedLongConfirm);
            }
        } else if(latched_intent==aqua::HoldIntent::Undo) {
            if(policy.undoToday(rtConfig,n)) {
                policy.tick(rtConfig,n,s);
                touch.armCooldown(n.ms,TOUCH_COOLDOWN_MS);
                led_trigger_effect(aqua::led::EffectKind::UndoLongConfirm);
            }
        }
    }
    // Touch::Cancelled intentionally performs no write; LedEngine glides smoothly back to idle/breath.

    if(pending_cmd.action[0]) {
        if(strcmp(pending_cmd.action,"feed")==0) {
            if(policy.canFeed(rtConfig,n,s)) {
                policy.feed(rtConfig,n);
                led_trigger_effect(aqua::led::EffectKind::FeedConfirm);
            }
        } else if(strcmp(pending_cmd.action,"skip")==0) {
            if(policy.prompting(rtConfig,n,s)) {
                policy.skip(rtConfig,n);
                led_trigger_effect(aqua::led::EffectKind::SkipConfirm);
            }
        } else if(strcmp(pending_cmd.action,"undo")==0) {
            if(policy.undoToday(rtConfig,n)) {
                policy.tick(rtConfig,n,s);
                led_trigger_effect(aqua::led::EffectKind::UndoConfirm);
            }
        } else if(strcmp(pending_cmd.action,"set_state")==0) {
            if(policy.correctFed(rtConfig,n,pending_cmd.action_date,pending_cmd.fed_utc,pending_cmd.score)) {
                policy.tick(rtConfig,n,s);
                RemoteSerial.printf("Feeding corrected: date=%d fed_utc=%lld score=%.2f status=%s\n",
                                    policy.state.action_date,
                                    static_cast<long long>(policy.state.fed_utc),
                                    policy.state.score,
                                    policy.status(rtConfig,n,s));
            } else {
                RemoteSerial.printf("Feeding correction rejected: date=%d score=%.2f\n",
                                    pending_cmd.action_date, pending_cmd.score);
            }
        }
        pending_cmd=FeedingRemoteCommand{};
    }

    touch_overlay.holding=nowHolding;
    touch_overlay.prompting_at_press=latched_prompting;
    touch_overlay.hold_intent=nowHolding ? latched_intent : aqua::HoldIntent::None;
    touch_overlay.morph_progress=nowHolding ? touch.morphProgress(n.ms) : 0.f;

    if(policy.dirty || (uint32_t(n.ms-checkpoint)>=1800000 && policy.state.score!=saved_score)) save_state();
    temperature_alarm_save();
    view.status=policy.status(rtConfig,n,s); view.score=policy.state.score;
    view.next_date=policy.state.next_date; view.prompting=policy.prompting(rtConfig,n,s);
    view.meals_target=rtConfig.effectiveMeals();
    view.meals_fed=(n.date && policy.state.action_date==n.date) ? policy.state.meals_fed : 0;
    view.meals_skipped=(n.date && policy.state.action_date==n.date) ? policy.state.meals_skipped : 0;
    int nextMin=policy.nextMealMinute(rtConfig,n);
    static int cachedNextMin=-2;
    if(nextMin!=cachedNextMin) {
        cachedNextMin=nextMin;
        if(nextMin>=0) {
            char buf[8]; snprintf(buf,sizeof(buf),"%02d:%02d",nextMin/60,nextMin%60);
            view.next_meal_time=buf;
        } else {
            view.next_meal_time="";
        }
    }
    view.is_fed=n.date && policy.state.action_date==n.date && (view.meals_fed>0 || policy.state.action==aqua::Action::Fed);
    static int64_t cachedFedUtc=-1;
    if(policy.state.fed_utc!=cachedFedUtc) {
        cachedFedUtc=policy.state.fed_utc;
        if(policy.state.fed_utc) {
            time_t epoch=policy.state.fed_utc; tm t; localtime_r(&epoch,&t);
            char text[24]; strftime(text,sizeof(text),"%Y-%m-%d %H:%M",&t); view.fed_time=text;
        } else {
            view.fed_time="";
        }
    }
}
