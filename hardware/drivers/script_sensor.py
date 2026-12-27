import json
import logging
import math
import os
import signal
import subprocess

from core.logfold import log_failure, log_recovery

logger = logging.getLogger(__name__)

_DEFAULT_MAX_BYTES = 65536


class Driver:
    """
    通用本地脚本传感器驱动
    Generic Local Script Sensor Driver

    允许你运行任意本地命令或脚本，只要该脚本的**标准输出 (stdout)** 是一段 JSON 即可。
    独立进程组执行并在超时后强杀整个进程组，防止孙进程占用管道拖死 sensor_lock。

    配置示例 (Config Example):
    [nodes.main.sensors.my_script]
    driver = "script_sensor"
    command = "python3 /path/to/your/custom_reader.py"
    """
    def __init__(self, **kwargs):
        self.command = kwargs.get("command")
        self.timeout = float(kwargs.get("timeout", 10))
        self.max_bytes = int(kwargs.get("max_bytes", _DEFAULT_MAX_BYTES))

        if not self.command:
            raise ValueError("Script sensor requires a 'command' in configuration.")

    def read(self):
        key = f"script_sensor:{self.command}"
        proc = None
        try:
            proc = subprocess.Popen(
                self.command,
                shell=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            stdout, stderr = proc.communicate(timeout=self.timeout)
            if proc.returncode != 0:
                err_txt = (stderr or b"").decode("utf-8", errors="replace").strip()
                log_failure(logger, key, "脚本传感器执行失败 (exit %s): %s", proc.returncode, err_txt, level=logging.ERROR)
                return {}
            if len(stdout) > self.max_bytes:
                log_failure(logger, key, "脚本传感器输出超过 %d 字节上限", self.max_bytes, level=logging.ERROR)
                return {}
            data = json.loads(stdout.decode("utf-8").strip())
            if not isinstance(data, dict):
                return {}
            out = {}
            for k, v in data.items():
                if not isinstance(k, str) or k in ("node_id", "timestamp", "is_anomaly"):
                    continue
                if isinstance(v, bool) or isinstance(v, str):
                    out[k] = v
                elif isinstance(v, (int, float)) and math.isfinite(v):
                    out[k] = v
            if out:
                log_recovery(logger, key, "脚本传感器读取已恢复 (%s)", self.command)
            return out
        except subprocess.TimeoutExpired:
            if proc is not None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
                try:
                    proc.communicate(timeout=2)
                except Exception:
                    pass
            log_failure(logger, key, "脚本传感器超时 (%.1fs): %s", self.timeout, self.command, level=logging.ERROR)
            return {}
        except Exception as e:
            log_failure(logger, key, "脚本传感器执行异常: %s", e, level=logging.ERROR)
            return {}
