#pragma once
// Portable unified LED motion, perceptual color (Oklab), and Sigma-Delta dithering engine.
// Zero Arduino / FastLED / network dependencies so it runs identically in native host tests.
#include <algorithm>
#include <cmath>
#include <cstdint>
#include "aqua_model.h"

namespace aqua {
namespace led {

constexpr float PI_F = 3.14159265358979323846f;

struct Rgb {
    float r, g, b;
    constexpr Rgb(float r_=0.f, float g_=0.f, float b_=0.f) : r(r_), g(g_), b(b_) {}
};

struct Rgb8 {
    uint8_t r, g, b;
    constexpr Rgb8(uint8_t r_=0, uint8_t g_=0, uint8_t b_=0) : r(r_), g(g_), b(b_) {}
};

struct Oklab {
    float L, a, b;
    constexpr Oklab(float L_=0.f, float a_=0.f, float b_=0.f) : L(L_), a(a_), b(b_) {}
};

inline float clamp01(float v) {
    return v < 0.f ? 0.f : (v > 1.f ? 1.f : v);
}

inline float smoothstep01(float t) {
    t = clamp01(t);
    return t * t * (3.f - 2.f * t);
}

inline Rgb srgb_to_linear(Rgb c) {
    return {
        std::pow(clamp01(c.r), 2.2f),
        std::pow(clamp01(c.g), 2.2f),
        std::pow(clamp01(c.b), 2.2f),
    };
}

inline Oklab linear_to_oklab(Rgb c) {
    float l = 0.4122214708f * c.r + 0.5363325363f * c.g + 0.0514459929f * c.b;
    float m = 0.2119034982f * c.r + 0.6806995451f * c.g + 0.1073969566f * c.b;
    float s = 0.0883024619f * c.r + 0.2817188376f * c.g + 0.6299787005f * c.b;
    float l_ = std::cbrt(std::max(0.f, l));
    float m_ = std::cbrt(std::max(0.f, m));
    float s_ = std::cbrt(std::max(0.f, s));
    return {
        0.2104542553f * l_ + 0.7936177850f * m_ - 0.0040720468f * s_,
        1.9779984951f * l_ - 2.4285922050f * m_ + 0.4505937099f * s_,
        0.0259040371f * l_ + 0.7827717662f * m_ - 0.8086757660f * s_,
    };
}

inline Rgb oklab_to_linear(Oklab c) {
    float l_ = c.L + 0.3963377774f * c.a + 0.2158037573f * c.b;
    float m_ = c.L - 0.1055613458f * c.a - 0.0638541728f * c.b;
    float s_ = c.L - 0.0894841775f * c.a - 1.2914855480f * c.b;
    float l = l_ * l_ * l_;
    float m = m_ * m_ * m_;
    float s = s_ * s_ * s_;
    return {
        clamp01(+4.0767416621f * l - 3.3077115913f * m + 0.2309699292f * s),
        clamp01(-1.2684380046f * l + 2.6097574011f * m - 0.3413193965f * s),
        clamp01(-0.0041960863f * l - 0.7034186147f * m + 1.7076147010f * s),
    };
}

inline Oklab srgb_to_oklab(Rgb srgb) {
    return linear_to_oklab(srgb_to_linear(srgb));
}

inline Oklab oklab_lerp(Oklab x, Oklab y, float t) {
    t = clamp01(t);
    return {
        x.L + (y.L - x.L) * t,
        x.a + (y.a - x.a) * t,
        x.b + (y.b - x.b) * t,
    };
}

// Perceptual palette defined in intuitive sRGB and converted once to Oklab.
// Coolwarm diverging scale for water temperature (no green -> green stays reserved for OK/Feed).
inline const Oklab& color_warm_white()      { static const Oklab c = srgb_to_oklab({1.00f, 0.82f, 0.54f}); return c; } // ~3000K creamy reminder
inline const Oklab& color_skip_dim()        { static const Oklab c = srgb_to_oklab({0.78f, 0.84f, 0.96f}); return c; } // cool sleep fade
inline const Oklab& color_feed_confirm()    { static const Oklab c = srgb_to_oklab({0.18f, 0.96f, 0.46f}); return c; } // soft mint green (OK)
inline const Oklab& color_undo_confirm()    { static const Oklab c = srgb_to_oklab({0.66f, 0.48f, 1.00f}); return c; } // soft lavender (revert)

inline const Oklab& color_temp_cold_pause() { static const Oklab c = srgb_to_oklab({0.10f, 0.42f, 1.00f}); return c; } // deep icy blue
inline const Oklab& color_temp_cool()       { static const Oklab c = srgb_to_oklab({0.22f, 0.74f, 1.00f}); return c; } // sky/ice blue
inline const Oklab& color_temp_neutral()    { static const Oklab c = srgb_to_oklab({0.94f, 0.96f, 1.00f}); return c; } // crisp pearl white
inline const Oklab& color_temp_warm()       { static const Oklab c = srgb_to_oklab({1.00f, 0.44f, 0.14f}); return c; } // warm apricot orange
inline const Oklab& color_temp_hot_pause()  { static const Oklab c = srgb_to_oklab({1.00f, 0.12f, 0.06f}); return c; } // vivid red
inline const Oklab& color_probe_amber()     { static const Oklab c = srgb_to_oklab({1.00f, 0.65f, 0.02f}); return c; } // warning amber

inline const Oklab& color_alarm(AlarmKind k) {
    static const Oklab cHigh = srgb_to_oklab({1.00f, 0.08f, 0.05f});
    static const Oklab cLow = srgb_to_oklab({0.08f, 0.36f, 1.00f});
    static const Oklab cChange = srgb_to_oklab({0.92f, 0.12f, 0.95f});
    switch (k) {
        case AlarmKind::Probe:  return color_probe_amber();
        case AlarmKind::High:   return cHigh;
        case AlarmKind::Low:    return cLow;
        case AlarmKind::Change: return cChange;
        default:                return color_warm_white();
    }
}

struct TempVisual {
    Oklab color;
    bool restricted;
    constexpr TempVisual(Oklab c=Oklab(), bool r=false) : color(c), restricted(r) {}
};

inline TempVisual temp_visual(const Config& cfg, float water_temp, bool water_temp_ok) {
    if (!water_temp_ok) return {color_probe_amber(), true};
    bool tooCold = water_temp < cfg.feed_min_temp || (cfg.low_alarm_enabled && water_temp < cfg.temp_alarm_low);
    if (tooCold) return {color_temp_cold_pause(), true};
    bool tooHot = water_temp >= cfg.feed_max_temp || water_temp >= cfg.temp_alarm_high;
    if (tooHot) return {color_temp_hot_pause(), true};

    float low = cfg.feed_min_temp;
    if (cfg.low_alarm_enabled && cfg.temp_alarm_low > low) low = cfg.temp_alarm_low;
    float high = std::min(cfg.feed_max_temp, cfg.temp_alarm_high);
    float ratio = 0.5f;
    if (high > low) ratio = clamp01((water_temp - low) / (high - low));

    if (ratio <= 0.5f) {
        return {oklab_lerp(color_temp_cool(), color_temp_neutral(), ratio * 2.f), false};
    }
    return {oklab_lerp(color_temp_neutral(), color_temp_warm(), (ratio - 0.5f) * 2.f), false};
}

enum class EffectKind {
    None,
    TempPreview,
    TempRestricted,
    FeedConfirm,      // Short-tap / remote feed bloom
    FeedLongConfirm,  // Long-press feed commit with mechanical dip-snap detent
    SkipConfirm,      // Long-press skip commit with soft cool-white detent echo
    UndoConfirm,      // Remote undo bloom
    UndoLongConfirm,  // Long-press undo commit with mechanical dip-snap detent
    AlarmAck,
};

struct Inputs {
    uint32_t now_ms = 0;
    AlarmKind alarm = AlarmKind::None;
    bool prompting = false;
    bool holding = false;
    HoldIntent hold_intent = HoldIntent::None;
    float morph_progress = 0.f; // 0 during preview, ramps 0 -> 1 over [500ms .. 1800ms]
    float water_temp = 0.f;
    bool water_temp_ok = false;
};

struct ChannelGain {
    // Typical WS2812B 5050 white-balance compensation (reduces cyan/green die dominance).
    float r = 1.00f;
    float g = 0.72f;
    float b = 0.88f;
};

// Analytical critically damped spring step (unconditionally stable, zero overshoot from rest).
struct Spring1D {
    float x = 0.f;
    float v = 0.f;
    void step(float target, float dt_sec, float tau_sec) {
        if (tau_sec <= 1e-4f || dt_sec <= 0.f) { x = target; v = 0.f; return; }
        float omega = 1.f / tau_sec;
        float diff = x - target;
        float temp = v + omega * diff;
        float decay = std::exp(-omega * dt_sec);
        x = target + (diff + temp * dt_sec) * decay;
        v = (v - omega * temp * dt_sec) * decay;
        if (x < 0.f) { x = 0.f; if (v < 0.f) v = 0.f; }
        if (x > 1.f) { x = 1.f; if (v > 0.f) v = 0.f; }
    }
};

class Engine {
    Spring1D bright_;
    Oklab color_ = color_warm_white();
    bool hasColor_ = false;
    bool hasTick_ = false;
    uint32_t lastMs_ = 0;

