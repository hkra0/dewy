#include <unity.h>
#include "aqua_model.h"
#include "config_protocol.h"
#include "led_engine.h"
using namespace aqua;
void setUp() {}
void tearDown() {}
static Time at(uint32_t sec) {
    Time n; n.ms=sec*1000; n.utc=1704067200+sec;
    unsigned days=(sec+7*3600)/86400;
    n.date=20260101+days; n.tomorrow=n.date+1; n.hour=((sec/3600)+7)%24; return n;
}
static Sample good(float t) { Sample s; s.value=t; s.valid=true; s.fresh=true; return s; }
static void advance(Feeding& f,const Config& c,float temp,unsigned seconds) {
    for(unsigned t=0;t<=seconds;t+=5) { auto n=at(t); auto s=good(temp); f.sample(c,n,s); f.tick(c,n,s); }
}
void cool_third_morning() {
    Config c; c.low_alarm_enabled=false; c.accumulation=true; Feeding f; f.feed(at(0));
    advance(f,c,13.5f,86400);
    TEST_ASSERT_FALSE(f.state.due); TEST_ASSERT_FLOAT_WITHIN(.1f,54,f.state.score);
    advance(f,c,13.5f,86400); // Restarting a sample stream must not fill an unknown gap.
    TEST_ASSERT_FALSE(f.state.due);
    Feeding next; next.feed(at(0)); advance(next,c,13.5f,172800);
    TEST_ASSERT_TRUE(next.state.due); TEST_ASSERT_EQUAL(20260103,next.state.evaluated);
}
void warm_next_morning() {
    Config c; c.low_alarm_enabled=false; c.accumulation=true; Feeding f; f.feed(at(0)); advance(f,c,18.6f,86400);
    TEST_ASSERT_TRUE(f.state.due);
    Feeding slow; slow.feed(at(0)); advance(slow,c,13.5f,120000);
    TEST_ASSERT_FALSE(slow.state.due); // No afternoon re-evaluation.
}
void skip_dates_and_auto_skip() {
    Config c; c.low_alarm_enabled=false; Feeding f; auto s=good(22); f.state.score=110;
    f.tick(c,at(0),s); f.skip(c,at(0));
    TEST_ASSERT_EQUAL(20260102,f.state.next_date); TEST_ASSERT_FLOAT_WITHIN(.01,110,f.state.score);
    auto tomorrow=at(86400); f.tick(c,tomorrow,s); TEST_ASSERT_TRUE(f.state.due);
    f.tick(c,at(86400+14*3600),s);
    TEST_ASSERT_EQUAL(20260103,f.state.next_date); TEST_ASSERT_FALSE(f.state.due);
    f.tick(c,at(172800),good(8)); TEST_ASSERT_FALSE(f.state.due);
    f.tick(c,at(172805),good(22)); TEST_ASSERT_TRUE(f.state.due);
}
void undo_restores_progress_and_record() {
    Config c; c.low_alarm_enabled=false; Feeding f; f.state.score=105; f.state.fed_utc=123;
    f.sample(c,at(0),good(22)); f.feed(at(0)); f.sample(c,at(5),good(22)); f.undo(at(6));
    TEST_ASSERT_FLOAT_WITHIN(.001,105+5.f*5/3600,f.state.score);
    TEST_ASSERT_EQUAL_INT64(123,f.state.fed_utc);
    f.skip(c,at(10)); f.undo(at(15)); TEST_ASSERT_EQUAL(Action::Waiting,f.state.action);
    f.feed(at(20)); f.undo(at(31)); TEST_ASSERT_EQUAL(Action::Fed,f.state.action);
}
void invalid_cache_gap_and_boundaries() {
    Config c; c.low_alarm_enabled=false; Feeding f; auto s=good(22); f.sample(c,at(0),s);
    s.fresh=false; f.sample(c,at(5),s); TEST_ASSERT_EQUAL_FLOAT(0,f.state.score);
    f.sample(c,at(100),good(22)); TEST_ASSERT_EQUAL_FLOAT(0,f.state.score);
    f.sample(c,at(105),good(31.5f)); TEST_ASSERT_EQUAL_FLOAT(0,f.state.score);
    f.sample(c,at(110),good(8)); TEST_ASSERT_EQUAL_FLOAT(0,f.state.score);
    TEST_ASSERT_EQUAL_FLOAT(0,c.rate(31.5f)); TEST_ASSERT_EQUAL_FLOAT(1.5,c.rate(10));
    TEST_ASSERT_EQUAL_FLOAT(2.25,c.rate(12.5)); TEST_ASSERT_EQUAL_FLOAT(4.6,c.rate(15)); TEST_ASSERT_EQUAL_FLOAT(5,c.rate(20));
    Sample bad; f.tick(c,at(0),bad); TEST_ASSERT_FALSE(f.state.due);
}
void alarm_hysteresis_silence_priority() {
    Config c; c.low_alarm_enabled=false; Alarms a; auto s=good(33);
    for(unsigned t=0;t<=10;t+=5) a.sample(c,at(t),s);
    TEST_ASSERT_EQUAL(High,a.showing(at(10))); auto id=a.events[High].id;
    a.silence(High,at(11)); TEST_ASSERT_TRUE(a.events[High].active);
    TEST_ASSERT_EQUAL(None,a.showing(at(12)));
    a.tick(at(21611)); TEST_ASSERT_EQUAL(High,a.showing(at(21611)));
    a.tick(at(22511)); TEST_ASSERT_EQUAL(None,a.showing(at(22511)));
    for(unsigned t=22520;t<=22530;t+=5) a.sample(c,at(t),good(31.8));
    TEST_ASSERT_EQUAL(id,a.events[High].id); TEST_ASSERT_TRUE(a.events[High].active);
    for(unsigned t=22535;t<=22545;t+=5) a.sample(c,at(t),good(31));
    TEST_ASSERT_FALSE(a.events[High].active);
    for(unsigned t=22550;t<=22560;t+=5) a.sample(c,at(t),s);
    TEST_ASSERT_EQUAL(id+1,a.events[High].id);
    Sample bad;
    for(unsigned t=22565;t<=22600;t+=5) a.sample(c,at(t),bad);
    TEST_ASSERT_EQUAL(Probe,a.showing(at(22600)));
    for(unsigned t=22605;t<=22615;t+=5) a.sample(c,at(t),s);
    TEST_ASSERT_FALSE(a.events[Probe].active);
}
void temperature_window_and_gap() {
    Config c; c.low_alarm_enabled=false; c.low_alarm_enabled=false; Alarms stable,rise,gap;
    for(unsigned t=0;t<=1840;t+=5) {
        stable.sample(c,at(t),good(20));
        rise.sample(c,at(t),good(20+t*2.5f/1800));
        if(t<900 || t>1000) gap.sample(c,at(t),good(20+t*2.5f/1800));
        if(t<1800) TEST_ASSERT_FALSE(rise.events[Change].active);
    }
    TEST_ASSERT_FALSE(stable.events[Change].active);
    TEST_ASSERT_TRUE(rise.events[Change].active); TEST_ASSERT_EQUAL(1,rise.direction);
    TEST_ASSERT_FALSE(gap.events[Change].active);
}
void release_only_gestures_and_rollover() {
    Touch t; uint32_t start=0xfffffff0u;
    TEST_ASSERT_EQUAL(Touch::NoGesture,t.update(true,start,true));
    TEST_ASSERT_EQUAL(Touch::NoGesture,t.update(true,start+80,true));
    TEST_ASSERT_EQUAL(Touch::NoGesture,t.update(false,start+2000,false));
    TEST_ASSERT_EQUAL(Touch::Acknowledge,t.update(false,start+2080,false));
    // Long press fires as soon as held >= 1800 ms (before release), and release emits nothing.
    TEST_ASSERT_EQUAL(Touch::NoGesture,t.update(true,3000,false));
    TEST_ASSERT_EQUAL(Touch::NoGesture,t.update(true,3080,false));
    TEST_ASSERT_TRUE(t.holding());
    TEST_ASSERT_FLOAT_WITHIN(.001f,0.f,t.morphProgress(3580)); // 500 ms: morph begins
    TEST_ASSERT_FLOAT_WITHIN(.01f,0.5f,t.morphProgress(4230)); // 1150 ms: halfway to 1800 ms
    TEST_ASSERT_EQUAL(Touch::NoGesture,t.update(true,4879,false));
    TEST_ASSERT_EQUAL(Touch::Long,t.update(true,4880,false));
    TEST_ASSERT_FALSE(t.holding());
    TEST_ASSERT_EQUAL(Touch::NoGesture,t.update(true,5200,false));
    TEST_ASSERT_EQUAL(Touch::NoGesture,t.update(false,5200,false));
    TEST_ASSERT_EQUAL(Touch::NoGesture,t.update(false,5280,false));
    // Brief <80 ms capacitive brush is filtered out.
    TEST_ASSERT_EQUAL(Touch::NoGesture,t.update(true,6000,false));
    TEST_ASSERT_EQUAL(Touch::NoGesture,t.update(true,6079,false));
    TEST_ASSERT_EQUAL(Touch::NoGesture,t.update(false,6079,false));
    TEST_ASSERT_EQUAL(Touch::NoGesture,t.update(false,6200,false));
    // Clean short tap (< 500 ms held) emits Short on release.
    t.update(true,7000,false); t.update(true,7080,false);
    t.update(false,7280,false);
    TEST_ASSERT_EQUAL(Touch::Short,t.update(false,7360,false));
    // Releasing inside regret window (500..1800 ms, e.g. 1600 ms) emits Cancelled, never Short or Long.
    t.update(true,8000,false); t.update(true,8080,false);
    TEST_ASSERT_EQUAL(Touch::NoGesture,t.update(true,9680,false));
    t.update(false,9680,false);
    TEST_ASSERT_EQUAL(Touch::Cancelled,t.update(false,9760,false));
    // Cooldown suppresses bounces for 900 ms and expires cleanly.
    t.armCooldown(9760,900);
    t.update(true,9900,false); t.update(true,10000,false);
    TEST_ASSERT_FALSE(t.holding());
    t.update(false,10100,false);
    t.update(true,10700,false); t.update(true,10780,false);
    TEST_ASSERT_TRUE(t.holding());
    // When longAllowed=false, holding past 1800 ms does not fire Long.
    TEST_ASSERT_EQUAL(Touch::NoGesture,t.update(true,13000,false,false));
    t.update(false,13100,false,false);
    TEST_ASSERT_EQUAL(Touch::Cancelled,t.update(false,13180,false,false));
}
void restart_year_and_clock_correction() {
    Config c; c.low_alarm_enabled=false; Feeding f; Time n=at(0); n.date=20261231; n.tomorrow=20270101;
    f.tick(c,n,good(20)); f.skip(c,n);
    Feeding restored; restored.state=f.state;
    restored.tick(c,n,good(20)); TEST_ASSERT_FALSE(restored.state.due);
    Time unsynced; restored.tick(c,unsynced,good(20)); TEST_ASSERT_FALSE(restored.state.due);
    n.date=20270101; n.tomorrow=20270102; restored.tick(c,n,good(20)); TEST_ASSERT_TRUE(restored.state.due);
    n.date=20261230; restored.tick(c,n,good(20));
    TEST_ASSERT_EQUAL(20270101,restored.state.evaluated);
    Alarms a; a.events[High].active=true; a.events[High].silenced=true;
    TEST_ASSERT_EQUAL(None,a.showing(unsynced)); a.tick(at(1));
    TEST_ASSERT_GREATER_THAN_INT64(at(1).utc,a.events[High].silent_until);
}
void probe_quality_cache_and_first_sample() {
    ProbeQuality p;
    TEST_ASSERT_FALSE(p.snapshot(0).valid);
    TEST_ASSERT_FALSE(p.snapshot(749).valid);
    TEST_ASSERT_FALSE(p.converted(85,750).valid);
    auto s=p.converted(22,5750); TEST_ASSERT_TRUE(s.valid); TEST_ASSERT_TRUE(s.fresh);
    s=p.converted(-127,10750); TEST_ASSERT_TRUE(s.valid); TEST_ASSERT_FALSE(s.fresh);
    TEST_ASSERT_FALSE(p.snapshot(20751).valid);
    p.converted(-127,15750); TEST_ASSERT_FALSE(p.converted(-127,20750).valid);
    TEST_ASSERT_TRUE(p.converted(23,25750).valid);
    ProbeQuality wrap; wrap.converted(20,0xfffffff0u);
    TEST_ASSERT_TRUE(wrap.snapshot(2000).valid);
    TEST_ASSERT_FALSE(wrap.snapshot(20000).valid);
}
void config_constraints() {
    Config c; c.low_alarm_enabled=false; TEST_ASSERT_TRUE(c.valid()); c.start_hour=c.end_hour; TEST_ASSERT_FALSE(c.valid());
    c=Config{}; c.feed_max_temp=40; TEST_ASSERT_FALSE(c.valid());
    c=Config{}; c.score_cap=99; TEST_ASSERT_FALSE(c.valid());
}
void legacy_migration_is_always_valid() {
    // 实测场景：旧版报警上限 30，新字段 feed_max_temp 默认 31.5，曾导致整包拒收
    Config c=legacy_config(30,10,7);
    TEST_ASSERT_TRUE(c.valid()); TEST_ASSERT_EQUAL_FLOAT(30,c.feed_max_temp);
    TEST_ASSERT_EQUAL_FLOAT(30,c.temp_alarm_high); TEST_ASSERT_EQUAL_FLOAT(10,c.temp_alarm_low); TEST_ASSERT_EQUAL(7,c.start_hour);
    // 迁移后，只带旧三项的推送也能通过
    Config out; std::string error;
    TEST_ASSERT_TRUE(parse_config("{\"temp_alarm_high\":30,\"temp_alarm_low\":10,\"feed_start_hour\":7}",c,out,error));
    // 默认上限不受影响
    TEST_ASSERT_EQUAL_FLOAT(31.5f,legacy_config(32,18,7).feed_max_temp);
    // 旧值本身无法组成合法配置：退回默认报警阈值，保留整点
    c=legacy_config(15,10,8); TEST_ASSERT_TRUE(c.valid()); TEST_ASSERT_EQUAL(8,c.start_hour);
    TEST_ASSERT_EQUAL_FLOAT(32,c.temp_alarm_high);
    c=legacy_config(30,35,7); TEST_ASSERT_TRUE(c.valid());
    c=legacy_config(30,10,40); TEST_ASSERT_TRUE(c.valid()); TEST_ASSERT_EQUAL(7,c.start_hour);
}
void config_protocol_is_atomic_and_replay_stable() {
    Config old, out=old; std::string error;
    TEST_ASSERT_FALSE(parse_config("{\"temp_alarm_high\":35,\"feed_start_hour\":22}",old,out,error));
    TEST_ASSERT_EQUAL_FLOAT(old.temp_alarm_high,out.temp_alarm_high);
    TEST_ASSERT_FALSE(parse_config("{\"low_alarm_enabled\":1}",old,out,error));
    TEST_ASSERT_FALSE(parse_config("{\"feeding_mode\":\"unknown\"}",old,out,error));
    TEST_ASSERT_FALSE(parse_config("{\"feed_start_hour\":7.5}",old,out,error));
    TEST_ASSERT_FALSE(parse_config("[]",old,out,error));
    TEST_ASSERT_FALSE(parse_config(std::string(2048,' '),old,out,error));
    TEST_ASSERT_TRUE(parse_config("{\"feed_reset_hour\":9}",old,out,error));
    TEST_ASSERT_EQUAL(9,out.start_hour);
    auto replay=config_values(out); Config restored;
    TEST_ASSERT_TRUE(parse_config(replay,out,restored,error));
    TEST_ASSERT_TRUE(replay==config_values(restored));
    TEST_ASSERT_LESS_THAN(2048,replay.size());
    TEST_ASSERT_TRUE(parse_config("{\"feeding_mode\":\"temperature_accumulation\",\"low_alarm_enabled\":false}",old,out,error));
    TEST_ASSERT_TRUE(out.accumulation); TEST_ASSERT_FALSE(out.low_alarm_enabled);
}
void active_alarm_pause_and_low_alarm() {
    Config c; Feeding f; auto n=at(0); auto s=good(20); s.pause=Sample::Hot;
    f.tick(c,n,s); TEST_ASSERT_FALSE(f.state.due);
    f.sample(c,n,s); n=at(5); f.sample(c,n,s); TEST_ASSERT_EQUAL_FLOAT(0,f.state.score);
    TEST_ASSERT_EQUAL_STRING("hot_pause",f.status(c,n,s));
    s.pause=Sample::Fault; TEST_ASSERT_EQUAL_STRING("probe_fault",f.status(c,n,s));
    Alarms alarms;
    for(unsigned t=0;t<=10;t+=5) alarms.sample(c,at(t),good(17));
    TEST_ASSERT_EQUAL(Low,alarms.showing(at(10)));
    TEST_ASSERT_FALSE(f.allowed(c,good(17)));
    c.low_alarm_enabled=false; TEST_ASSERT_TRUE(f.allowed(c,good(17)));
}
#include "boot_health.h"
void ota_trial_requires_stability_and_live_main_loop() {
    maintenance::BootHealth health;
    health.loops=500; health.lastLoop=29999;
    TEST_ASSERT_FALSE(health.ready(29999));
    health.lastLoop=30000;
    TEST_ASSERT_TRUE(health.ready(30000));
    TEST_ASSERT_FALSE(health.ready(32000));
    health.loops=99; health.lastLoop=32000;
    TEST_ASSERT_FALSE(health.ready(32000));
    health.loops=0;
    TEST_ASSERT_EQUAL_STRING("",health.failure(119999));
    TEST_ASSERT_EQUAL_STRING("setup_incomplete",health.failure(120000));
    health.loops=200;
    TEST_ASSERT_EQUAL_STRING("main_loop_stalled",health.failure(120000));
    health.lastLoop=119999;
    TEST_ASSERT_EQUAL_STRING("confirmation_timeout",health.failure(120000));
    // Evaluating failureAtDeadline at 115s with a live main loop records confirmation_timeout, not main_loop_stalled.
    health.lastLoop=115000;
    TEST_ASSERT_EQUAL_STRING("confirmation_timeout",health.failureAtDeadline(115001));
    health.lastLoop=112000;
    TEST_ASSERT_EQUAL_STRING("main_loop_stalled",health.failureAtDeadline(115001));
    health.started=0xfffffff0u; health.lastLoop=30000-16;
    TEST_ASSERT_TRUE(health.ready(30000-16));
}
void remote_feed_and_same_day_undo() {
    Config c; c.low_alarm_enabled=false; Feeding f; auto s=good(22);
    f.state.score=105; f.state.fed_utc=999;
    f.tick(c,at(0),s);
    TEST_ASSERT_TRUE(f.canFeed(c,at(0),s));
    TEST_ASSERT_FALSE(f.canFeed(c,at(0),good(8)));
    f.sample(c,at(0),s);
    f.feed(at(0));
    TEST_ASSERT_EQUAL_STRING("fed",f.status(c,at(0),s));
    TEST_ASSERT_FALSE(f.canFeed(c,at(60),s));
    // Same-day undo works long after the 10-second touch window.
    f.sample(c,at(5),s);
    TEST_ASSERT_FALSE(f.canUndo(3600000));
    TEST_ASSERT_TRUE(f.canUndoToday(at(3600)));
    TEST_ASSERT_TRUE(f.undoToday(c,at(3600)));
    TEST_ASSERT_EQUAL_INT64(999,f.state.fed_utc);
    TEST_ASSERT_FLOAT_WITHIN(.001,105+5.f*5/3600,f.state.score);
    TEST_ASSERT_EQUAL_STRING("due",f.status(c,at(3600),s));
    // Auto-skip after end_hour can also be undone without immediately re-skipping.
    f.tick(c,at(14*3600),s);
    TEST_ASSERT_EQUAL_STRING("skipped",f.status(c,at(14*3600),s));
    TEST_ASSERT_TRUE(f.undoToday(c,at(14*3600+60)));
    f.tick(c,at(14*3600+60),s);
    TEST_ASSERT_EQUAL_STRING("waiting",f.status(c,at(14*3600+60),s));
    // Cannot undo yesterday's record.
    f.feed(at(0));
    TEST_ASSERT_FALSE(f.canUndoToday(at(86400)));
    TEST_ASSERT_FALSE(f.undoToday(c,at(86400)));
    // Fallback undo when upgraded from old NVS without `before`.
    Feeding legacy; legacy.state.action=Action::Fed; legacy.state.action_date=at(0).date;
    legacy.state.next_date=at(0).tomorrow; legacy.state.fed_utc=at(0).utc; legacy.hasBefore=false;
    TEST_ASSERT_TRUE(legacy.undoToday(c,at(100)));
    legacy.tick(c,at(100),s);
    TEST_ASSERT_EQUAL_INT64(0,legacy.state.fed_utc);
    TEST_ASSERT_EQUAL_STRING("due",legacy.status(c,at(100),s));
}
void fixed_interval_days_and_multi_meal() {
    TEST_ASSERT_EQUAL(20270102, add_days(20261231, 2));
    TEST_ASSERT_EQUAL(20280301, add_days(20280228, 2));
    // Every 2 days fixed interval
    Config c; c.low_alarm_enabled=false; c.accumulation=false; c.interval_days=2;
    Feeding f; auto s=good(22);
    f.tick(c,at(0),s); TEST_ASSERT_TRUE(f.state.due);
    f.feed(c,at(0)); TEST_ASSERT_EQUAL(20260103, f.state.next_date);
    f.tick(c,at(86400),s); TEST_ASSERT_FALSE(f.state.due);
    f.tick(c,at(172800),s); TEST_ASSERT_TRUE(f.state.due);
    // 3 meals per day within 07:00-21:00 -> 07:00 (420), 11:40 (700), 16:20 (980)
    Config m; m.low_alarm_enabled=false; m.accumulation=false; m.interval_days=1; m.meals_per_day=3;
    Feeding mf;
    Time t1=at(0); t1.hour=7; t1.minute=0;
    mf.tick(m,t1,s); TEST_ASSERT_EQUAL_STRING("due",mf.status(m,t1,s));
    mf.feed(m,t1); TEST_ASSERT_EQUAL(1,mf.state.meals_fed);
    TEST_ASSERT_EQUAL_STRING("waiting",mf.status(m,t1,s));
    TEST_ASSERT_EQUAL(700,mf.nextMealMinute(m,t1));
    Time t2=t1; t2.hour=11; t2.minute=39;
    mf.tick(m,t2,s); TEST_ASSERT_EQUAL_STRING("waiting",mf.status(m,t2,s));
    t2.minute=40;
    mf.tick(m,t2,s); TEST_ASSERT_EQUAL_STRING("due",mf.status(m,t2,s));
    mf.skip(m,t2); TEST_ASSERT_EQUAL(1,mf.state.meals_skipped);
    TEST_ASSERT_EQUAL(980,mf.nextMealMinute(m,t2));
    Time t3=t1; t3.hour=16; t3.minute=20;
    mf.tick(m,t3,s); TEST_ASSERT_EQUAL_STRING("due",mf.status(m,t3,s));
    mf.feed(m,t3); TEST_ASSERT_EQUAL_STRING("fed",mf.status(m,t3,s));
    TEST_ASSERT_EQUAL(2,mf.state.meals_fed);
    // Undo rolls back meal 3 only
    TEST_ASSERT_TRUE(mf.undoToday(m,t3));
    TEST_ASSERT_EQUAL(1,mf.state.meals_fed);
    TEST_ASSERT_EQUAL(1,mf.state.meals_skipped);
    TEST_ASSERT_EQUAL_STRING("due",mf.status(m,t3,s));
    // Protocol validation
    Config out; std::string err;
    TEST_ASSERT_TRUE(parse_config("{\"feed_interval_days\":3,\"feed_meals_per_day\":2}",Config{},out,err));
    TEST_ASSERT_EQUAL(3,out.interval_days); TEST_ASSERT_EQUAL(2,out.meals_per_day);
    TEST_ASSERT_FALSE(parse_config("{\"feed_interval_days\":15}",Config{},out,err));
    TEST_ASSERT_FALSE(parse_config("{\"feed_meals_per_day\":5}",Config{},out,err));
}
void hold_intent_resolution_and_multi_meal_priority() {
    // Accumulation mode: waiting -> Feed, due -> Skip, fed -> Undo, skipped -> Feed (distinct from Undo!), cold -> None
    Config c; c.low_alarm_enabled=false; c.accumulation=true;
    Feeding f; auto warm=good(15); auto cold=good(8);
    f.tick(c,at(0),warm); // score=0 -> waiting
    TEST_ASSERT_EQUAL(int(HoldIntent::Feed),int(resolve_hold_intent(f,c,at(0),warm)));
    TEST_ASSERT_EQUAL(int(HoldIntent::None),int(resolve_hold_intent(f,c,at(0),cold)));
    // Early feed -> now fed -> long press resolves to Undo all day
    f.feed(c,at(10));
    TEST_ASSERT_EQUAL(int(HoldIntent::Undo),int(resolve_hold_intent(f,c,at(3600),warm)));
    TEST_ASSERT_TRUE(f.undoToday(c,at(3600)));
    TEST_ASSERT_EQUAL_STRING("waiting",f.status(c,at(3600),warm));
    // Due day -> Skip; once skipped, long press resolves to Feed (green) so skipped is visually distinct from fed (purple)
    f.state.score=110; f.tick(c,at(86400),warm);
    TEST_ASSERT_TRUE(f.prompting(c,at(86400),warm));
    TEST_ASSERT_EQUAL(int(HoldIntent::Skip),int(resolve_hold_intent(f,c,at(86400),warm)));
    f.skip(c,at(86400));
    TEST_ASSERT_EQUAL_STRING("skipped",f.status(c,at(90000),warm));
    TEST_ASSERT_TRUE(f.canFeed(c,at(90000),warm));
    TEST_ASSERT_EQUAL(int(HoldIntent::Feed),int(resolve_hold_intent(f,c,at(90000),warm)));
    TEST_ASSERT_EQUAL(int(HoldIntent::None),int(resolve_hold_intent(f,c,at(90000),cold)));
    // Long-pressing from skipped converts directly to fed (resets score), and subsequent long-press resolves to Undo
    f.feed(c,at(90000));
    TEST_ASSERT_EQUAL_STRING("fed",f.status(c,at(90000),warm));
    TEST_ASSERT_FLOAT_WITHIN(0.001f,0.f,f.state.score);
    TEST_ASSERT_EQUAL(int(HoldIntent::Undo),int(resolve_hold_intent(f,c,at(90500),warm)));
    TEST_ASSERT_TRUE(f.undoToday(c,at(90500)));
    TEST_ASSERT_EQUAL_STRING("skipped",f.status(c,at(90500),warm));
    // Multi-meal intermediate waiting: Undo within 15s, early Feed afterwards
    Config m; m.low_alarm_enabled=false; m.accumulation=false; m.interval_days=1; m.meals_per_day=2;
    Feeding mf; Time t1=at(0); t1.hour=7; t1.minute=0;
    mf.tick(m,t1,warm);
    TEST_ASSERT_EQUAL(int(HoldIntent::Skip),int(resolve_hold_intent(mf,m,t1,warm)));
    mf.feed(m,t1);
    Time tSoon=t1; tSoon.ms+=10000;
    TEST_ASSERT_EQUAL(int(HoldIntent::Undo),int(resolve_hold_intent(mf,m,tSoon,warm,15000)));
    Time tLater=t1; tLater.ms+=20000;
    TEST_ASSERT_EQUAL(int(HoldIntent::Feed),int(resolve_hold_intent(mf,m,tLater,warm,15000)));
    mf.feed(m,tLater); // meal 2 done -> full day fed -> Undo
    TEST_ASSERT_EQUAL(int(HoldIntent::Undo),int(resolve_hold_intent(mf,m,tLater,warm,15000)));
    // Multi-meal all skipped -> long press resolves to Feed (converts 1 skipped slot into fed)
    Feeding ms; Time mt1=at(0); mt1.hour=7; mt1.minute=0;
    ms.tick(m,mt1,warm); ms.skip(m,mt1);
    Time mt2=mt1; mt2.hour=14; mt2.minute=0;
    ms.tick(m,mt2,warm); ms.skip(m,mt2);
    TEST_ASSERT_EQUAL_STRING("skipped",ms.status(m,mt2,warm));
    TEST_ASSERT_EQUAL(int(HoldIntent::Feed),int(resolve_hold_intent(ms,m,mt2,warm)));
    ms.feed(m,mt2);
    TEST_ASSERT_EQUAL_STRING("fed",ms.status(m,mt2,warm));
    TEST_ASSERT_EQUAL(1,ms.state.meals_fed);
    TEST_ASSERT_EQUAL(1,ms.state.meals_skipped);
    TEST_ASSERT_EQUAL(int(HoldIntent::Undo),int(resolve_hold_intent(ms,m,mt2,warm)));
}
void led_engine_oklab_temp_spectrum_and_motion() {
    using namespace aqua::led;
    // 1. Oklab round-trip accuracy
    Rgb sample{0.35f,0.62f,0.88f};
    Rgb back=oklab_to_linear(linear_to_oklab(sample));
    TEST_ASSERT_FLOAT_WITHIN(1e-3f,sample.r,back.r);
    TEST_ASSERT_FLOAT_WITHIN(1e-3f,sample.g,back.g);
    TEST_ASSERT_FLOAT_WITHIN(1e-3f,sample.b,back.b);

    // 2. Coolwarm diverging temperature spectrum: cool=blue, mid=neutral white, hot=red/orange (never green!)
    Config cfg; cfg.temp_alarm_low=10; cfg.temp_alarm_high=30; cfg.feed_min_temp=10; cfg.feed_max_temp=30;
    auto coolRgb=oklab_to_linear(temp_visual(cfg,11.f,true).color);
    TEST_ASSERT_GREATER_THAN_FLOAT(coolRgb.r,coolRgb.b);
    auto midRgb=oklab_to_linear(temp_visual(cfg,20.f,true).color);
    TEST_ASSERT_GREATER_THAN_FLOAT(0.75f,midRgb.r);
    TEST_ASSERT_GREATER_THAN_FLOAT(0.75f,midRgb.g);
    TEST_ASSERT_GREATER_THAN_FLOAT(0.75f,midRgb.b);
    auto hotRgb=oklab_to_linear(temp_visual(cfg,29.f,true).color);
    TEST_ASSERT_GREATER_THAN_FLOAT(hotRgb.b,hotRgb.r);
    TEST_ASSERT_TRUE(temp_visual(cfg,8.f,true).restricted);
    TEST_ASSERT_TRUE(temp_visual(cfg,31.f,true).restricted);
    TEST_ASSERT_TRUE(temp_visual(cfg,20.f,false).restricted);

    // 3. Smooth hold preview -> Oklab morph -> release fade without jumps or stale-color leak
    Engine eng;
    Inputs in; in.water_temp=12.f; in.water_temp_ok=true; in.holding=true; in.hold_intent=HoldIntent::Feed;
    float prevB=0.f;
    for(uint32_t ms=0; ms<=500; ms+=5) {
        in.now_ms=ms; in.morph_progress=0.f;
        eng.update_float_pwm(in,cfg);
        TEST_ASSERT_GREATER_OR_EQUAL_FLOAT(prevB-1e-4f,eng.brightness());
        prevB=eng.brightness();
    }
    TEST_ASSERT_FLOAT_WITHIN(0.05f,Engine::PREVIEW_B,eng.brightness());
    Rgb previewColor=oklab_to_linear(eng.current_oklab());
    TEST_ASSERT_GREATER_THAN_FLOAT(previewColor.r,previewColor.b); // cool blue for 12 C

    // Morph 500..1800 ms smoothly shifts toward mint green and climbs modestly to MORPH_PEAK_B
    for(uint32_t ms=505; ms<=1800; ms+=5) {
        in.now_ms=ms; in.morph_progress=float(ms-500)/1300.f;
        eng.update_float_pwm(in,cfg);
    }
    Rgb morphColor=oklab_to_linear(eng.current_oklab());
    TEST_ASSERT_GREATER_THAN_FLOAT(morphColor.r,morphColor.g); // morphed cleanly to mint green
    TEST_ASSERT_FLOAT_WITHIN(0.05f,Engine::MORPH_PEAK_B,eng.brightness());

    // Long-press commit triggers subtle micro-dip (~0.41) -> soft candle-out flick (~0.59, glare-free) -> fade out
    in.holding=false; in.morph_progress=0.f;
    eng.trigger_effect(EffectKind::FeedLongConfirm,1800);
    float dipMin=1.f, flickMax=0.f;
    for(uint32_t ms=1805; ms<=1995; ms+=5) {
        in.now_ms=ms;
        eng.update_float_pwm(in,cfg);
        if(ms<=1870 && eng.brightness()<dipMin) dipMin=eng.brightness();
        if(ms>=1870 && eng.brightness()>flickMax) flickMax=eng.brightness();
    }
    TEST_ASSERT_GREATER_THAN_FLOAT(0.36f,dipMin);
    TEST_ASSERT_LESS_THAN_FLOAT(0.46f,dipMin);
    TEST_ASSERT_GREATER_THAN_FLOAT(0.56f,flickMax);
    TEST_ASSERT_LESS_THAN_FLOAT(0.62f,flickMax);

    // Graceful candle-out fade to zero after flick
    for(uint32_t ms=2000; ms<=2950; ms+=5) {
        in.now_ms=ms;
        eng.update_float_pwm(in,cfg);
    }
    TEST_ASSERT_FLOAT_WITHIN(1e-4f,0.f,eng.brightness());

    // Skip commit produces a subtle ember flick from dimmed state then extinguishes
    Engine skipEng;
    Inputs sk; sk.prompting=true; sk.holding=true; sk.hold_intent=HoldIntent::Skip;
    for(uint32_t ms=0; ms<=1800; ms+=5) {
        sk.now_ms=ms; sk.morph_progress=(ms<=500) ? 0.f : float(ms-500)/1300.f;
        skipEng.update_float_pwm(sk,cfg);
    }
    TEST_ASSERT_LESS_THAN_FLOAT(0.18f,skipEng.brightness());
    sk.prompting=false; sk.holding=false; sk.morph_progress=0.f;
    skipEng.trigger_effect(EffectKind::SkipConfirm,1800);
    float skipEcho=0.f;
    for(uint32_t ms=1805; ms<=1930; ms+=5) {
        sk.now_ms=ms;
        skipEng.update_float_pwm(sk,cfg);
        if(skipEng.brightness()>skipEcho) skipEcho=skipEng.brightness();
    }
    TEST_ASSERT_GREATER_THAN_FLOAT(0.22f,skipEcho);
    TEST_ASSERT_LESS_THAN_FLOAT(0.32f,skipEcho);
    for(uint32_t ms=1935; ms<=2850; ms+=5) { sk.now_ms=ms; skipEng.update_float_pwm(sk,cfg); }
    TEST_ASSERT_FLOAT_WITHIN(1e-4f,0.f,skipEng.brightness());

    // 4. Sigma-Delta temporal dithering preserves low-brightness warm-white R:G:B ratio accurately
    Engine dither;
    Inputs breathe; breathe.prompting=true;
    // Settle into breathing valley (sin(3*PI/2) = -1 -> wave=0 -> BREATH_MIN_B at ms=2400)
    for(uint32_t ms=0; ms<2400; ms+=5) { breathe.now_ms=ms; dither.render(breathe,cfg); }
    // Sample 200 frames at fixed valley phase by measuring float vs quantized average
    double sumR=0,sumG=0,sumB=0,refR=0,refG=0,refB=0;
    Engine refEng;
    for(uint32_t ms=0; ms<2400; ms+=5) { breathe.now_ms=ms; refEng.update_float_pwm(breathe,cfg); }
    for(uint32_t i=0; i<200; i++) {
        breathe.now_ms=2400+i*5;
        auto q=dither.render(breathe,cfg);
        auto f=refEng.update_float_pwm(breathe,cfg);
        sumR+=q.r; sumG+=q.g; sumB+=q.b;
        refR+=f.r; refG+=f.g; refB+=f.b;
    }
    TEST_ASSERT_FLOAT_WITHIN(0.3f,float(refR/200.0),float(sumR/200.0));
    TEST_ASSERT_FLOAT_WITHIN(0.3f,float(refG/200.0),float(sumG/200.0));
    TEST_ASSERT_FLOAT_WITHIN(0.3f,float(refB/200.0),float(sumB/200.0));
    TEST_ASSERT_GREATER_THAN_FLOAT(0.5f,float(sumB/200.0)); // Blue channel preserved in valley, not truncated to 0

    // 5. Alarm peak stays moderate (no harsh 220/255 glare)
    Engine alarmEng;
    Inputs al; al.alarm=AlarmKind::High;
    uint8_t maxAlarmR=0;
    for(uint32_t ms=0; ms<220; ms+=5) {
        al.now_ms=ms;
        auto q=alarmEng.render(al,cfg);
        if(q.r>maxAlarmR) maxAlarmR=q.r;
    }
    TEST_ASSERT_GREATER_THAN_UINT8(80,maxAlarmR);
    TEST_ASSERT_LESS_THAN_UINT8(135,maxAlarmR);
}
void correct_fed_backfills_past_feed_and_score() {
    Config c; c.low_alarm_enabled=false; c.accumulation=true; c.feed_min_temp=5; c.score_threshold=100; c.score_cap=120;
    Feeding f; auto cool=good(9.1f);
    // Simulate: yesterday (day 0 = 20260101) skipped, today (day 1 = 20260102) erroneously fed.
    Time day0=at(0);
    Time day1=at(86400 + 2*3600); // 20260102 09:00
    f.state.score=110;
    f.tick(c,day0,cool);
    f.skip(c,day0);
    f.tick(c,day1,cool);
    TEST_ASSERT_EQUAL_STRING("due",f.status(c,day1,cool));
    f.feed(c,day1);
    TEST_ASSERT_EQUAL_STRING("fed",f.status(c,day1,cool));

    // Backfill yesterday's feed with recalculated score 23.2 -> today becomes waiting, fed_utc=day0.utc.
    TEST_ASSERT_TRUE(f.correctFed(c,day1,day0.date,day0.utc,23.2f));
    f.tick(c,day1,cool);
    TEST_ASSERT_EQUAL_STRING("waiting",f.status(c,day1,cool));
    TEST_ASSERT_FALSE(f.state.due);
    TEST_ASSERT_EQUAL(day1.date,f.state.evaluated);
    TEST_ASSERT_EQUAL(day0.date,f.state.action_date);
    TEST_ASSERT_EQUAL_INT64(day0.utc,f.state.fed_utc);
    TEST_ASSERT_FLOAT_WITHIN(0.01f,23.2f,f.state.score);
    TEST_ASSERT_FALSE(f.hasBefore);

    // If recalculated score already reaches threshold, tick immediately marks today due.
    TEST_ASSERT_TRUE(f.correctFed(c,day1,day0.date,day0.utc,105.0f));
    f.tick(c,day1,cool);
    TEST_ASSERT_EQUAL_STRING("due",f.status(c,day1,cool));
    TEST_ASSERT_TRUE(f.state.due);

    // Backfilling today sets fed immediately.
    TEST_ASSERT_TRUE(f.correctFed(c,day1,day1.date,day1.utc,0.5f));
    f.tick(c,day1,cool);
    TEST_ASSERT_EQUAL_STRING("fed",f.status(c,day1,cool));

    // Reject invalid dates, future dates, future utc, negative/NaN scores, or unsynced clock.
    TEST_ASSERT_FALSE(f.correctFed(c,day1,20260103,day1.utc,10.f));
    TEST_ASSERT_FALSE(f.correctFed(c,day1,20260230,day0.utc,10.f));
    TEST_ASSERT_FALSE(f.correctFed(c,day1,day0.date,day1.utc+3600,10.f));
    TEST_ASSERT_FALSE(f.correctFed(c,day1,day0.date,day0.utc,-1.f));
    TEST_ASSERT_FALSE(f.correctFed(c,day1,day0.date,day0.utc,NAN));
    Time unsynced=day1; unsynced.date=0;
    TEST_ASSERT_FALSE(f.correctFed(c,unsynced,day0.date,day0.utc,10.f));
}
void end_hour_24_auto_skips_on_midnight_rollover() {
    Config c; c.low_alarm_enabled=false; c.accumulation=true; c.skip_cycle=true;
    c.start_hour=7; c.end_hour=24;
    TEST_ASSERT_TRUE(c.valid());
    Feeding f; auto s=good(22);
    f.state.score=110.f;
    Time day0=at(0); // 20260101 07:00
    f.tick(c,day0,s);
    TEST_ASSERT_TRUE(f.state.due);
    // 23:00 on day0 is still before 24:00, remains due.
    Time late=day0; late.hour=23; late.ms+=16*3600*1000;
    f.tick(c,late,s);
    TEST_ASSERT_TRUE(f.state.due);
    // Midnight rollover to day1 00:05: must auto-skip day0 and reset score because skip_cycle=true.
    Time day1early=at(17*3600+300); // 20260102 00:05
    f.tick(c,day1early,s);
    TEST_ASSERT_FALSE(f.state.due);
    TEST_ASSERT_EQUAL(int(Action::Skipped),int(f.state.action));
    TEST_ASSERT_EQUAL(day0.date,f.state.action_date);
    TEST_ASSERT_FLOAT_WITHIN(0.01f,0.f,f.state.score);
}
void multi_meal_end_hour_24_midnight_rollover_preserves_fed_action() {
    Config c; c.low_alarm_enabled=false; c.accumulation=false; c.interval_days=1;
    c.meals_per_day=2; c.start_hour=7; c.end_hour=24;
    TEST_ASSERT_TRUE(c.valid());
    Feeding f; auto s=good(22);
    // Day 0 07:00 -> meal 1 becomes due and is fed.
    Time m1=at(0);
    f.tick(c,m1,s);
    TEST_ASSERT_TRUE(f.state.due);
    f.feed(c,m1);
    TEST_ASSERT_EQUAL(1,f.state.meals_fed);
    TEST_ASSERT_EQUAL(int(Action::Fed),int(f.state.action));
    // Day 0 16:00 -> meal 2 becomes due (slot 2 starts around 15:30), user misses it before midnight.
    Time m2=at(9*3600);
    f.tick(c,m2,s);
    TEST_ASSERT_TRUE(f.state.due);
    TEST_ASSERT_EQUAL(1,f.state.meals_fed);
    // Midnight rollover to Day 1 00:05 -> day 0 must record Action::Fed (not Skipped!) since meal 1 was fed.
    Time day1early=at(17*3600+300);
    f.tick(c,day1early,s);
    TEST_ASSERT_FALSE(f.state.due);
    TEST_ASSERT_EQUAL(int(Action::Fed),int(f.state.action));
    TEST_ASSERT_EQUAL(m1.date,f.state.action_date);
    TEST_ASSERT_EQUAL(0,f.state.meals_fed);
    TEST_ASSERT_EQUAL(0,f.state.meals_skipped);
}
int main() {
    UNITY_BEGIN();
    RUN_TEST(cool_third_morning); RUN_TEST(warm_next_morning); RUN_TEST(skip_dates_and_auto_skip);
    RUN_TEST(undo_restores_progress_and_record); RUN_TEST(invalid_cache_gap_and_boundaries);
    RUN_TEST(alarm_hysteresis_silence_priority); RUN_TEST(temperature_window_and_gap);
    RUN_TEST(release_only_gestures_and_rollover); RUN_TEST(restart_year_and_clock_correction); RUN_TEST(config_constraints); RUN_TEST(legacy_migration_is_always_valid); RUN_TEST(probe_quality_cache_and_first_sample);
    RUN_TEST(config_protocol_is_atomic_and_replay_stable); RUN_TEST(active_alarm_pause_and_low_alarm);
    RUN_TEST(ota_trial_requires_stability_and_live_main_loop); RUN_TEST(remote_feed_and_same_day_undo);
    RUN_TEST(fixed_interval_days_and_multi_meal);
    RUN_TEST(hold_intent_resolution_and_multi_meal_priority);
    RUN_TEST(led_engine_oklab_temp_spectrum_and_motion);
    RUN_TEST(correct_fed_backfills_past_feed_and_score);
    RUN_TEST(end_hour_24_auto_skips_on_midnight_rollover);
    RUN_TEST(multi_meal_end_hour_24_midnight_rollover_preserves_fed_action);
    return UNITY_END();
}
