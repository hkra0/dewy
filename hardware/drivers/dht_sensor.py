"""
常见的温湿度传感器 (DHT11 / DHT22) 驱动
Common Temperature and Humidity Sensor Driver (DHT11 / DHT22)

依赖 (Dependencies):
sudo pip3 install Adafruit_DHT
"""

import logging
import math

try:
    import Adafruit_DHT
except ImportError:
    Adafruit_DHT = None

from core.logfold import log_failure, log_recovery

logger = logging.getLogger(__name__)


class Driver:
    def __init__(self, **kwargs):
        if Adafruit_DHT is None:
            raise ImportError("Please install Adafruit_DHT library: sudo pip3 install Adafruit_DHT")

        sensor_model = str(kwargs.get("model", "DHT22")).upper()
        if sensor_model == "DHT11":
            self.sensor = Adafruit_DHT.DHT11
        else:
            self.sensor = Adafruit_DHT.DHT22

        self.pin = kwargs.get("pin")
        if self.pin is None:
            raise ValueError("DHT sensor requires a 'pin' in configuration.")
        # 默认 read_retry 会重试 15 次 × 2s = 30s 占住全局 sensor_lock，改为有界短重试
        self.retries = max(1, int(kwargs.get("retries", 3)))
        self.delay_seconds = max(0.1, float(kwargs.get("delay_seconds", 0.5)))

    def read(self):
        key = f"dht:read:{self.pin}"
        try:
            humidity, temperature = Adafruit_DHT.read_retry(
                self.sensor, self.pin, retries=self.retries, delay_seconds=self.delay_seconds
            )
        except Exception as e:
            log_failure(logger, key, "DHT 读取失败 (pin=%s): %s", self.pin, e)
            return {}

        if (humidity is not None and temperature is not None
                and math.isfinite(temperature) and math.isfinite(humidity)
                and -40.0 <= temperature <= 80.0 and 0.0 <= humidity <= 100.0):
            log_recovery(logger, key, "DHT 读取恢复 (pin=%s)", self.pin)
            return {
                "temperature": round(float(temperature), 2),
                "humidity": round(float(humidity), 2),
            }
        log_failure(logger, key, "DHT 读数无效/超时 (pin=%s, T=%r H=%r)", self.pin, temperature, humidity)
        return {}
