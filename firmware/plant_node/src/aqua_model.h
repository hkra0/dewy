#pragma once
// Portable policy: no Arduino, network, wall clock or Flash dependencies.
#include <algorithm>
#include <cmath>
#include <cstdint>

namespace aqua {
struct Config {
    float temp_alarm_high=32, temp_alarm_low=18;
    bool low_alarm_enabled=true, accumulation=false, skip_cycle=false;
    int start_hour=7, end_hour=21;
    int interval_days=1, meals_per_day=1;
    float feed_min_temp=10, feed_max_temp=31.5f;
    float rate1=1.5f, rate2=2.25f, rate3=4.6f, rate4=5;
    float score_threshold=100, score_cap=120;
    float change_threshold=1.8f;
    int change_minutes=30;
    bool valid() const {
        return temp_alarm_low < temp_alarm_high && start_hour>=0 && end_hour<=24 &&
            start_hour<end_hour && interval_days>=1 && interval_days<=14 &&
            meals_per_day>=1 && meals_per_day<=4 && feed_min_temp<12.5f && feed_max_temp>20 &&
            feed_max_temp<=temp_alarm_high && score_threshold>0 && score_cap>=score_threshold &&
            rate1>=0 && rate2>=0 && rate3>=0 && rate4>=0 && change_minutes>=5 && change_minutes<=60 && change_threshold>0;
    }
    int effectiveMeals() const { return (!accumulation && interval_days==1) ? meals_per_day : 1; }
    int slotStartMinute(int idx) const {
        int m=effectiveMeals();
        int span=(end_hour-start_hour)*60;
        return start_hour*60+(span*idx)/m;
    }
    float rate(float t) const {
        if (!feedAllowed(t)) return 0;
        return t<12.5f ? rate1 : t<15 ? rate2 : t<20 ? rate3 : rate4;
    }
    bool feedAllowed(float t) const {
        return t>=feed_min_temp && t<feed_max_temp &&
            (!low_alarm_enabled || t>=temp_alarm_low) && t<temp_alarm_high;
    }
};
// 从旧版 NVS（只有 t_high / t_low / feed_hr 三个键）迁移出一份**一定合法**的配置。
// 旧版没有"暂停提醒水温上界"，它的默认值 31.5 可能高于用户设的报警上限（例如 30），
// 原样拼起来就违反 feed_max_temp <= temp_alarm_high；而之后每次下发的设置都以
// 当前配置为底合并再校验，这个不一致会让 Pi 推来的每一包都被整包拒收
// （inconsistent_fields），只有带齐 feed_max_temp 的推送才救得回来。
// 先把上界压到报警上限以内；仍不合法（旧值本身越界）时依次退回默认报警阈值、整份默认值。
inline Config legacy_config(float high,float low,int start_hour) {
    Config c; c.temp_alarm_high=high; c.temp_alarm_low=low; c.start_hour=start_hour;
    c.feed_max_temp=std::min(c.feed_max_temp,high);
    if(c.valid()) return c;
    Config keep_hour; keep_hour.start_hour=start_hour;
    if(keep_hour.valid()) return keep_hour;
    return Config{};
}
struct Time {
    uint32_t ms=0;
    int64_t utc=0;
    int date=0, tomorrow=0, hour=0, minute=0; // complete YYYYMMDD, 0 means unsynchronised
};
struct Sample {
    enum Pause { Running, Cold, Hot, Fault };
    float value=0;
    bool valid=false, fresh=false;
    uint32_t age=0;
    Pause pause=Running;
};
constexpr uint32_t MAX_SAMPLE_GAP=15000, SILENCE_MS=6*60*60*1000UL;
class ProbeQuality {
    bool hasSample=false;
    float value=0;
    uint32_t success=0;
    unsigned failures=0;
public:
    Sample snapshot(uint32_t ms) const {
        Sample s; s.value=value; s.age=hasSample ? uint32_t(ms-success) : UINT32_MAX;
        s.valid=hasSample && failures<3 && s.age<=MAX_SAMPLE_GAP; return s;
    }
    Sample converted(float t,uint32_t ms) {
        bool ok=std::isfinite(t) && t>=-55 && t<=125 && t!=85 && t!=-127;
        if(ok) { hasSample=true; value=t; success=ms; failures=0; }
        else if(failures<3) ++failures;
        auto s=snapshot(ms); s.fresh=ok; return s;
    }
};
enum AlarmKind { Probe, High, Low, Change, AlarmCount, None=AlarmCount };
struct AlarmEvent {
    bool active=false, acknowledged=false;
    uint32_t id=0, started=0, silent_at=0;
    int64_t triggered_utc=0, silent_until=0;
    bool silenced=false;
    unsigned bad=0, good=0;
};
class Alarms {
    struct Point { uint32_t ms; float t; };
    Point history[128]{};
    unsigned head=0, count=0;
    uint32_t lastFresh=0, lastStored=0, invalidSince=0;
    bool hadFresh=false, invalid=false;
    void condition(AlarmKind k, bool bad, bool recovered, const Time& n) {
        auto& e=events[k];
        if (!e.active) {
            e.bad=bad ? e.bad+1 : 0;
            if (e.bad>=3) {
                auto id=e.id+1; e=AlarmEvent{}; e.active=true; e.id=id;
                e.started=n.ms; e.triggered_utc=n.utc; dirty=true;
            }
        } else {
            e.good=recovered ? e.good+1 : 0;
            if (e.good>=3) { e.active=false; e.good=0; e.bad=0; dirty=true; }
        }
    }
    float median(unsigned start) const {
        float v[3]; for(unsigned i=0;i<3;i++) v[i]=history[(start+i)%128].t;
        std::sort(v,v+3); return v[1];
    }
public:
    AlarmEvent events[AlarmCount];
    bool dirty=false;
    int direction=0;
    void silence(AlarmKind k, const Time& n, bool ack=true) {
        if(k==None) return;
        auto& e=events[k]; e.acknowledged=ack; e.silenced=true;
        e.silent_at=n.ms; e.silent_until=n.utc ? n.utc+21600 : 0; dirty=true;
    }
    bool audible(AlarmKind k,const Time& n) const {
        const auto& e=events[k];
        if(!e.active) return false;
        if(!e.silenced) return true;
        // Recovered NVS silence without a trusted clock must never reflash on boot.
        if(!n.utc) return false;
        return e.silent_until && n.utc>=e.silent_until;
    }
    AlarmKind showing(const Time& n) const {
        for(int i=0;i<AlarmCount;i++) if(audible(AlarmKind(i),n)) return AlarmKind(i);
        return None;
    }
    void tick(const Time& n) {
        for(int i=0;i<AlarmCount;i++) {
            auto& e=events[i];
            if(e.active && e.silenced && !e.silent_until && n.utc) {
                e.silent_until=n.utc+21600; dirty=true;
            }
            if(e.active && audible(AlarmKind(i),n)) {
                if(e.silenced) {
                    e.silenced=false; e.acknowledged=false; e.started=n.ms; dirty=true;
                } else if(uint32_t(n.ms-e.started)>=900000) silence(AlarmKind(i),n,false);
            }
        }
    }
    void sample(const Config& c,const Time& n,const Sample& s) {
        bool usable=s.valid && s.fresh;
        if(!usable) {
            if(!invalid) { invalid=true; invalidSince=n.ms; }
            if(!s.valid || (hadFresh && uint32_t(n.ms-lastFresh)>MAX_SAMPLE_GAP)) count=0;
            condition(Probe,uint32_t(n.ms-invalidSince)>=15000,false,n);
            return;
        }
        invalid=false;
        condition(Probe,false,true,n);
        if(hadFresh && uint32_t(n.ms-lastFresh)>MAX_SAMPLE_GAP) count=0;
        hadFresh=true; lastFresh=n.ms;
        condition(High,s.value>=c.temp_alarm_high,s.value<=c.temp_alarm_high-0.5f,n);
        condition(Low,c.low_alarm_enabled && s.value<c.temp_alarm_low,
                  !c.low_alarm_enabled || s.value>=c.temp_alarm_low+0.5f,n);
        if(!count || uint32_t(n.ms-lastStored)>=30000) {
            history[head]={n.ms,s.value}; head=(head+1)%128; count=std::min(count+1,128u); lastStored=n.ms;
        }
        const uint32_t window=c.change_minutes*60000UL;
        bool covered=false; float delta=0;
        if(count>=6) {
            unsigned oldest=(head+128-count)%128;
            // Choose window endpoints, each a 3-point (one minute) median.
            for(unsigned i=0;i+5<count;i++) {
                unsigned p=(oldest+i)%128;
                auto age=uint32_t(n.ms-history[p].ms);
                if(age>=window && age<=window+30000) {
                    delta=median((head+125)%128)-median(p); covered=true;
                }
            }
        }
        if(covered) {
            auto previousId=events[Change].id;
            condition(Change,std::fabs(delta)>=c.change_threshold,
                      std::fabs(delta)<=c.change_threshold*0.7f,n);
            if(events[Change].id!=previousId) direction=delta>=0 ? 1 : -1;
        }
    }
};
inline bool valid_yyyymmdd(int yyyymmdd) {
    if(yyyymmdd<20000101 || yyyymmdd>20991231) return false;
    int y=yyyymmdd/10000, m=(yyyymmdd/100)%100, d=yyyymmdd%100;
    if(m<1 || m>12 || d<1) return false;
    static const int t[]={0,31,28,31,30,31,30,31,31,30,31,30,31};
    int maxd=(m==2 && ((y%4==0 && y%100!=0) || y%400==0)) ? 29 : t[m];
    return d<=maxd;
}
inline int add_days(int yyyymmdd,int days) {
    if(yyyymmdd<=0 || days<=0) return yyyymmdd;
    int y=yyyymmdd/10000, m=(yyyymmdd/100)%100, d=yyyymmdd%100;
    auto dim=[](int yr,int mo) {
        static const int t[]={0,31,28,31,30,31,30,31,31,30,31,30,31};
        if(mo==2 && ((yr%4==0 && yr%100!=0) || yr%400==0)) return 29;
        return (mo>=1 && mo<=12) ? t[mo] : 31;
    };
    d+=days;
    while(d>dim(y,m)) { d-=dim(y,m); if(++m>12) { m=1; ++y; } }
    return y*10000+m*100+d;
}
enum class Action : int { Waiting, Fed, Skipped };
struct FeedRecord {
    float score=0;
    int evaluated=0, action_date=0, next_date=0;
    int64_t fed_utc=0;
    Action action=Action::Waiting;
    bool due=false;
    int meals_fed=0, meals_skipped=0;
    int meals_done() const { return meals_fed+meals_skipped; }
};
class Feeding {
    uint32_t lastSample=0, undoAt=0;
    bool haveSample=false, previousAllowed=false, undoAvailable=false;
    float previousRate=0;
public:
    FeedRecord state;
    FeedRecord before;
    bool hasBefore=false;
    bool dirty=false;
    bool allowed(const Config& c,const Sample& s) const {
        return s.valid && s.pause==Sample::Running && s.age<=MAX_SAMPLE_GAP && c.feedAllowed(s.value);
    }
    bool skippedToday(const Config& c,const Time& n) const {
        if(!n.date || state.action_date!=n.date) return false;
        int m=c.effectiveMeals();
        if(m>1) return state.meals_done()>=m && state.meals_fed==0 && state.meals_skipped>0;
        return state.action==Action::Skipped;
    }
    bool canFeed(const Config& c,const Time& n,const Sample& s) const {
        if(!n.date || !allowed(c,s)) return false;
        int m=c.effectiveMeals();
        if(m>1) return state.action_date!=n.date || state.meals_done()<m || (state.meals_fed==0 && state.meals_skipped>0);
        return n.date>=state.evaluated && (n.date>state.action_date || (n.date==state.action_date && state.action==Action::Skipped));
    }
    bool canUndoToday(const Time& n) const {
        return n.date && state.action_date==n.date &&
            (state.meals_done()>0 || state.action==Action::Fed || state.action==Action::Skipped);
    }
    void sample(const Config& c,const Time& n,const Sample& s) {
        if(!s.fresh) { if(!s.valid) haveSample=false; return; }
        bool ok=allowed(c,s);
        uint32_t elapsed=n.ms-lastSample;
        if(haveSample && elapsed<=MAX_SAMPLE_GAP && ok && previousAllowed) {
            float gain=previousRate*elapsed/3600000.f;
            state.score=std::min(c.score_cap,state.score+gain);
            if(undoAvailable || (hasBefore && (!n.date || state.action_date==n.date)))
                before.score=std::min(c.score_cap,before.score+gain);
        }
        haveSample=true; lastSample=n.ms; previousRate=c.rate(s.value); previousAllowed=ok;
    }
    void tick(const Config& c,const Time& n,const Sample& s) {
        if(!n.date) return;
        const int prevMealsFed=(state.action_date==state.evaluated) ? state.meals_fed : 0;
        if(hasBefore && state.action_date && n.date>state.action_date) { hasBefore=false; dirty=true; }
        if(state.action_date && n.date>state.action_date && (state.meals_fed || state.meals_skipped)) {
            state.meals_fed=0; state.meals_skipped=0; dirty=true;
        }
        int m=c.effectiveMeals();
        if(m>1) {
            if(state.due && n.date>state.evaluated) {
                if(c.end_hour==24 && state.evaluated) {
                    state.action=(prevMealsFed>0) ? Action::Fed : Action::Skipped;
                    state.action_date=state.evaluated;
                    state.next_date=add_days(state.evaluated,1);
                    state.meals_fed=0; state.meals_skipped=0;
                }
                state.due=false; dirty=true;
            }
            if(n.hour>=c.end_hour) {
                if(state.due) {
                    before=state; hasBefore=true; undoAvailable=false;
                    if(state.action_date!=n.date) { state.meals_fed=0; state.meals_skipped=0; }
                    state.meals_skipped=std::max(state.meals_skipped,m-state.meals_fed);
                    state.action=(state.meals_fed>0) ? Action::Fed : Action::Skipped;
                    state.action_date=n.date; state.next_date=n.tomorrow; state.due=false; dirty=true;
                }
                return;
            }
            if(n.hour<c.start_hour || !allowed(c,s)) return;
            int done=(state.action_date==n.date) ? state.meals_done() : 0;
            if(done>=m) return;
            int nowMin=n.hour*60+n.minute;
            if(nowMin>=c.slotStartMinute(done) && !state.due) {
                state.evaluated=n.date; state.due=true; dirty=true;
            }
            return;
        }
        if(state.due && n.date>state.evaluated) {
            if(c.end_hour==24 && state.evaluated) {
                // end_hour==24 never satisfies n.hour>=24 on the same day; apply auto-skip at midnight rollover.
                if(c.skip_cycle) state.score=0;
                state.action=Action::Skipped;
                state.action_date=state.evaluated;
                int step=(!c.accumulation && c.skip_cycle) ? c.interval_days : 1;
                state.next_date=add_days(state.evaluated,step);
                state.meals_fed=0; state.meals_skipped=0;
            }
            state.due=false; dirty=true;
        }
        if(n.hour>=c.end_hour && state.due) { skip(c,n,false); return; }
        if(n.hour<c.start_hour || n.hour>=c.end_hour || !allowed(c,s)) return;
        if(n.date<=state.evaluated || n.date<state.next_date || n.date<=state.action_date) return;
        state.evaluated=n.date;
        state.due=!c.accumulation || state.score>=c.score_threshold;
        dirty=true;
    }
    bool prompting(const Config& c,const Time& n,const Sample& s) const {
        if(!n.date || n.hour<c.start_hour || n.hour>=c.end_hour || !state.due || !allowed(c,s)) return false;
        int m=c.effectiveMeals();
        if(m>1) return n.date==state.evaluated && (state.action_date!=n.date || state.meals_done()<m);
        return n.date==state.evaluated && n.date>=state.next_date && n.date>state.action_date;
    }
    int nextMealMinute(const Config& c,const Time& n) const {
        int m=c.effectiveMeals();
        if(m<=1 || !n.date) return -1;
        int done=(state.action_date==n.date) ? state.meals_done() : 0;
        if(done>=m) return -1;
        int slot=c.slotStartMinute(done);
        return (n.hour*60+n.minute<slot) ? slot : -1;
    }
    bool canUndo(uint32_t ms, uint32_t windowMs=10000) const {
        return undoAvailable && uint32_t(ms-undoAt)<=windowMs;
    }
    void feed(const Config& c,const Time& n) {
        before=state; hasBefore=true; undoAt=n.ms; undoAvailable=true;
        int m=c.effectiveMeals();
        if(m>1) {
            if(state.action_date!=n.date) { state.meals_fed=0; state.meals_skipped=0; }
            if(state.meals_done()>=m && state.meals_skipped>0) state.meals_skipped--;
            state.meals_fed++;
            state.fed_utc=n.utc; state.action=Action::Fed; state.action_date=n.date;
            state.due=false;
            if(state.meals_done()>=m) state.next_date=n.tomorrow;
            dirty=true;
            return;
        }
        state.score=0; state.fed_utc=n.utc; state.action=Action::Fed;
        state.action_date=n.date;
        int step=c.accumulation ? 1 : c.interval_days;
        state.next_date=(step<=1) ? n.tomorrow : add_days(n.date,step);
        state.meals_fed=1; state.meals_skipped=0;
        state.due=false; dirty=true;
    }
    void feed(const Time& n) { feed(Config{},n); }
    void skip(const Config& c,const Time& n,bool manual=true) {
        before=state; hasBefore=true;
        if(manual) { undoAt=n.ms; undoAvailable=true; }
        else undoAvailable=false;
        int m=c.effectiveMeals();
        if(m>1) {
            if(state.action_date!=n.date) { state.meals_fed=0; state.meals_skipped=0; }
            state.meals_skipped++;
            state.action=(state.meals_fed>0) ? Action::Fed : Action::Skipped;
            state.action_date=n.date; state.due=false;
            if(state.meals_done()>=m) state.next_date=n.tomorrow;
            dirty=true;
            return;
        }
        if(c.skip_cycle) state.score=0;
        state.action=Action::Skipped; state.action_date=n.date;
        int step=(!c.accumulation && c.skip_cycle) ? c.interval_days : 1;
        state.next_date=(step<=1) ? n.tomorrow : add_days(n.date,step);
        state.meals_fed=0; state.meals_skipped=1;
        state.due=false; dirty=true;
    }
    void undo(const Time& n) {
        if(canUndo(n.ms)) { state=before; undoAvailable=false; hasBefore=false; dirty=true; }
    }
    bool undoToday(const Config& c,const Time& n) {
        if(!canUndoToday(n)) return false;
        if(hasBefore) {
            state=before;
            hasBefore=false;
        } else {
            if(state.action==Action::Fed) state.fed_utc=0;
            state.action=Action::Waiting; state.action_date=0;
            state.next_date=0; state.evaluated=0; state.due=false;
            state.meals_fed=0; state.meals_skipped=0;
        }
        if(n.hour>=c.end_hour) state.due=false;
        undoAvailable=false; dirty=true;
        return true;
    }
    bool correctFed(const Config& c,const Time& n,int action_date,int64_t fed_utc,float score) {
        if(!n.date || !valid_yyyymmdd(action_date) || action_date>n.date) return false;
        if(fed_utc<0 || (n.utc && fed_utc>n.utc+60)) return false;
        if(!std::isfinite(score) || score<0.f) return false;
        state.score=std::min(c.score_cap,score);
        state.fed_utc=fed_utc;
        state.action=Action::Fed;
        state.action_date=action_date;
        int step=c.accumulation ? 1 : c.interval_days;
        state.next_date=add_days(action_date,step);
        if(action_date==n.date) {
            state.evaluated=n.date;
            state.due=false;
            state.meals_fed=c.effectiveMeals();
            state.meals_skipped=0;
        } else {
            state.evaluated=action_date;
            state.due=false;
            state.meals_fed=0;
            state.meals_skipped=0;
        }
        hasBefore=false; undoAvailable=false;
        dirty=true;
        return true;
    }
    const char* status(const Config& c,const Time& n,const Sample& s) const {
        if(!s.valid || s.pause==Sample::Fault) return "probe_fault";
        if(s.pause==Sample::Cold || s.value<c.feed_min_temp || (c.low_alarm_enabled && s.value<c.temp_alarm_low)) return "cold_pause";
        if(s.pause==Sample::Hot || s.value>=c.feed_max_temp || s.value>=c.temp_alarm_high) return "hot_pause";
        if(!n.date) return "time_pending";
        int m=c.effectiveMeals();
        if(m>1) {
            if(prompting(c,n,s)) return "due";
            if(state.action_date==n.date && state.meals_done()>=m)
                return state.meals_fed>0 ? "fed" : "skipped";
            return "waiting";
        }
        if(state.action_date==n.date && state.action==Action::Fed) return "fed";
        if(state.action_date==n.date && state.action==Action::Skipped) return "skipped";
        return prompting(c,n,s) ? "due" : "waiting";
    }
};
enum class HoldIntent { None, Feed, Skip, Undo };

inline HoldIntent resolve_hold_intent(const Feeding& f, const Config& c, const Time& n, const Sample& s,
                                      uint32_t multiMealUndoWindowMs=15000) {
    if(f.prompting(c,n,s)) return HoldIntent::Skip;
    if(f.skippedToday(c,n)) return f.canFeed(c,n,s) ? HoldIntent::Feed : HoldIntent::None;
    bool canF=f.canFeed(c,n,s);
    bool canU=f.canUndoToday(n);
    if(canF && canU) {
        return f.canUndo(n.ms, multiMealUndoWindowMs) ? HoldIntent::Undo : HoldIntent::Feed;
    }
    if(canF) return HoldIntent::Feed;
    if(canU) return HoldIntent::Undo;
    return HoldIntent::None;
}

// Debounced gesture recogniser with continuous hold tracking, intent morph window, and cooldown:
// - 80 ms debounce filters capacitive brushes and splashes.
// - Short fires on release when held < HoldIntentMs (500 ms).
// - Between HoldIntentMs and LongPressMs (1800 ms): release emits Cancelled (regret window).
// - Long fires immediately once held >= LongPressMs (if longAllowed); subsequent release emits nothing.
// - Alarm capture belongs to the whole gesture and only emits Acknowledge on release.
class Touch {
    bool raw=false, stable=false, alarmGesture=false, longFired=false, inCooldown=false;
    uint32_t changed=0, pressed=0, cooldownAt=0, cooldownDur=0;
public:
    static constexpr uint32_t DebounceMs=80, HoldIntentMs=500, LongPressMs=1800, CooldownMs=900;
    enum Gesture { NoGesture, Short, Long, Acknowledge, Cancelled };

