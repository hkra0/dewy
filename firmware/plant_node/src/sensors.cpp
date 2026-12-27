#include "maintenance.h"
#include "sensors.h"
#include "config.h"
#include <Wire.h>
#include <Adafruit_AHTX0.h>
#include <Adafruit_BMP280.h>
#include <OneWire.h>
#include <DallasTemperature.h>
#include <algorithm>

static Adafruit_BMP280 bmp;
static OneWire oneWire(DS18B20_PIN);
static DallasTemperature ds18b20(&oneWire);

static bool aht_online = false;
static bool bmp_online = false;
static uint32_t last_aht_probe_ms = 0;
static uint32_t last_bmp_probe_ms = 0;
static uint32_t last_ds_probe_ms = 0;
static constexpr uint32_t I2C_REPROBE_INTERVAL_MS = 30000UL;
static aqua::Sample water;
static aqua::ProbeQuality probe;
static bool converting = true;
static uint32_t conversion_started = 0;

static void configure_bmp() {
    bmp.setSampling(Adafruit_BMP280::MODE_NORMAL,
                    Adafruit_BMP280::SAMPLING_X2,
                    Adafruit_BMP280::SAMPLING_X16,
                    Adafruit_BMP280::FILTER_X16,
                    Adafruit_BMP280::STANDBY_MS_500);
}

// Non-blocking environment sampling state machine (keeps LED & touch loop at ~200 Hz).
enum class EnvPhase { Idle, AhtTrigger, AhtWait, AhtGap, BmpSample };
static EnvPhase env_phase = EnvPhase::Idle;
static bool env_started = false;
static uint32_t env_cycle_start = 0;
static uint32_t env_step_at = 0;
static float aht_temps[5];
static float aht_hums[5];
static int aht_idx = 0;
static int aht_valid = 0;
static float bmp_samples[3];
static int bmp_idx = 0;
static int bmp_valid = 0;
static SensorReadings staging = {};
static SensorReadings latest = {};

static bool aht_read_status(uint8_t& status) {
    if (Wire.requestFrom(uint8_t(AHTX0_I2CADDR_DEFAULT), uint8_t(1)) != 1) return false;
    status = static_cast<uint8_t>(Wire.read());
    return true;
}

static bool aht_send_calibrate(uint8_t cmd, uint8_t& status) {
    Wire.beginTransmission(uint8_t(AHTX0_I2CADDR_DEFAULT));
    Wire.write(cmd);
    Wire.write(uint8_t(0x08));
    Wire.write(uint8_t(0x00));
    if (Wire.endTransmission() != 0) return false;
    uint32_t start = millis();
    while (uint32_t(millis() - start) < 40) {
        delay(5);
        if (!aht_read_status(status)) return false;
        if (!(status & AHTX0_STATUS_BUSY)) break;
    }
    return !(status & AHTX0_STATUS_BUSY) && (status & AHTX0_STATUS_CALIBRATED);
}

// 有界 AHT20 初始化：Adafruit_AHTX0::begin() 内部有两处无超时 while(BUSY) 死循环，
// 且 AHTX0_CMD_CALIBRATE(0xE1) 是 AHT10 指令，AHT20 规范使用 0xBE 0x08 0x00。
static bool aht_init_bounded() {
    Wire.beginTransmission(uint8_t(AHTX0_I2CADDR_DEFAULT));
    Wire.write(uint8_t(AHTX0_CMD_SOFTRESET));
    if (Wire.endTransmission() != 0) return false;
    delay(20);

    uint8_t status = 0xFF;
    uint32_t start = millis();
    while (uint32_t(millis() - start) < 40) {
        if (!aht_read_status(status)) return false;
        if (!(status & AHTX0_STATUS_BUSY)) break;
        delay(5);
    }
    if (status & AHTX0_STATUS_BUSY) return false;

    if (!(status & AHTX0_STATUS_CALIBRATED)) {
        // 优先尝试 AHT20 校准指令 (0xBE)，失败再回退 AHT10 (0xE1)
        if (!aht_send_calibrate(0xBE, status)) {
            aht_send_calibrate(uint8_t(AHTX0_CMD_CALIBRATE), status);
        }
    }
    return !(status & AHTX0_STATUS_BUSY) && (status & AHTX0_STATUS_CALIBRATED);
}

static bool scan_i2c_bus(int sda, int scl) {
    Wire.end();
    Wire.begin(sda, scl);
    Wire.setClock(100000); // 100kHz 标准速率
    Wire.setTimeOut(50);   // 防止 SDA/SCL 卡死导致 I2C 永久阻塞
    delay(50);

    RemoteSerial.printf("🔍 扫描 I2C (SDA=%d, SCL=%d): ", sda, scl);
    int count = 0;
    for (uint8_t addr = 1; addr < 127; addr++) {
        Wire.beginTransmission(addr);
        if (Wire.endTransmission() == 0) {
            RemoteSerial.printf("[0x%02X] ", addr);
            count++;
        }
    }
    if (count == 0) {
        RemoteSerial.println("(无响应)");
        return false;
    } else {
        RemoteSerial.printf("共发现 %d 个设备\n", count);
        return true;
    }
}

