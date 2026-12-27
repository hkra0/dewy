"""
DS18B20 1-Wire 温度传感器驱动
DS18B20 1-Wire Temperature Sensor

注意 (Note): 
不需要额外安装 Python 库，但必须在树莓派配置中开启 1-Wire 功能 (raspi-config -> Interfacing Options -> 1-Wire)。
通常用于防水型土壤或液体温度探头。
"""
import glob
import logging
import os

from core.logfold import log_failure, log_recovery

logger = logging.getLogger(__name__)


class Driver:
    def __init__(self, **kwargs):
        self.device_id = kwargs.get("device_id")  # e.g., "28-00000xxxxxxx"
        self.field = str(kwargs.get("field") or "temperature").strip() or "temperature"
        self.base_dir = kwargs.get("base_dir", "/sys/bus/w1/devices/")
        self.device_file = None
        self._discover_device()
        if not self.device_file:
            logger.warning("未发现 DS18B20 1-Wire 探头（请确认已启用 1-Wire），将在后续读取时重试探测")

    def _discover_device(self):
        if self.device_id:
            self.device_file = os.path.join(self.base_dir, self.device_id, "w1_slave")
            return True
        matches = sorted(glob.glob(os.path.join(self.base_dir, "28*")))
        if matches:
            self.device_file = os.path.join(matches[0], "w1_slave")
            return True
        self.device_file = None
        return False

    def _read_temp_raw(self):
        if (not self.device_file or not os.path.exists(self.device_file)) and not self.device_id:
            self._discover_device()
        if not self.device_file or not os.path.exists(self.device_file):
            return []
        try:
            with open(self.device_file, "r", encoding="utf-8") as f:
                return f.readlines()
        except OSError:
            return []

    def read(self):
        key = f"ds18b20:{self.device_id or 'auto'}:{self.field}"
        lines = self._read_temp_raw()

        # 验证读取是否成功 (YES表示CRC校验通过)
        if not lines or len(lines) < 2 or not lines[0].strip().endswith("YES"):
            log_failure(logger, key, "DS18B20 读取或 CRC 校验失败 (%s)", self.device_id or "auto")
            return {}

        equals_pos = lines[1].find("t=")
        if equals_pos == -1:
            log_failure(logger, key, "DS18B20 报文缺少 t= 字段 (%s)", self.device_id or "auto")
            return {}

        try:
            raw_milli = int(lines[1][equals_pos + 2:].strip())
        except ValueError:
            log_failure(logger, key, "DS18B20 温度数值解析失败 (%s)", self.device_id or "auto")
            return {}

        # 85000 (85.0℃) 为 DS18B20 上电复位寄存器默认值，排除误读；超出器件工作范围 [-55, 125] 同样丢弃
        if raw_milli == 85000 or raw_milli < -55000 or raw_milli > 125000:
            log_failure(logger, key, "DS18B20 读数异常被过滤: %.2f℃", raw_milli / 1000.0)
            return {}

        log_recovery(logger, key, "DS18B20 读取已恢复 (%s)", self.device_id or "auto")
        return {self.field: round(raw_milli / 1000.0, 2)}
