"""UPS 供电监测与省电模式切换。

判据：INA219 电流长期为负（放电）且无网络 → 进入省电模式。
恢复需连续 CONFIRM_THRESHOLD 次确认，避免电流抖动导致反复切换。

省电模式会 rfkill 掉 wifi/蓝牙，这台设备没有网口，一旦逻辑卡死就会永久失联。
因此 power_saver.sh 内置了看门狗：enable 时挂一个定时器，到点自动恢复网络。
本模块必须周期性调用 `pet` 续期才能长期停留在省电模式——**续期只发生在
"确认仍需省电"的分支里**，所以传感器读不到值、异常抛出、线程卡死等任何情况
都会导致无人续期，看门狗到点触发，网络自行恢复。
"""

import logging
import os
import subprocess
import sys
import time

import core.state as state
from core.logic.system import is_wifi_connected
from core.paths import POWER_SAVER_SCRIPT

logger = logging.getLogger(__name__)

DISCHARGE_CURRENT_MA = -300     # 低于此值视为放电
RECOVER_CURRENT_MA = -100       # 高于此值视为供电恢复
DISCHARGE_CONFIRM_SEC = 120     # 放电持续多久才进省电
CONFIRM_THRESHOLD = 3           # 退出省电所需的连续确认次数
WATCHDOG_PET_INTERVAL_SEC = 300 # 看门狗续期间隔，须显著小于脚本里的超时（默认 30 分钟）

UPS_NODE_ID = os.environ.get("DEWY_UPS_NODE_ID", "").strip() or "main"
UPS_FIELD = "current"           # 省电判据依赖的字段
LOCAL_STALE_SEC = 120.0         # 本地传感器超过该时长无任何有效读数视为陈旧/离线

# 采样分两档：省电判据只依赖电流，其余传感器不必跟着高频读。
# 归档是 10 分钟一轮、前端轮询 30 秒，温湿度按秒级读属于几百倍过采样——
# 白白占用 CPU 与 I2C 总线，且 SHT30 高频读取会自热、把温度读数抬高。
#
# 快档取 10 秒而不是更密：判据是"连续放电超过 DISCHARGE_CONFIRM_SEC(120) 秒"，
# 10 秒一次在这个窗口里已有 12 个样本，分辨率绰绰有余。而且下面的判定里
# **任何一个高于阈值的样本都会把计时器清零**，所以采样越快越难进省电模式——
# 放慢不会让进入判断变得草率，只会让它更稳，同时把 I2C 事务量降到 1/5
# （每天 43,200 次 → 8,640 次），这对一台正在省电的 Pi Zero 2 W 是实打实的。
# 退出路径不受影响：省电模式下本就是 POWER_SAVE_INTERVAL_SEC 一轮。
_FAST_INTERVAL_DEFAULT = 10.0
try:
    FAST_INTERVAL_SEC = float(os.environ.get("DEWY_UPS_SAMPLE_SEC", _FAST_INTERVAL_DEFAULT))
    if FAST_INTERVAL_SEC <= 0:
        raise ValueError("必须为正数")
except ValueError as e:
    logger.error("DEWY_UPS_SAMPLE_SEC=%r 非法（%s），退回默认 %.1f 秒",
                 os.environ.get("DEWY_UPS_SAMPLE_SEC"), e, _FAST_INTERVAL_DEFAULT)
    FAST_INTERVAL_SEC = _FAST_INTERVAL_DEFAULT

FULL_INTERVAL_SEC = 30.0
POWER_SAVE_INTERVAL_SEC = 60.0  # 省电模式下不再分档，整体降频