    EffectKind effect_ = EffectKind::None;
    uint32_t effectStart_ = 0;
    uint32_t effectDur_ = 0;
    Oklab effectColor_ = color_warm_white();

    // 1st-order Sigma-Delta error accumulators for true sub-LSB temporal dithering.
    float err_[3] = {0.f, 0.f, 0.f};
    ChannelGain gain_{};

    static Oklab intent_color(HoldIntent intent) {
        switch (intent) {
            case HoldIntent::Feed: return color_feed_confirm();
            case HoldIntent::Undo: return color_undo_confirm();
            case HoldIntent::Skip: return color_skip_dim();
            default:               return color_warm_white();
        }
    }

public:
    static constexpr float BREATH_MIN_B     = 0.19f; // ~0.026 linear (~6/255 PWM)
    static constexpr float BREATH_MAX_B     = 0.52f; // ~0.237 linear (~60/255 PWM)
    static constexpr float PREVIEW_B        = 0.47f; // ~0.190 linear (~48/255 PWM)
    static constexpr float MORPH_PEAK_B     = 0.51f; // ~0.227 linear (~58/255 PWM); calm plateau before commit
    static constexpr float CONFIRM_B        = 0.56f; // ~0.279 linear (~71/255 PWM) for short-tap bloom
    static constexpr float CANDLE_DIP_B     = 0.35f; // tiny gentle inhale right at threshold (~36/255 trough)
    static constexpr float CANDLE_FLICK_B   = 0.61f; // ~0.337 linear (~80/255 actual peak), soft & glare-free
    static constexpr float SKIP_FLICK_B     = 0.28f; // ~0.061 linear (~16/255 PWM) gentle ember flick before sleep
    static constexpr float ALARM_PEAK_B     = 0.70f; // ~0.456 linear (~116/255 PWM)

