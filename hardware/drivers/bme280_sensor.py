"""
BME280 / BMP280 温湿度气压传感器驱动
BME280 / BMP280 Temperature, Humidity, and Pressure Sensor

依赖 (Dependencies):
pip install smbus2 RPi.bme280
"""
import logging
import time

try:
    import smbus2
    import bme280
except ImportError:
    smbus2 = None

from core.logfold import log_failure, log_recovery

logger = logging.getLogger(__name__)


class Driver:
    def __init__(self, **kwargs):
        if smbus2 is None:
            raise ImportError("Please install dependencies: pip install smbus2 RPi.bme280")

        self.port = int(kwargs.get("bus", kwargs.get("i2c_port", 1)))

        # 处理地址格式，支持配置中写入 "0x76" / "0X76" 或直接 118
        addr_config = kwargs.get("address", "0x76")
        self.address = int(addr_config.strip(), 0) if isinstance(addr_config, str) else int(addr_config)

        bus = smbus2.SMBus(self.port)

        # 加载并缓存校准参数，避免每次 sample() 重复经 I2C 读取 32 字节校准寄存器
        try:
            self.calibration_params = bme280.load_calibration_params(bus, self.address)
            self.bus = bus
        except Exception as e:
            try:
                bus.close()
            except Exception:
                pass
            raise RuntimeError(f"Failed to load BME280 calibration on address {hex(self.address)}: {e}")

    def read(self, samples=3):
        key = f"bme280:read:{self.port}:{self.address}"
        temps = []
        hums = []
        press = []
        last_err = None
        for i in range(samples):
            try:
                data = bme280.sample(self.bus, self.address, self.calibration_params)
                if -40.0 <= data.temperature <= 85.0 and 0.0 <= data.humidity <= 100.0 and 300.0 <= data.pressure <= 1200.0:
                    temps.append(data.temperature)
                    hums.append(data.humidity)
                    press.append(data.pressure)
            except Exception as e:
                last_err = e
            if i < samples - 1:
                time.sleep(0.02)

        if not temps:
            log_failure(logger, key, "BME280 读取失败 (bus=%s addr=0x%02X): %s", self.port, self.address, last_err)
            return {}

        log_recovery(logger, key, "BME280 读取已恢复 (bus=%s addr=0x%02X)", self.port, self.address)
        temps.sort()
        hums.sort()
        press.sort()
        mid = len(temps) // 2
        return {
            "temperature": round(temps[mid], 2),
            "humidity": round(hums[mid], 1),
            "pressure": round(press[mid], 2)
        }
