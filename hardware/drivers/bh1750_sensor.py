"""
BH1750 环境光照强度(Lux)传感器驱动
BH1750 Ambient Light Sensor Driver

依赖 (Dependencies):
pip install smbus2
"""
import logging
import time

try:
    import smbus2
except ImportError:
    smbus2 = None

from core.logfold import log_failure, log_recovery

logger = logging.getLogger(__name__)


class Driver:
    def __init__(self, **kwargs):
        if smbus2 is None:
            raise ImportError("Please install smbus2: pip install smbus2")

        self.port = int(kwargs.get("bus", kwargs.get("i2c_port", 1)))

        addr_config = kwargs.get("address", "0x23")
        self.address = int(addr_config.strip(), 0) if isinstance(addr_config, str) else int(addr_config)

        # 0x20: One-Time High Resolution Mode (1 lx resolution, typ 120ms / max 180ms)
        # 在打开 /dev/i2c 之前先解析全部参数，防止非法配置抛出 ValueError 时泄漏 I2C FD
        cmd_cfg = kwargs.get("measure_cmd", 0x20)
        self.measure_cmd = int(cmd_cfg.strip(), 0) if isinstance(cmd_cfg, str) else int(cmd_cfg)
        self.wait_sec = float(kwargs.get("wait_sec", 0.18))

        self.bus = smbus2.SMBus(self.port)

    def read(self):
        key = f"bh1750:read:{self.port}:{self.address}"
        try:
            self.bus.write_byte(self.address, self.measure_cmd)
            if self.wait_sec > 0:
                time.sleep(self.wait_sec)
            msg = smbus2.i2c_msg.read(self.address, 2)
            self.bus.i2c_rdwr(msg)
            data = list(msg)
            illuminance = ((data[0] << 8) | data[1]) / 1.2
            log_recovery(logger, key, "BH1750 光照读取已恢复 (bus=%s)", self.port)
            return {"illuminance": round(illuminance, 2)}
        except Exception as e:
            log_failure(logger, key, "BH1750 读取失败 (bus=%s addr=0x%02X): %s", self.port, self.address, e)
            return {}
