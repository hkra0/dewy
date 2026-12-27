import logging
import time

try:
    import smbus2
except ImportError:  # 非树莓派环境下允许导入本模块，实例化时再报错
    smbus2 = None

from core.logfold import log_failure, log_recovery

logger = logging.getLogger(__name__)


def _sht30_crc8(msb, lsb):
    """Sensirion SHT30 CRC-8 (多项式 0x31, 初值 0xFF)。"""
    crc = 0xFF
    for byte in (msb, lsb):
        crc ^= byte
        for _ in range(8):
            if crc & 0x80:
                crc = ((crc << 1) ^ 0x31) & 0xFF
            else:
                crc = (crc << 1) & 0xFF
    return crc


class SHT30:
    def __init__(self, **kwargs):
        self.bus_num = int(kwargs.get("bus", kwargs.get("i2c_port", 1)))
        addr = kwargs.get("address", 0x44)
        self.address = int(addr.strip(), 0) if isinstance(addr, str) else int(addr)

        if smbus2 is None:
            raise ImportError("未安装 smbus2，SHT30 不可用（pip install smbus2）")

        self.bus = None
        self._open_bus()

    def _open_bus(self):
        if smbus2 is None:
            return False
        try:
            self.bus = smbus2.SMBus(self.bus_num)
            return True
        except Exception as e:
            log_failure(
                logger, f"sht30:open:{self.bus_num}:{self.address}",
                "SHT30 初始化失败 (bus=%s addr=0x%02X): %s",
                self.bus_num, self.address, e, level=logging.ERROR,
            )
            self.bus = None
            return False

    def read(self, samples=7):
        if not self.bus and not self._open_bus():
            return {}

        temps = []
        rhs = []
        consecutive_failures = 0
        key = f"sht30:read:{self.bus_num}:{self.address}"
        for _ in range(samples):
            sample_ok = False
            for attempt in range(3):
                try:
                    self.bus.write_i2c_block_data(self.address, 0x24, [0x00])
                    time.sleep(0.05)

                    data = self.bus.read_i2c_block_data(self.address, 0x00, 6)
                    if len(data) < 6:
                        raise ValueError("SHT30 返回字节不足")
                    if _sht30_crc8(data[0], data[1]) != data[2] or _sht30_crc8(data[3], data[4]) != data[5]:
                        raise ValueError("SHT30 CRC 校验失败")
                    t = -45.0 + (175.0 * float((data[0] << 8) | data[1]) / 65535.0)
                    h = 100.0 * (float((data[3] << 8) | data[4]) / 65535.0)
                    if not (-40.0 <= t <= 100.0 and 0.0 <= h <= 100.0):
                        raise ValueError(f"SHT30 读数超物理范围: t={t:.2f} h={h:.1f}")
                    temps.append(t)
                    rhs.append(max(0.0, min(100.0, h)))
                    sample_ok = True
                    consecutive_failures = 0
                    break
                except Exception:
                    # 软复位后重试；复位本身失败也只能继续重试
                    try:
                        self.bus.write_i2c_block_data(self.address, 0x30, [0xA2])
                    except OSError as e:
                        logger.debug("SHT30 软复位失败: %s", e)
                    if attempt < 2:
                        time.sleep(0.1)
            if not sample_ok:
                consecutive_failures += 1
                # 总线彻底离线时提前熔断，避免 7×3 次重试长时间霸占全局 sensor_lock
                if consecutive_failures >= 2 and not temps:
                    break

        if not temps:
            log_failure(logger, key, "SHT30 读取失败 (bus=%s addr=0x%02X)", self.bus_num, self.address)
            return {}

        log_recovery(logger, key, "SHT30 读取已恢复 (bus=%s addr=0x%02X)", self.bus_num, self.address)
        temps.sort()
        rhs.sort()
        trim = len(temps) // 4
        if trim > 0:
            valid_temps = temps[trim:-trim]
            valid_rhs = rhs[trim:-trim]
        else:
            valid_temps = temps
            valid_rhs = rhs

        avg_t = sum(valid_temps) / len(valid_temps)
        avg_h = sum(valid_rhs) / len(valid_rhs)
        return {"temperature": round(avg_t, 2), "humidity": round(avg_h, 1)}