def _run_power_saver(action, timeout=30):
    """执行 power_saver.sh，返回是否成功。

    失败必须被看见：enable 在无法挂载看门狗时会主动拒绝并返回非零，
    此时绝不能把 power_save_mode 置为 True，否则状态与实际不符。
    """
    try:
        res = subprocess.run(
            [POWER_SAVER_SCRIPT, action],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.error("执行 %s %s 失败: %s", POWER_SAVER_SCRIPT, action, e)
        return False

    if res.returncode != 0:
        logger.error("%s %s 退出码 %d: %s", POWER_SAVER_SCRIPT, action,
                     res.returncode, res.stderr.decode(errors="replace").strip())
        return False
    return True


def _can_use_power_saver():
    """仅在 Linux 且省电脚本存在可执行时启用硬件省电切换。"""
    return (
        sys.platform.startswith("linux")
        and bool(POWER_SAVER_SCRIPT)
        and os.path.isfile(POWER_SAVER_SCRIPT)
        and os.access(POWER_SAVER_SCRIPT, os.X_OK)
    )


def _discover_ups_target():
    """查找挂载了 UPS 电流传感器的本地节点与传感器列表。

    优先尊重 DEWY_UPS_NODE_ID（默认 "main"），若该节点未提供 current 则自动
    在其它本地节点中查找——换节点名后省电监测依然自动生效。
    """
    hm = state.hardware_manager
    local_nodes = list(getattr(hm, "local_sensors", {}))
    ordered = [UPS_NODE_ID] + [n for n in local_nodes if n != UPS_NODE_ID]
    for node_id in ordered:
        if node_id not in getattr(hm, "local_sensors", {}):
            continue
        sensor_ids = hm.sensors_for_field(node_id, UPS_FIELD)
        if sensor_ids:
            return node_id, sensor_ids
    return UPS_NODE_ID, []


def mark_local_updated(node_id, now_wall=None, now_mono=None):
    """记录本地节点最近一次拿到有效读数的时间戳。"""
    wall = time.time() if now_wall is None else now_wall
    mono = time.monotonic() if now_mono is None else now_mono
    updated = getattr(state, "local_last_updated", None)
    if isinstance(updated, dict):
        updated[node_id] = (wall, mono)


def is_local_node_stale(node_id, now_mono=None, max_age_sec=None):
    """判断本地节点读数是否已过期（长期无任何有效传感器读数）。

    未记录过时间戳（兼容旧单测直接向 local_latest_data 塞数据）时返回 False。
    """
    updated = getattr(state, "local_last_updated", None)
    if not isinstance(updated, dict) or node_id not in updated:
        return False
    _, last_mono = updated[node_id]
    cur = time.monotonic() if now_mono is None else now_mono
    limit = max_age_sec
    if limit is None:
        limit = max(LOCAL_STALE_SEC, POWER_SAVE_INTERVAL_SEC * 3) if state.power_save_mode else LOCAL_STALE_SEC
    return (cur - last_mono) > limit


def _read_all_nodes():
    """全量读取所有本地节点，返回本轮拿到有效读数的节点集合。

    读到有效数据时刷新时间戳与聚合窗口；全失败则保留原值供界面展示，但不视作本轮新鲜样本。
    """
    refreshed = set()
    for node_id in state.hardware_manager.local_sensors:
        data = state.hardware_manager.read_local_node(node_id)
        if data:
            state.local_latest_data[node_id] = data
            mark_local_updated(node_id)
            refreshed.add(node_id)
            try:
                from core.logic.sensor_aggregator import aggregator
                aggregator.record_sample(node_id, data)
            except Exception:
                pass
    return refreshed


def _read_ups_only(ups_node_id, sensor_ids):
    """只读提供电流的那些传感器，结果合并进已有读数，返回本轮是否读到有效数据。

    合并前先摘掉这些传感器已知会提供的字段：这样读失败时对应字段消失，
    与全量读取的语义一致，界面上不会留下一个看着正常的过期电流值。
    """
    hm = state.hardware_manager
    data = hm.read_local_node(ups_node_id, sensor_ids=sensor_ids)

    entry = dict(state.local_latest_data.get(ups_node_id) or {})
    for field in hm.fields_of(ups_node_id, sensor_ids):
        entry.pop(field, None)
    entry.update(data)
    state.local_latest_data[ups_node_id] = entry
    if data:
        mark_local_updated(ups_node_id)
        try:
            from core.logic.sensor_aggregator import aggregator
            aggregator.record_sample(ups_node_id, data)
        except Exception:
            pass
        return True
    return False


def local_sensor_updater():
    ups_discharge_start_mono = None
    power_save_exit_count = 0
    last_pet_mono = 0.0
    last_full_mono = 0.0
    ups_node_id = UPS_NODE_ID
    ups_sensor_ids = None   # None 表示尚未探测；[] 表示没有电流传感器

    if _can_use_power_saver() and getattr(state.hardware_manager, "local_sensors", None):
        if _run_power_saver("disable"):
            logger.info("🔄 系统启动，初始化电源模式为正常")

    while True:
        try:
            now_mono = time.monotonic()
            heartbeats = getattr(state, "bg_heartbeats", None)
            if isinstance(heartbeats, dict):
                heartbeats["sensor-poll"] = now_mono

            # 省电模式下本就 60 秒一轮，没必要再分档；全部计时使用单调时钟抵御 NTP 跳变
            need_full = (ups_sensor_ids is None
                         or state.power_save_mode
                         or (now_mono - last_full_mono) >= FULL_INTERVAL_SEC)

            fresh_ups_read = False
            if need_full:
                refreshed = _read_all_nodes()
                last_full_mono = time.monotonic()
                # 每次全量读取后重新探测：坏掉又恢复的传感器能自动归队
                ups_node_id, ups_sensor_ids = _discover_ups_target()
                fresh_ups_read = ups_node_id in refreshed
            elif ups_sensor_ids:
                fresh_ups_read = _read_ups_only(ups_node_id, ups_sensor_ids)

            now_mono = time.monotonic()
            # 只有本轮真正读到新鲜样本才取 current：全量读取失败时会保留旧快照用于过期判定，
            # 绝不能拿过期放电读数给省电看门狗续期，否则 I2C 挂死会导致无网口树莓派永久失联。
            current = None
            if fresh_ups_read and ups_sensor_ids and ups_node_id in state.local_latest_data:
                current = state.local_latest_data[ups_node_id].get(UPS_FIELD)

            if current is not None:
                if current < DISCHARGE_CURRENT_MA:
                    if ups_discharge_start_mono is None:
                        ups_discharge_start_mono = now_mono
                else:
                    ups_discharge_start_mono = None
            else:
                ups_discharge_start_mono = None

            if not state.power_save_mode:
                if (current is not None
                        and ups_discharge_start_mono is not None
                        and (now_mono - ups_discharge_start_mono) > DISCHARGE_CONFIRM_SEC):
                    if not is_wifi_connected():
                        logger.warning("⚠️ UPS 长期放电 (电流: %smA) 且无网络，进入省电模式", current)
                        if _can_use_power_saver() and _run_power_saver("enable"):
                            state.power_save_mode = True
                            power_save_exit_count = 0
                            last_pet_mono = time.monotonic()
                        else:
                            # 脚本拒绝（多半是看门狗挂不上）——保持正常模式，
                            # 重置计时器以免每轮重试刷屏
                            logger.error("省电模式启用失败，维持正常模式运行")
                            ups_discharge_start_mono = None
            else:
                # 退出省电判定不依赖 current 非空：即使电流传感器故障且看门狗已拉起 Wi-Fi，
                # 也能凭网络恢复正常退出省电模式；但看门狗 pet 仍严格要求新鲜放电读数且无网。
                wifi_up = is_wifi_connected()
                if (current is not None and current > RECOVER_CURRENT_MA) or wifi_up:
                    power_save_exit_count += 1
                    if power_save_exit_count >= CONFIRM_THRESHOLD:
                        logger.info("🔌 电源或网络恢复 (电流: %s, WiFi: %s)，连续 %d 次确认，退出省电模式",
                                    f"{current}mA" if current is not None else "未知", wifi_up, CONFIRM_THRESHOLD)
                        if _run_power_saver("disable"):
                            state.power_save_mode = False
                            power_save_exit_count = 0
                            ups_discharge_start_mono = None
                        # disable 失败则保持 power_save_mode=True，下一轮继续重试；
                        # 即使一直失败，看门狗也会兜底恢复网络
                elif current is not None:
                    power_save_exit_count = 0
                    # 确认仍需停留在省电模式 —— 唯一给看门狗续期的地方
                    if (now_mono - last_pet_mono) >= WATCHDOG_PET_INTERVAL_SEC:
                        if _run_power_saver("pet"):
                            last_pet_mono = time.monotonic()
                else:
                    # 电流读不到且仍无网：绝不续期，让看门狗到点恢复网络
                    power_save_exit_count = 0
        except Exception:
            # I2C 偶发失败很常见；用 debug 避免刷屏，
            # 排查时设 DEWY_LOG_LEVEL=DEBUG 即可看到
            logger.debug("传感器轮询异常", exc_info=True)

        if state.power_save_mode:
            time.sleep(POWER_SAVE_INTERVAL_SEC)
        elif ups_sensor_ids:
            time.sleep(FAST_INTERVAL_SEC)
        else:
            # 没有电流传感器就没有省电判据，快循环纯属空转
            time.sleep(FULL_INTERVAL_SEC)
