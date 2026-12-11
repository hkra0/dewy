# 日志必须在任何 core 模块导入前配置好，
# 否则 core.state / hardware.manager 的启动期日志会丢失（故意不放在 import 块顶部）。
from core.logging_setup import setup_logging

setup_logging()

import logging  # noqa: E402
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
from core.mqtt_handler import on_mqtt_connect, on_mqtt_message  # noqa: E402
from core.logic import background_logger, light_scheduler, local_sensor_updater  # noqa: E402
from api.http_server import DewyHTTPServer  # noqa: E402
from api.routers import router  # noqa: E402

logger = logging.getLogger(__name__)

HTTP_HOST = "127.0.0.1"
HTTP_PORT = 8000
HTTP_MAX_WORKERS = 6
MQTT_HOST = "127.0.0.1"
MQTT_PORT = 1883
MQTT_KEEPALIVE = 60


def start_background_services():
    config.load_config()
    # API 开放前先完成幂等迁移；watering_safety 若只交给后台线程创建，
    # 启动瞬间打开设置页可能抢在它前面查询到“不存在的表”。
    db.init_db()
    threading.Thread(target=background_logger, daemon=True, name="bg-logger").start()
    threading.Thread(target=light_scheduler, daemon=True, name="light-sched").start()
    threading.Thread(target=local_sensor_updater, daemon=True, name="sensor-poll").start()

    try:
        mqtt_client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        mqtt_client.on_connect = on_mqtt_connect
        mqtt_client.on_message = on_mqtt_message
        mqtt_client.connect(MQTT_HOST, MQTT_PORT, MQTT_KEEPALIVE)
        mqtt_client.loop_start()
        state.global_mqtt_client = mqtt_client
    except OSError as e:
        # broker 未启动/端口不通：本地传感器与浇水仍可用，只是 MQTT 节点和灯控失效
        logger.error("MQTT 连接失败 (%s:%s): %s", MQTT_HOST, MQTT_PORT, e)
    except Exception:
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
                client.loop_stop()
                client.disconnect()
            except Exception:
                pass


if __name__ == "__main__":
    main()