    void set_gain(ChannelGain g) { gain_ = g; }

    void trigger_temp_preview(uint32_t now_ms, const Config& cfg, float water_temp, bool water_temp_ok) {
        auto tv = temp_visual(cfg, water_temp, water_temp_ok);
        effect_ = tv.restricted ? EffectKind::TempRestricted : EffectKind::TempPreview;
        effectStart_ = now_ms;
        effectDur_ = tv.restricted ? 680UL : 420UL;
        effectColor_ = tv.color;
    }

    void trigger_effect(EffectKind kind, uint32_t now_ms) {
        effect_ = kind;
        effectStart_ = now_ms;
        switch (kind) {
            case EffectKind::FeedConfirm:
                effectDur_ = 360UL;
                effectColor_ = color_feed_confirm();
                break;
            case EffectKind::FeedLongConfirm:
                effectDur_ = 185UL; // 55 ms tiny micro-dip + 130 ms gentle candle-out flick
                effectColor_ = color_feed_confirm();
                break;
            case EffectKind::UndoConfirm:
                effectDur_ = 320UL;
                effectColor_ = color_undo_confirm();
                break;
            case EffectKind::UndoLongConfirm:
                effectDur_ = 185UL; // 55 ms tiny micro-dip + 130 ms gentle candle-out flick
                effectColor_ = color_undo_confirm();
                break;
            case EffectKind::SkipConfirm:
                effectDur_ = 120UL; // subtle ember flick before extinguishing cleanly
                effectColor_ = color_skip_dim();
                break;
            case EffectKind::AlarmAck:
                effectDur_ = 140UL;
                effectColor_ = color_;
                break;
            default:
                effectDur_ = 0;
                effect_ = EffectKind::None;
                break;
        }
    }

    float brightness() const { return bright_.x; }
    Oklab current_oklab() const { return color_; }
    EffectKind active_effect() const { return effect_; }