    void armCooldown(uint32_t ms, uint32_t dur=CooldownMs) {
        inCooldown=true; cooldownAt=ms; cooldownDur=dur;
    }
    bool coolingDown(uint32_t ms) const {
        return inCooldown && uint32_t(ms-cooldownAt)<cooldownDur;
    }
    bool holding() const { return stable && !longFired && !alarmGesture; }
    uint32_t holdMs(uint32_t ms) const { return stable ? uint32_t(ms-pressed) : 0; }
    float morphProgress(uint32_t ms) const {
        if(!holding()) return 0.f;
        uint32_t h=uint32_t(ms-pressed);
        if(h<=HoldIntentMs) return 0.f;
        if(h>=LongPressMs) return 1.f;
        return float(h-HoldIntentMs)/float(LongPressMs-HoldIntentMs);
    }
    Gesture update(bool high,uint32_t ms,bool alarmShowing,bool longAllowed=true) {
        if(inCooldown && uint32_t(ms-cooldownAt)>=cooldownDur) inCooldown=false;
        if(high!=raw) { raw=high; changed=ms; }
        if(stable && alarmShowing) alarmGesture=true;
        if(stable && !alarmGesture && !longFired && longAllowed && uint32_t(ms-pressed)>=LongPressMs) {
            longFired=true;
            return Long;
        }
        if(inCooldown && raw && !stable) { changed=ms; return NoGesture; }
        if(raw==stable || uint32_t(ms-changed)<DebounceMs) return NoGesture;
        stable=raw;
        if(stable) { pressed=ms; alarmGesture=alarmShowing; longFired=false; return NoGesture; }
        if(longFired) { longFired=false; return NoGesture; }
        if(alarmGesture) { alarmGesture=false; return Acknowledge; }
        if(uint32_t(ms-pressed)>=HoldIntentMs) return Cancelled;
        return Short;
    }
};
} // namespace aqua
