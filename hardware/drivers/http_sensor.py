import json
import logging
import math
import urllib.request

try:
    import requests
except ImportError:  # 未安装 requests 时自动使用标准库 urllib.request，零额外依赖
    requests = None

from core.logfold import log_failure, log_recovery

logger = logging.getLogger(__name__)

_DEFAULT_MAX_BYTES = 65536


def _sanitize_readings(data):
    if not isinstance(data, dict):
        return {}
    out = {}
    for k, v in data.items():
        if not isinstance(k, str) or k in ("node_id", "timestamp", "is_anomaly"):
            continue
        if isinstance(v, bool):
            out[k] = v
        elif isinstance(v, (int, float)):
            if math.isfinite(v):
                out[k] = v
        elif isinstance(v, str):
            out[k] = v
    return out


class Driver:
    """
    通用 HTTP 传感器驱动
    Generic HTTP Sensor Driver

    允许你从任何返回 JSON 的局域网或公网 URL 获取数据。
    优先使用 requests.Session（如已安装），否则自动回退到 Python 标准库 urllib.request。

    配置示例 (Config Example):
    [nodes.main.sensors.my_http_sensor]
    driver = "http_sensor"
    url = "http://192.168.1.100/data"
    timeout = 3
    """
    def __init__(self, **kwargs):
        self.url = kwargs.get("url")
        self.timeout = float(kwargs.get("timeout", 5))
        self.max_bytes = int(kwargs.get("max_bytes", _DEFAULT_MAX_BYTES))

        if not self.url:
            raise ValueError("HTTP sensor requires a 'url' in configuration.")
        self._session = requests.Session() if requests is not None else None

    def read(self):
        key = f"http_sensor:{self.url}"
        try:
            if self._session is not None:
                with self._session.get(self.url, timeout=self.timeout, stream=True) as response:
                    response.raise_for_status()
                    chunks = []
                    total = 0
                    for chunk in response.iter_content(chunk_size=8192):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > self.max_bytes:
                            raise ValueError(f"Response exceeds {self.max_bytes} bytes")
                        chunks.append(chunk)
                    raw = b"".join(chunks)
            else:
                with urllib.request.urlopen(self.url, timeout=self.timeout) as response:
                    raw = response.read(self.max_bytes + 1)
                    if len(raw) > self.max_bytes:
                        raise ValueError(f"Response exceeds {self.max_bytes} bytes")

            data = json.loads(raw.decode("utf-8"))
            cleaned = _sanitize_readings(data)
            if cleaned:
                log_recovery(logger, key, "HTTP 传感器读取已恢复 (%s)", self.url)
            return cleaned
        except Exception as e:
            log_failure(logger, key, "HTTP 传感器读取失败 (%s): %s", self.url, e, level=logging.ERROR)
            return {}