    // Advances continuous motion and returns floating-point PWM values in [0, 255].
    Rgb update_float_pwm(const Inputs& in, const Config& cfg) {
        float dt_ms = 5.f;
        if (hasTick_) {
            uint32_t d = uint32_t(in.now_ms - lastMs_);
            if (d == 0) d = 1;
            if (d > 50) d = 50;
            dt_ms = float(d);
        }
        hasTick_ = true;
        lastMs_ = in.now_ms;
        const float dt_sec = dt_ms * 0.001f;

        if (effect_ != EffectKind::None && uint32_t(in.now_ms - effectStart_) >= effectDur_) {
            effect_ = EffectKind::None;
        }
        // Any active hold interrupts lingering preview/fade effects cleanly.
        if (in.holding && (effect_ == EffectKind::TempPreview || effect_ == EffectKind::TempRestricted)) {
            effect_ = EffectKind::None;
        }

        Oklab targetColor = color_;
        float targetB = 0.f;
        float riseTau = 0.068f;  // ~300ms silky attack
        float fallTau = 0.115f;  // ~500ms graceful incandescent release tail
        float colorTau = 0.085f; // smooth Oklab chroma glide
        bool hasTargetColor = false;

        // 1. Highest priority: active alarm (softened rhythmic blink, never harsh 100%-0% square wave)
        if (in.alarm != AlarmKind::None) {
            effect_ = EffectKind::None;
            bool pulseOn = (in.alarm == AlarmKind::Change)
                ? ((in.now_ms % 1600UL) < 140UL || ((in.now_ms % 1600UL) >= 320UL && (in.now_ms % 1600UL) < 460UL))
                : ((in.now_ms % 1000UL) < 240UL);
            targetColor = color_alarm(in.alarm);
            hasTargetColor = true;
            targetB = pulseOn ? ALARM_PEAK_B : 0.f;
            riseTau = 0.014f; // ~45ms softened edge
            fallTau = 0.018f;
            colorTau = 0.025f;
        }
        // 2. Post-commit confirmation or short-press temp preview dwell
        else if (effect_ != EffectKind::None) {
            uint32_t el = uint32_t(in.now_ms - effectStart_);
            targetColor = effectColor_;
            hasTargetColor = true;
            if (effect_ == EffectKind::TempPreview) {
                targetB = PREVIEW_B;
                riseTau = 0.062f;
            } else if (effect_ == EffectKind::TempRestricted) {
                // Gentle double dip so restricted temp/fault feels distinct without jarring flicker
                float p = float(el) / float(effectDur_);
                bool dip = (p >= 0.36f && p < 0.62f);
                targetB = dip ? 0.15f : PREVIEW_B;
                riseTau = 0.032f;
                fallTau = 0.036f;
            } else if (effect_ == EffectKind::FeedLongConfirm || effect_ == EffectKind::UndoLongConfirm) {
                // Candle blow-out feel: tiny gentle inhale (0..55ms) -> soft muted flick (55..185ms) -> clean fade out
                if (el < 55UL) {
                    targetB = CANDLE_DIP_B;
                    fallTau = 0.028f;
                    colorTau = 0.035f;
                } else {
                    targetColor = oklab_lerp(effectColor_, color_temp_neutral(), 0.14f);
                    targetB = CANDLE_FLICK_B;
                    riseTau = 0.032f;
                    colorTau = 0.035f;
                }
            } else if (effect_ == EffectKind::FeedConfirm || effect_ == EffectKind::UndoConfirm) {
                targetB = CONFIRM_B;
                riseTau = 0.045f;
                colorTau = 0.055f;
            } else if (effect_ == EffectKind::SkipConfirm) {
                // Subtle candle-out ember flick then clean fade to dark
                targetColor = oklab_lerp(color_skip_dim(), color_temp_neutral(), 0.20f);
                targetB = SKIP_FLICK_B;
                riseTau = 0.030f;
                colorTau = 0.035f;
            } else { // AlarmAck: glide cleanly down to dark
                targetB = 0.f;
                fallTau = 0.075f;
            }
        }
        // 3. Live finger hold (responsive preview -> smooth Oklab morph after 500ms)
        else if (in.holding) {
            float u = smoothstep01(in.morph_progress);
            if (in.prompting) {
                // Holding on breathing reminder: steady warm white during <500ms, then smoothly dim to sleep (Skip)
                targetColor = (in.hold_intent == HoldIntent::Skip && u > 0.f)
                    ? oklab_lerp(color_warm_white(), color_skip_dim(), u)
                    : color_warm_white();
                hasTargetColor = true;
                targetB = (in.hold_intent == HoldIntent::Skip)
                    ? (BREATH_MAX_B * (1.f - 0.77f * u))
                    : BREATH_MAX_B;
                riseTau = 0.065f;
                fallTau = 0.095f;
                colorTau = 0.090f;
            } else {
                // Holding on dark LED: rise smoothly with water temp, then morph smoothly to Feed/Undo color
                auto tv = temp_visual(cfg, in.water_temp, in.water_temp_ok);
                bool canMorph = (in.hold_intent == HoldIntent::Feed || in.hold_intent == HoldIntent::Undo);
                targetColor = (canMorph && u > 0.f)
                    ? oklab_lerp(tv.color, intent_color(in.hold_intent), u)
                    : tv.color;
                hasTargetColor = true;
                targetB = canMorph ? (PREVIEW_B + (MORPH_PEAK_B - PREVIEW_B) * u) : PREVIEW_B;
                riseTau = 0.072f;
                fallTau = 0.095f;
                colorTau = 0.085f;
            }
        }
        // 4. Feeding reminder active: creamy warm-white 3.2s slow breath
        else if (in.prompting) {
            float phase = float(in.now_ms % 3200UL) * (2.f * PI_F / 3200.f);
            float wave = 0.5f * (std::sin(phase) + 1.f);
            float smooth = wave * wave;
            targetColor = color_warm_white();
            hasTargetColor = true;
            targetB = BREATH_MIN_B + (BREATH_MAX_B - BREATH_MIN_B) * smooth;
            riseTau = 0.090f;
            fallTau = 0.110f;
            colorTau = 0.110f;
        }
        // 5. Quiet / dark state: graceful incandescent fade to black
        else {
            targetB = 0.f;
            fallTau = 0.095f;
        }

        // Snap hidden color cleanly when dark so fade-in never leaks stale color from a prior gesture.
        if (hasTargetColor) {
            if (!hasColor_ || bright_.x < 0.015f) {
                color_ = targetColor;
                hasColor_ = true;
            } else {
                float cAlpha = 1.f - std::exp(-dt_sec / colorTau);
                color_ = oklab_lerp(color_, targetColor, cAlpha);
            }
        }

        float tau = (targetB >= bright_.x) ? riseTau : fallTau;
        bright_.step(targetB, dt_sec, tau);

        // Clean zero floor to eliminate stray sub-LSB twinkles when LED is dark.
        if (targetB == 0.f && bright_.x < 0.012f) {
            bright_.x = 0.f;
            bright_.v = 0.f;
            return {0.f, 0.f, 0.f};
        }

        float intensity = std::pow(clamp01(bright_.x), 2.2f);
        Rgb lin = oklab_to_linear(color_);
        return {
            clamp01(lin.r * intensity * gain_.r) * 255.f,
            clamp01(lin.g * intensity * gain_.g) * 255.f,
            clamp01(lin.b * intensity * gain_.b) * 255.f,
        };
    }

    // Quantizes floating-point PWM to 8-bit WS2812B output via 1st-order Sigma-Delta dithering.
    Rgb8 render(const Inputs& in, const Config& cfg) {
        Rgb pwm = update_float_pwm(in, cfg);
        float peak = std::max(pwm.r, std::max(pwm.g, pwm.b));
        if (peak < 0.25f) {
            err_[0] = err_[1] = err_[2] = 0.f;
            return {0, 0, 0};
        }
        float vals[3] = {pwm.r, pwm.g, pwm.b};
        uint8_t out[3] = {0, 0, 0};
        for (int i = 0; i < 3; ++i) {
            if (vals[i] <= 0.f) {
                err_[i] = 0.f;
                out[i] = 0;
                continue;
            }
            float acc = vals[i] + err_[i];
            int q = int(std::floor(acc));
            if (q < 0) q = 0;
            if (q > 255) q = 255;
            err_[i] = acc - float(q);
            // Keep accumulator bounded in [-1, 1]
            if (err_[i] > 1.f) err_[i] = 1.f;
            if (err_[i] < -1.f) err_[i] = -1.f;
            out[i] = uint8_t(q);
        }
        return {out[0], out[1], out[2]};
    }
};

} // namespace led
} // namespace aqua
