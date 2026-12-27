import logging

try:
    import smbus2
except ImportError:  # 非树莓派环境下允许导入本模块，实例化时再报错
    smbus2 = None

from core.logfold import log_failure, log_recovery

logger = logging.getLogger(__name__)


class INA219_UPS:
    def __init__(self, **kwargs):
        self.bus_num = int(kwargs.get("bus", kwargs.get("i2c_port", 1)))
        addr = kwargs.get("address", 0x43)
        self.address = int(addr.strip(), 0) if isinstance(addr, str) else int(addr)
        self._config_bytes = list(kwargs.get("config_bytes", [0x39, 0x9F]))
        self._cal_bytes = list(kwargs.get("calibration_bytes", [0x1A, 0x00]))
        self._current_lsb_ma = float(kwargs.get("current_lsb_ma", 1.0))
        self._needs_reinit = False

        if smbus2 is None:
            raise ImportError("未安装 smbus2，INA219 不可用（pip install smbus2）")

        self.bus = None
        self._open_bus()

    def _apply_registers(self, bus=None):
        target = self.bus if bus is None else bus
        cfg = getattr(self, "_config_bytes", [0x39, 0x9F])
        cal = getattr(self, "_cal_bytes", [0x1A, 0x00])
        target.write_i2c_block_data(self.address, 0x00, cfg)
        target.write_i2c_block_data(self.address, 0x05, cal)
        self._needs_reinit = False

    def _open_bus(self):
        if smbus2 is None:
            return False
        bus = None
        try:
            bus = smbus2.SMBus(self.bus_num)
            self._apply_registers(bus)
            self.bus = bus
            return True
        except Exception as e:
            # smbus2.SMBus 没有 __del__，寄存器写入失败时必须显式关闭释放 /dev/i2c-* FD
            if bus is not None:
                try:
                    bus.close()
                except Exception:
                    pass
            log_failure(
                logger, f"ina219:open:{self.bus_num}:{self.address}",
                "INA219 初始化失败 (bus=%s addr=0x%02X): %s",
                self.bus_num, self.address, e, level=logging.ERROR,
            )
            self.bus = None
            return False

    def read(self):
        if not self.bus and not self._open_bus():
            return {}

        key = f"ina219:read:{self.bus_num}:{self.address}"
        try:
            if getattr(self, "_needs_reinit", False):
                self._apply_registers()
            v_bytes = self.bus.read_i2c_block_data(self.address, 0x02, 2)
            c_bytes = self.bus.read_i2c_block_data(self.address, 0x04, 2)
            v_raw = ((v_bytes[0] << 8) | v_bytes[1]) >> 3
            c_raw = (c_bytes[0] << 8) | c_bytes[1]
            if c_raw > 32767:
                c_raw -= 65536
            voltage = v_raw * 0.004

            # 仅在有总线电压却读出 0 mA 时检查校准寄存器是否因欠压复位清零，
            # 正常读数保持精确 2 次 I2C 读事务（不增总线负担）。
            if c_raw == 0 and voltage > 0.5:
                cal_bytes = self.bus.read_i2c_block_data(self.address, 0x05, 2)
                if ((cal_bytes[0] << 8) | cal_bytes[1]) == 0:
                    self._apply_registers()
                    c_bytes = self.bus.read_i2c_block_data(self.address, 0x04, 2)
                    c_raw = (c_bytes[0] << 8) | c_bytes[1]
                    if c_raw > 32767:
                        c_raw -= 65536

            log_recovery(logger, key, "INA219 电压/电流读取已恢复 (bus=%s)", self.bus_num)
            lsb = getattr(self, "_current_lsb_ma", 1.0)
            return {"voltage": round(voltage, 2), "current": round(c_raw * lsb, 1)}
        except (OSError, IndexError) as e:
            self._needs_reinit = True
            log_failure(logger, key, "INA219 电压/电流读取失败 (bus=%s): %s", self.bus_num, e)
            return {}