void sensors_init() {
    RemoteSerial.println("📡 初始化传感器...");

    // 先尝试配置的 SDA=12, SCL=13
    bool found = scan_i2c_bus(SDA_PIN, SCL_PIN);
    if (!found) {
        // 若未找到，尝试引脚对调 SDA=13, SCL=12 (防线序反接容错)
        if (scan_i2c_bus(SCL_PIN, SDA_PIN)) {
            RemoteSerial.println("💡 提示: 检测到 I2C 引脚反接，已自动纠正并接管总线");
        } else {
            // 两次都未找到设备时恢复默认引脚顺序，避免总线停留在反接引脚上影响后续恢复
            Wire.end();
            Wire.begin(SDA_PIN, SCL_PIN);
            Wire.setClock(100000);
            Wire.setTimeOut(50);
        }
    }

    // 1. 初始化 AHT20（有界超时，避免总线异常时死等）
    if (aht_init_bounded()) {
        aht_online = true;
        RemoteSerial.println("✅ AHT20 初始化成功!");
    } else {
        aht_online = false;
        last_aht_probe_ms = millis();
        RemoteSerial.println("⚠️ 未找到 AHT20 传感器 (检查是否接线或地址)");
    }

    // 2. 初始化 BMP280 (尝试 0x77 与 0x76)
    if (bmp.begin(0x77) || bmp.begin(0x76)) {
        bmp_online = true;
        configure_bmp();
        RemoteSerial.println("✅ BMP280 初始化成功!");
    } else {
        bmp_online = false;
        last_bmp_probe_ms = millis();
        RemoteSerial.println("⚠️ 未找到 BMP280 传感器 (检查是否接线或地址)");
    }

    // 3. 初始化 DS18B20
    ds18b20.begin();
    ds18b20.setWaitForConversion(false); // 非阻塞转换请求
    ds18b20.setResolution(12);
    ds18b20.requestTemperatures();
    conversion_started = millis();
    last_ds_probe_ms = conversion_started;
}

aqua::Sample sensors_water() {
    const uint32_t now = millis();
    water = probe.snapshot(now);
    if (converting && uint32_t(now - conversion_started) >= 800) {
        // Completed 12-bit conversion (750 ms spec + 50 ms margin); 85 C indicates a possible reset.
        water = probe.converted(ds18b20.getTempCByIndex(0), now);
        converting = false;
    }
    if (!converting && uint32_t(now - conversion_started) >= SENSOR_INTERVAL_MS) {
        // 开机时探头未插好会导致 devices==0 永久卡死在 probe_fault；
        // 每 30s 先用 ~1ms oneWire.reset() 探测总线上是否有器件，存在再重新枚举。
        if (ds18b20.getDeviceCount() == 0 && uint32_t(now - last_ds_probe_ms) >= I2C_REPROBE_INTERVAL_MS) {
            last_ds_probe_ms = now;
            if (oneWire.reset()) {
                ds18b20.begin();
                ds18b20.setWaitForConversion(false);
                ds18b20.setResolution(12);
                if (ds18b20.getDeviceCount() > 0) {
                    RemoteSerial.println("✅ DS18B20 探头热插拔恢复成功!");
                }
            }
        }
        ds18b20.requestTemperatures();
        conversion_started = now;
        converting = true;
    }
    return water;
}

static void finish_aht() {
    if (aht_valid >= 3) {
        std::sort(aht_temps, aht_temps + aht_valid);
        std::sort(aht_hums, aht_hums + aht_valid);
        // 掐头去尾：剔除最小与最大值各 1 个，取中间均值
        float sum_t = 0.0f, sum_h = 0.0f;
        for (int i = 1; i < aht_valid - 1; i++) {
            sum_t += aht_temps[i];
            sum_h += aht_hums[i];
        }
        int trimmed = aht_valid - 2;
        staging.temperature = sum_t / trimmed;
        staging.humidity = sum_h / trimmed;
        staging.temp_ok = true;
        staging.hum_ok = true;
    } else if (aht_valid > 0) {
        float sum_t = 0.0f, sum_h = 0.0f;
        for (int i = 0; i < aht_valid; i++) {
            sum_t += aht_temps[i];
            sum_h += aht_hums[i];
        }
        staging.temperature = sum_t / aht_valid;
        staging.humidity = sum_h / aht_valid;
        staging.temp_ok = true;
        staging.hum_ok = true;
    } else {
        aht_online = false;
    }
}

