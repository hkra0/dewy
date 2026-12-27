import logging
import os
import secrets
import tempfile
import threading

from hardware.manager import HardwareManager
# 路径全部来自 core.paths（由 __file__ 推导），此处转出以保持 state.XXX 的既有用法
from core.paths import (
    DATA_DIR,
    DB_FILE,
    CONFIG_FILE,
    TOKEN_FILE,
    TMP_IMG_PATH,
    TMP_IMG_HQ_PATH,
    PHOTO_DIR,
    THUMB_DIR,
    EXPORT_CACHE_DIR,
    ensure_dirs,
)

logger = logging.getLogger(__name__)

camera_lock = threading.Lock()
# 急停接口与后台脉冲循环都可能驱动同一个水泵。持有此锁完成
# “复查安全状态 → 下发执行器命令”，保证急停落闸后不会有新脉冲越过去。
watering_lock = threading.RLock()
# 可重入：database.get_conn() 会持锁，嵌套调用 DAL 时不至于自锁
db_lock = threading.RLock()

ensure_dirs()


def _load_secret_token():
    """BFF(Worker) -> Pi 的共享密钥。切勿硬编码进代码库。

    优先级：环境变量 PI_SECRET_TOKEN > {DATA_DIR}/secret_token 文件。
    两者都没有时自动生成一个并落盘（权限 600），同时打印出来，
    需手动同步到 Worker：wrangler secret put PI_SECRET_TOKEN
    """
    env_token = os.environ.get("PI_SECRET_TOKEN")
    if env_token:
        return env_token.strip()

    if os.path.exists(TOKEN_FILE):
        try:
            with open(TOKEN_FILE, "r", encoding="utf-8") as f:
                token = f.read().strip()
            if token:
                return token
        except OSError as e:
            logger.error("读取密钥文件 %s 失败: %s，将重新生成临时密钥", TOKEN_FILE, e)

    token = secrets.token_urlsafe(32)
    try:
        token_dir = os.path.dirname(TOKEN_FILE) or DATA_DIR
        fd, tmp_path = tempfile.mkstemp(dir=token_dir, prefix=".secret_token-", suffix=".tmp")
        try:
            os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(token)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, TOKEN_FILE)
        except OSError:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
    except OSError as e:
        logger.error("无法持久化新密钥到 %s（仅本次运行有效）: %s", TOKEN_FILE, e)
    logger.warning(
        "未找到 PI_SECRET_TOKEN，已生成新密钥并写入 %s\n"
        "    %s\n"
        "    请同步到 Cloudflare Worker: wrangler secret put PI_SECRET_TOKEN",
        TOKEN_FILE, token,
    )
    return token


PI_SECRET_TOKEN = _load_secret_token()

# 初始化硬件抽象层
hardware_manager = HardwareManager(DATA_DIR)

global_mqtt_client = None
# 每个节点一盏灯，运行态按节点分开：{node_id: {"status", "manual_override",
# "manual_override_until", "ignore_feedback_until"}}。一律经
# core.logic.light.light_state(node_id) 取，它负责补齐初始值。
lights = {}
camera_in_progress = False
power_save_mode = False

mqtt_topic_to_node = {}
mqtt_config_topic_to_node = {}
for n_id, info in hardware_manager.mqtt_nodes.items():
    t = info.get("topic")
    if isinstance(t, str) and t.strip():
        mqtt_topic_to_node[t.strip()] = n_id
    ct = info.get("config_topic")
    if isinstance(ct, str) and ct.strip():
        mqtt_config_topic_to_node[f"{ct.strip()}/state"] = n_id

mqtt_latest_data = {n_id: {"data": {}, "updated": False} for n_id in hardware_manager.mqtt_nodes}
local_latest_data = {n_id: {} for n_id in hardware_manager.local_sensors}
# 记录每个本地节点最近一次成功读取的时间 (wall_ts, mono_ts)，用于检测本地传感器陈旧/离线
local_last_updated = {}
# 后台线程心跳（thread_name -> monotonic_ts），供健康接口观测线程是否存活
bg_heartbeats = {}
node_config_state = {}
