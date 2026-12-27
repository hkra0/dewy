try:
    import RPi.GPIO as GPIO
except ImportError:
    GPIO = None
import logging
import time

logger = logging.getLogger(__name__)

class GPIO_Relay:
    def __init__(self, **kwargs):
        self.pin = int(kwargs.get("pin", 4))
        self.active_low = bool(kwargs.get("active_low", True))

        if GPIO is None:
            raise ImportError(f"未安装 RPi.GPIO，GPIO 继电器 pin={self.pin} 不可用")

        self.on_state = GPIO.LOW if self.active_low else GPIO.HIGH
        self.off_state = GPIO.HIGH if self.active_low else GPIO.LOW

        GPIO.setwarnings(False)
        GPIO.setmode(GPIO.BCM)
        self._set_off()

    def _set_off(self):
        """将继电器切回安全断开态。

        active_low=True：切为输入高阻态，避免 3.3V Pi 引脚灌电流误触发 5V 光耦板；
        active_low=False：主动驱动 LOW，避免 MOSFET/高电平模块栅极悬空误触发。
        """
        if self.active_low:
            GPIO.setup(self.pin, GPIO.IN)
        else:
            GPIO.setup(self.pin, GPIO.OUT)
            GPIO.output(self.pin, self.off_state)

    def trigger(self, state=None, duration=None, **kwargs):
        """驱动继电器。

        - state=False：显式断开（急停 / 关灯）
        - state=True 且未指定 duration：保持通电（常亮补光灯等）
        - 指定 duration（或 state=None 时默认 0.5s）：通电 duration 秒后断开（水泵点动 / 闪拍）
        其余 kwargs（如 mqtt_client / retain）静默忽略以兼容通用执行器调用。
        """
        if not GPIO:
            return False
        try:
            if state is False:
                self._set_off()
                return True
            if state is True and duration is None:
                GPIO.setup(self.pin, GPIO.OUT)
                GPIO.output(self.pin, self.on_state)
                return True
            pulse_sec = 0.5 if duration is None else max(0.0, float(duration))
            GPIO.setup(self.pin, GPIO.OUT)
            GPIO.output(self.pin, self.on_state)
            try:
                time.sleep(pulse_sec)
            finally:
                self._set_off()
            return True
        except Exception as e:
            logger.error("GPIO 继电器 pin=%s 动作失败: %s", self.pin, e)
            # 无论如何切回安全断开态，避免水泵卡在通电状态
            try:
                self._set_off()
            except Exception:
                logger.critical("⚠️ GPIO pin=%s 无法复位为安全断开态，水泵可能持续通电！", self.pin)
            return False