static void finish_bmp() {
    if (bmp_valid >= 3) {
        std::sort(bmp_samples, bmp_samples + bmp_valid);
        staging.pressure = bmp_samples[1]; // 中位数
        staging.press_ok = true;
    } else if (bmp_valid > 0) {
        staging.pressure = bmp_samples[0];
        staging.press_ok = true;
    } else {
        bmp_online = false;
    }
}

static void commit_env() {
    latest.temperature = staging.temperature;
    latest.temp_ok = staging.temp_ok;
    latest.humidity = staging.humidity;
    latest.hum_ok = staging.hum_ok;
    latest.pressure = staging.pressure;
    latest.press_ok = staging.press_ok;
    env_phase = EnvPhase::Idle;
}

static void start_bmp_or_commit(uint32_t now) {
    if (bmp_online) {
        bmp_idx = 0;
        bmp_valid = 0;
        env_step_at = now;
        env_phase = EnvPhase::BmpSample;
    } else {
        commit_env();
    }
}

void sensors_tick() {
    const uint32_t now = millis();
    if (env_phase == EnvPhase::Idle) {
        if (env_started && uint32_t(now - env_cycle_start) < SENSOR_INTERVAL_MS) return;
        env_started = true;
        env_cycle_start = now;
        staging = {};
        if (!aht_online && uint32_t(now - last_aht_probe_ms) >= I2C_REPROBE_INTERVAL_MS) {
            last_aht_probe_ms = now;
            aht_online = aht_init_bounded();
        }
        if (!bmp_online && uint32_t(now - last_bmp_probe_ms) >= I2C_REPROBE_INTERVAL_MS) {
            last_bmp_probe_ms = now;
            bmp_online = (bmp.begin(0x77) || bmp.begin(0x76));
            if (bmp_online) configure_bmp();
        }
        if (aht_online) {
            aht_idx = 0;
            aht_valid = 0;
            env_phase = EnvPhase::AhtTrigger;
        } else {
            start_bmp_or_commit(now);
        }
        return;
    }

    if (env_phase == EnvPhase::AhtTrigger) {
        Wire.beginTransmission(uint8_t(AHTX0_I2CADDR_DEFAULT));
        Wire.write(uint8_t(AHTX0_CMD_TRIGGER));
        Wire.write(uint8_t(0x33));
        Wire.write(uint8_t(0x00));
        if (Wire.endTransmission() == 0) {
            env_step_at = now;
            env_phase = EnvPhase::AhtWait;
        } else {
            aht_idx++;
            if (aht_idx < 5) { env_step_at = now; env_phase = EnvPhase::AhtGap; }
            else { finish_aht(); start_bmp_or_commit(now); }
        }
        return;
    }

    if (env_phase == EnvPhase::AhtWait) {
        uint32_t waited = uint32_t(now - env_step_at);
        if (waited < 80) return;
        uint8_t data[6] = {};
        if (Wire.requestFrom(uint8_t(AHTX0_I2CADDR_DEFAULT), uint8_t(6)) == 6) {
            for (int i = 0; i < 6; i++) data[i] = Wire.read();
            if ((data[0] & AHTX0_STATUS_BUSY) && waited < 160) return;
            if (!(data[0] & AHTX0_STATUS_BUSY)) {
                uint32_t h = (uint32_t(data[1]) << 12) | (uint32_t(data[2]) << 4) | (data[3] >> 4);
                float hum = (float(h) * 100.0f) / 1048576.0f;
                uint32_t t = (uint32_t(data[3] & 0x0F) << 16) | (uint32_t(data[4]) << 8) | data[5];
                float temp = (float(t) * 200.0f / 1048576.0f) - 50.0f;
                if (temp > -40.0f && temp < 85.0f && hum >= 0.0f && hum <= 100.0f) {
                    aht_temps[aht_valid] = temp;
                    aht_hums[aht_valid] = hum;
                    aht_valid++;
                }
            }
        } else if (waited < 160) {
            return;
        }
        aht_idx++;
        if (aht_idx < 5) { env_step_at = now; env_phase = EnvPhase::AhtGap; }
        else { finish_aht(); start_bmp_or_commit(now); }
        return;
    }

    if (env_phase == EnvPhase::AhtGap) {
        if (uint32_t(now - env_step_at) >= 25) env_phase = EnvPhase::AhtTrigger;
        return;
    }

    if (env_phase == EnvPhase::BmpSample) {
        if (bmp_idx > 0 && uint32_t(now - env_step_at) < 20) return;
        float pres = bmp.readPressure();
        if (!isnan(pres) && pres > 30000.0f && pres < 120000.0f) {
            bmp_samples[bmp_valid++] = pres / 100.0f; // 转换为 hPa
        }
        bmp_idx++;
        env_step_at = now;
        if (bmp_idx >= 3) {
            finish_bmp();
            commit_env();
        }
    }
}

SensorReadings sensors_read() {
    SensorReadings r = latest;
    r.water_temp = water.value;
    r.water_temp_ok = water.valid;
    r.water_temp_age = water.age;
    return r;
}
