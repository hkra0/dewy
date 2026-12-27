# 日志必须在任何 core 模块导入前配置好，
# 否则 core.state / hardware.manager 的启动期日志会丢失（故意不放在 import 块顶部）。
from core.logging_setup import setup_logging

setup_logging()

import logging  # noqa: E402
import os  # noqa: E402
import signal  # noqa: E402
import sys  # noqa: E402
import threading  # noqa: E402

# paho-mqtt 在顶层做可选导入 `import dns.resolver`（仅 connect_srv() 使用）。
# 在 Debian 13 等系统 Python 环境中，dnspython 会因 DoH 级联拉入 httpx / anyio /
# rich / pygments 等 300+ 无关模块（白耗 ~15 MB RSS）。本项目直连 127.0.0.1:1883，
# 从不使用 DNS SRV；导入期临时屏蔽后立即还原 sys.modules，不影响任何后续驱动。
_blocked_dns = []
for _mod in ("dns", "dns.resolver"):
    if _mod not in sys.modules:
        sys.modules[_mod] = None
        _blocked_dns.append(_mod)
try:
    import paho.mqtt.client as mqtt  # noqa: E402
finally:
    for _mod in _blocked_dns:
        if sys.modules.get(_mod) is None:
            del sys.modules[_mod]

import core.state as state  # noqa: E402
import core.config as config  # noqa: E402
import core.database as db  # noqa: E402
from core.mqtt_handler import (  # noqa: E402
    on_mqtt_connect,
    on_mqtt_connect_fail,
    on_mqtt_disconnect,
    on_mqtt_message,
)
from core.logic import background_logger, light_scheduler, local_sensor_updater  # noqa: E402
from api.http_server import DewyHTTPServer  # noqa: E402
from api.routers import router  # noqa: E402

logger = logging.getLogger(__name__)

def _env_int(name, default, minimum=1, maximum=65535):
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw.strip())
        if not (minimum <= val <= maximum):
            raise ValueError(f"must be in [{minimum}, {maximum}]")
        return val
    except ValueError as e:
        logger.error("环境变量 %s=%r 非法 (%s)，退回默认 %d", name, raw, e, default)
        return default


HTTP_HOST = os.environ.get("DEWY_HTTP_HOST", "").strip() or "127.0.0.1"
HTTP_PORT = _env_int("DEWY_HTTP_PORT", 8000, 1, 65535)
HTTP_MAX_WORKERS = _env_int("DEWY_HTTP_MAX_WORKERS", 6, 1, 64)
MQTT_HOST = os.environ.get("DEWY_MQTT_HOST", "").strip() or "127.0.0.1"
MQTT_PORT = _env_int("DEWY_MQTT_PORT", 1883, 1, 65535)
MQTT_KEEPALIVE = 60
MQTT_RECONNECT_MIN_DELAY = 1
MQTT_RECONNECT_MAX_DELAY = 30


def start_mqtt_client(host=MQTT_HOST, port=MQTT_PORT, keepalive=MQTT_KEEPALIVE):
    """创建并启动带后台自动重连的 MQTT 客户端。

    使用 connect_async() + loop_start()，避免开机时 dewy 抢在 mosquitto
    就绪前启动因一次 Connection refused 而永久放弃连接；broker 后续重启时
    同样由 paho 后台线程按指数退避自动重连。
    """
    mqtt_client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    mqtt_client.on_connect = on_mqtt_connect
    mqtt_client.on_connect_fail = on_mqtt_connect_fail
    mqtt_client.on_disconnect = on_mqtt_disconnect
    mqtt_client.on_message = on_mqtt_message
    mqtt_client.reconnect_delay_set(
        min_delay=MQTT_RECONNECT_MIN_DELAY,
        max_delay=MQTT_RECONNECT_MAX_DELAY,
    )
    # 先写入全局引用再启动网络线程，避免本地连接极快完成时 on_mqtt_connect 读到 None
    state.global_mqtt_client = mqtt_client
    mqtt_client.connect_async(host, port, keepalive)
    mqtt_client.loop_start()
    return mqtt_client


def start_background_services():
    config.load_config()
    # API 开放前先完成幂等迁移；watering_safety 若只交给后台线程创建，
    # 启动瞬间打开设置页可能抢在它前面查询到“不存在的表”。
    db.init_db()
    threading.Thread(target=background_logger, daemon=True, name="bg-logger").start()
    threading.Thread(target=light_scheduler, daemon=True, name="light-sched").start()
    threading.Thread(target=local_sensor_updater, daemon=True, name="sensor-poll").start()

    try:
        start_mqtt_client()
    except Exception:
        # 兜底：本地传感器与浇水仍可用，不因 MQTT 初始化异常阻塞 HTTP 服务
        state.global_mqtt_client = None
        logger.exception("MQTT 启动异常")


def main():
    start_background_services()
    server = DewyHTTPServer((HTTP_HOST, HTTP_PORT), router, max_workers=HTTP_MAX_WORKERS)
    logger.info("🚀 dewy HTTP 服务已启动: http://%s:%d", HTTP_HOST, HTTP_PORT)

    def _handle_signal(signum, _frame):
        logger.info("收到退出信号 (%s)，正在关闭服务...", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _handle_signal)
        except (OSError, ValueError):
            pass

    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        client = state.global_mqtt_client
        if client is not None:
            try:
                client.disconnect()
            except Exception:
                pass
            try:
                client.loop_stop()
            except Exception:
                pass


if __name__ == "__main__":
    main()
