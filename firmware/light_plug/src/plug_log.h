#pragma once

#include <Arduino.h>
#include <cstdarg>
#include <cstdio>

// 有界远程日志缓冲：同时写 Serial 并存进 24 行环形队列供 MQTT 维护上报。
// 占用极小 RAM (~2.8 KB)，不落盘、防堆碎片。
class PlugLog {
public:
    static constexpr size_t kCap = 24;
    static constexpr size_t kLineLen = 112;

    void logf(const char* fmt, ...) {
        char buf[kLineLen];
        va_list ap;
        va_start(ap, fmt);
        vsnprintf(buf, sizeof(buf), fmt, ap);
        va_end(ap);

        Serial.println(buf);
        if (count_ == kCap) {
            head_ = (head_ + 1) % kCap;
            ++dropped_;
        } else {
            ++count_;
        }
        size_t idx = (head_ + count_ - 1) % kCap;
        strncpy(lines_[idx], buf, kLineLen - 1);
        lines_[idx][kLineLen - 1] = '\0';
    }

    bool pop(char* out, size_t out_len) {
        if (count_ == 0) return false;
        strncpy(out, lines_[head_], out_len - 1);
        out[out_len - 1] = '\0';
        head_ = (head_ + 1) % kCap;
        --count_;
        return true;
    }

    uint32_t dropped() const { return dropped_; }

private:
    char lines_[kCap][kLineLen]{};
    size_t head_ = 0;
    size_t count_ = 0;
    uint32_t dropped_ = 0;
};

extern PlugLog plug_log;
