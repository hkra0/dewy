"""补光灯定时控制。

每个节点至多一盏灯，配置在 `auto_light.<node_id>`，运行态在
`state.lights[node_id]`，两者都按节点各管各的——主节点的植物灯与 aqua 的
鱼缸灯时段不同、手动覆盖也互不影响。

两种模式：fixed（固定时刻）与日出日落（按经纬度实时推算，支持偏移量）。
手动切灯会置 manual_override，到下一个开/关边界自动失效。
"""

from contextlib import contextmanager
from functools import lru_cache
import json
import logging
import math
import threading
import time
from datetime import date, datetime, timedelta

import core.state as state
import core.config as config
from core.logfold import log_failure, log_recovery
from core.mqtt_handler import is_mqtt_connected

logger = logging.getLogger(__name__)

DEFAULT_ON_MINUTES = 7 * 60 + 30    # 推算失败时的兜底：07:30
DEFAULT_OFF_MINUTES = 21 * 60 + 30  # 兜底：21:30
LIGHT_ACK_TIMEOUT_SEC = 15          # 下发指令/查询后超过该秒数未收到回报，判为离线
LIGHT_LWT_LOG_DEBOUNCE_SEC = 15     # LWT 瞬时抖动日志防抖：持续离线满该秒数才记告警与恢复日志
LIGHT_COMMAND_SETTLE_SEC = 5        # 下发开关指令后忽略在途相反旧回报的宽限期（防心跳竞态误判）
LIGHT_RECONNECT_SETTLE_SEC = 3      # 离线恢复/重启后的短暂稳定窗口（防旧固件重连突发报文误判手动切灯）

# 拍照补光。灯总是拍完就主动关掉；两个 FAILSAFE 只是交给插座自己计时的兜底——
# 关灯指令丢包、或本进程中途退出时灯不会一直亮着。
# 闪拍：相机盯着画面，灯一亮就拍，正常只亮不到 1 秒（冷启动双流重测光最慢约 6–10 秒）。
FLASH_FAILSAFE_SEC = 15
# 普通拍法：必须盖住"等回报 + 相机超时(rpicam 默认 20 秒)"，且不超过插座固件的 30 秒上限。
FILL_LIGHT_FAILSAFE_SEC = 28
# 弱 WiFi 下插座的回报会晚几秒才到。关灯后仍要忽略这么久，否则迟到的那条"已亮"
# 会被当成用户开了灯。
FILL_LIGHT_ECHO_SEC = 10
FILL_LIGHT_ACK_TIMEOUT_SEC = 2.0    # 每次等"已亮"回报的时长，超时补发一次
FILL_LIGHT_ATTEMPTS = 2
FILL_LIGHT_SETTLE_SEC = 0.3         # 收到回报后留给灯具达到稳定亮度的时间
FILL_LIGHT_BLIND_WAIT_SEC = 1.0     # 从不回报状态的第三方继电器：只能固定等一会儿

# 离线自治每日拍照补光窗口：围绕 daily_photo.hour 整点前后留足余量，
# 前 4 分钟严格大于 3 分钟离线接管宽限（无论看门狗哪一秒重启都在整点前亮灯），
# 后 4 分钟覆盖实测 ~0.6 分钟/天的软时钟漂移、拍照与常规浇水延迟（共 8 分钟）。
OFFLINE_PHOTO_LEAD_MIN = 4
OFFLINE_PHOTO_TRAIL_MIN = 4

_light_lock = threading.RLock()
_lwt_log_lock = threading.Lock()
_reported_cond = threading.Condition()
_lwt_timers = {}
_lwt_gens = {}


def compute_next_boundary(now, on_minutes, off_minutes):
    """手动覆盖的失效时刻：下一个开灯或关灯边界。"""
    current_minutes = now.hour * 60 + now.minute
    boundaries = [on_minutes, off_minutes]

    next_boundary = None
    for b in sorted(boundaries):
        if b > current_minutes:
            next_boundary = b
            break

    if next_boundary is None:
        next_boundary = min(boundaries)
        target = now.replace(hour=next_boundary // 60, minute=next_boundary % 60, second=0, microsecond=0)
        target += timedelta(days=1)
    else:
        target = now.replace(hour=next_boundary // 60, minute=next_boundary % 60, second=0, microsecond=0)

    return target


_IP_LOC_FAIL_COOLDOWN_SEC = 3600.0
_ip_loc_next_retry_mono = 0.0


def fetch_ip_location():
    """按出口 IP 猜经纬度。失败返回 (None, None) 并进入 1 小时冷却，避免离线每分钟阻塞与刷屏。"""
    global _ip_loc_next_retry_mono
    now = time.monotonic()
    if now < _ip_loc_next_retry_mono:
        return None, None

    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen("http://ip-api.com/json", timeout=3) as req:
            data = json.loads(req.read())
        lat, lon = data.get("lat"), data.get("lon")
        if lat is not None and lon is not None:
            _ip_loc_next_retry_mono = 0.0
            log_recovery(logger, "light:ip_location", "✅ IP 定位已恢复")
            return lat, lon
        raise ValueError("ip-api response missing lat/lon")
    except (urllib.error.URLError, OSError, ValueError) as e:
        _ip_loc_next_retry_mono = now + _IP_LOC_FAIL_COOLDOWN_SEC
        log_failure(logger, "light:ip_location", "IP 定位失败，无法推算日出日落（1 小时后重试）: %s", e)
        return None, None


def light_config(node_id):
    """该节点的补光灯配置；节点没配灯时返回 None。"""
    cfg = config.global_config.get("auto_light", {}).get(node_id)
    return cfg if isinstance(cfg, dict) else None


def has_loaded_light(node_id):
    """该节点配置了补光灯且执行器已成功加载（未配置或驱动加载失败时返回 False）。"""
    cfg = light_config(node_id)
    if cfg is None:
        return False
    actuators = state.hardware_manager.actuators
    if isinstance(actuators, dict):
        return cfg.get("actuator_id", "light") in actuators.get(node_id, {})
    return True


def light_uses_mqtt(node_id):
    """该节点配置的灯是否通过 MQTT 继电器控制（纯本地 GPIO_Relay 返回 False）。"""
    cfg = light_config(node_id)
    if cfg is None:
        return True
    act_id = cfg.get("actuator_id", "light")
    actuator = state.hardware_manager.actuators.get(node_id, {}).get(act_id)
    if actuator is None:
        return True
    if isinstance(getattr(actuator, "topic", None), str):
        return True
    if callable(getattr(actuator, "trigger", None)) and not hasattr(actuator, "topic"):
        return False
    return True


def light_nodes():
    """配置了灯、且灯的执行器确实加载成功的节点。"""
    actuators = state.hardware_manager.actuators
    return [
        node_id for node_id, cfg in config.global_config.get("auto_light", {}).items()
        if isinstance(cfg, dict) and cfg.get("actuator_id", "light") in actuators.get(node_id, {})
    ]


def light_state(node_id):
    """该节点灯的运行态（可变 dict），第一次访问时补齐初始值。"""
    return state.lights.setdefault(node_id, {
        "status": "--",
        "manual_override": False,
        "manual_override_until": None,
        "ignore_feedback_until": 0,
        "_ignore_feedback_until_mono": 0,
        "last_feedback_at": None,
        "pending_since": None,
        "_pending_since_mono": None,
        "command_target": None,
        "command_sent_at": None,
        "_command_sent_mono": None,
        "reconnect_settle_until": 0,
        "_reconnect_settle_until_mono": 0,
        "_feedback_seq": 0,
        "lwt_online": None,
        "lwt_offline_since": None,
        "_lwt_offline_since_mono": None,
        "plug_meta": {},
    })


def _emit_debounced_lwt_offline(node_id, gen):
    should_log = False
    with _lwt_log_lock:
        if _lwt_gens.get(node_id) == gen:
            cur = _lwt_timers.get(node_id)
            if cur and cur[0] == gen:
                _lwt_timers.pop(node_id, None)
            ls = state.lights.get(node_id)
            if ls is not None and ls.get("lwt_online") is False:
                should_log = True
    if should_log:
        log_failure(logger, f"light:offline:{node_id}", "⚠️ 节点 %s 补光灯插座已离线 (LWT)", node_id)


def _schedule_lwt_offline_log(node_id, now_ts, mono=None):
    emit_now = False
    with _lwt_log_lock:
        ls = light_state(node_id)
        if ls.get("lwt_offline_since") is None:
            ls["lwt_offline_since"] = now_ts
            ls["_lwt_offline_since_mono"] = mono
        if node_id in _lwt_timers:
            return
        gen = _lwt_gens.get(node_id, 0) + 1
        _lwt_gens[node_id] = gen
        delay = LIGHT_LWT_LOG_DEBOUNCE_SEC
        if delay <= 0:
            emit_now = True
        else:
            timer = threading.Timer(delay, _emit_debounced_lwt_offline, args=(node_id, gen))
            timer.daemon = True
            _lwt_timers[node_id] = (gen, timer)
            timer.start()
    if emit_now:
        log_failure(logger, f"light:offline:{node_id}", "⚠️ 节点 %s 补光灯插座已离线 (LWT)", node_id)


def _cancel_lwt_offline_log(node_id):
    with _lwt_log_lock:
        _lwt_gens[node_id] = _lwt_gens.get(node_id, 0) + 1
        prev = _lwt_timers.pop(node_id, None)
        if prev is not None:
            prev[1].cancel()
        ls = state.lights.get(node_id)
        if ls is not None:
            ls["lwt_offline_since"] = None
            ls["_lwt_offline_since_mono"] = None


def cancel_lwt_log_timers():
    """取消所有待触发的 LWT 防抖定时器（供测试清理使用）。"""
    with _lwt_log_lock:
        for node_id in list(_lwt_timers.keys()):
            _lwt_gens[node_id] = _lwt_gens.get(node_id, 0) + 1
            _, timer = _lwt_timers.pop(node_id)
            timer.cancel()


def _should_log_schedule_offline(node_id, now_ts=None):
    """定时巡检发现离线时，与 LWT 日志防抖保持一致，避免 2-12s 瞬断撞上整分巡检误刷屏。"""
    ls = light_state(node_id)
    use_mono = now_ts is None
    ts = time.time() if use_mono else now_ts
    mono = time.monotonic() if use_mono else None
    if _is_pending_expired(ls, ts, use_mono, mono):
        return True
    if ls.get("lwt_online") is False:
        since_mono = ls.get("_lwt_offline_since_mono")
        if use_mono and since_mono is not None:
            return (mono - since_mono) >= LIGHT_LWT_LOG_DEBOUNCE_SEC
        since = ls.get("lwt_offline_since")
        return since is None or (ts - since) >= LIGHT_LWT_LOG_DEBOUNCE_SEC
    return False


def _note_reported(ls, status, ts, mono=None):
    """记下插座亲口报的开关态并唤醒等待者。

    与 ls["status"] 分开存：拍照补光期间后者不接受回报（那不是用户的意图），
    但补光恰恰要靠这份回报确认灯真的亮了。
    """
    with _reported_cond:
        ls["reported"] = status
        ls["reported_at"] = ts
        ls["_reported_mono"] = time.monotonic() if mono is None else mono
        _reported_cond.notify_all()


def mark_light_command_sent(node_id, now_ts=None):
    """记录一次已下发的灯控指令或状态查询，用于超时判离线。

    只在 pending_since 为空时落时间戳：后续重试探测不能把起点往后推，
    否则持续无响应的插座会被不断续期而永远不触发超时。
    """
    with _light_lock:
        ls = light_state(node_id)
        if ls.get("pending_since") is None:
            ls["pending_since"] = time.time() if now_ts is None else now_ts
            ls["_pending_since_mono"] = time.monotonic() if now_ts is None else None


def _apply_manual_override(node_id, desired, now=None, origin="手动切灯"):
    """将节点灯置为手动覆盖状态（持续到下一个开/关边界），需在 _light_lock 内调用。"""
    ls = light_state(node_id)
    cur = datetime.now() if now is None else now
    on_time, off_time = get_effective_light_times(node_id)
    ls["manual_override"] = True
    ls["manual_override_until"] = compute_next_boundary(cur, on_time, off_time)
    ls["status"] = desired
    ls["command_target"] = None
    ls["command_sent_at"] = None
    ls["_command_sent_mono"] = None
    logger.info("🔧 节点 %s %s: %s，覆盖至 %s",
                node_id, origin, desired, ls["manual_override_until"].strftime("%H:%M"))
    return cur


def set_manual_light(node_id, on, now=None):
    """网页端手动切灯：进入手动覆盖至下一边界，下发 retained 指令并同步日程。"""
    desired = "ON" if on else "OFF"
    cur = datetime.now() if now is None else now
    with _light_lock:
        ls = light_state(node_id)
        prev_status = ls.get("status")
        prev_override = ls.get("manual_override")
        prev_override_until = ls.get("manual_override_until")
        prev_target = ls.get("command_target")
        prev_sent_at = ls.get("command_sent_at")
        prev_sent_mono = ls.get("_command_sent_mono")
        _apply_manual_override(node_id, desired, now=cur, origin="手动切灯")
        if light_uses_mqtt(node_id) and ls.get("reported") != desired:
            ls["command_target"] = desired
            ls["command_sent_at"] = time.time()
            ls["_command_sent_mono"] = time.monotonic()
    success = set_light(node_id, on, retain=True)
    if success:
        publish_light_schedule(node_id, now=cur)
        return True
    with _light_lock:
        ls = light_state(node_id)
        ls["status"] = prev_status
        ls["manual_override"] = prev_override
        ls["manual_override_until"] = prev_override_until
        if ls.get("command_target") == desired:
            ls["command_target"] = prev_target
            ls["command_sent_at"] = prev_sent_at
            ls["_command_sent_mono"] = prev_sent_mono
    return False


def _handle_reported_state(
    node_id,
    status,
    ts,
    *,
    now=None,
    source=None,
    retained=False,
    was_offline=False,
    rebooted=False,
    is_pulse=False,
    is_autonomous=False,
    use_mono=False,
    mono=None,
):
    """根据插座上报的新状态同步 ls['status']，并在确认为物理按键操作时进入手动覆盖。"""
    sync_needed = False
    override_now = None
    cur_mono = (time.monotonic() if mono is None else mono) if use_mono else None
    with _light_lock:
        ls = light_state(node_id)
        _note_reported(ls, status, ts, mono=cur_mono)

        if use_mono and ls.get("_ignore_feedback_until_mono", 0) > 0:
            in_ignore_window = cur_mono <= ls["_ignore_feedback_until_mono"]
        else:
            in_ignore_window = ts <= ls.get("ignore_feedback_until", 0)

        # 1. 显式物理按键事件（自研固件 v1.0.7+ 非 retained 回报）：
        #    不受拍照补光余波窗口、初始未知状态、重连稳定窗口或未确认指令限制。
        if source == "button" and not retained:
            override_now = _apply_manual_override(node_id, status, now=now, origin="插座手动切灯")
            sync_needed = True
        elif in_ignore_window or is_pulse:
            # 拍照补光期间（含关灯后的回声窗口）不改写面向用户的状态，更不能误判为手动切灯
            return
        else:
            prev_status = ls["status"]
            cmd_target = ls.get("command_target")
            cmd_sent_at = ls.get("command_sent_at")
            cmd_sent_mono = ls.get("_command_sent_mono")

            if cmd_target is not None:
                if status == cmd_target:
                    ls["command_target"] = None
                    ls["command_sent_at"] = None
                    ls["_command_sent_mono"] = None
                    ls["status"] = status
                elif (
                    (use_mono and cmd_sent_mono is not None and (cur_mono - cmd_sent_mono) < LIGHT_COMMAND_SETTLE_SEC)
                    or (not (use_mono and cmd_sent_mono is not None)
                        and cmd_sent_at is not None and (ts - cmd_sent_at) < LIGHT_COMMAND_SETTLE_SEC)
                ):
                    # 指令刚发出、在途旧心跳或旧查询先到：保持预期状态，不误判为物理按键
                    return
                else:
                    # 超过宽限期仍回报旧状态（指令可能丢包）：非手动覆盖时还原为真实状态，
                    # 以便下一分钟定时调度自动补发；不进入手动覆盖。
                    if not ls["manual_override"]:
                        ls["command_target"] = None
                        ls["command_sent_at"] = None
                        ls["_command_sent_mono"] = None
                        ls["status"] = status
                    return
            else:
                if use_mono and ls.get("_reconnect_settle_until_mono", 0) > 0:
                    past_reconnect_settle = cur_mono > ls["_reconnect_settle_until_mono"]
                else:
                    past_reconnect_settle = ts > ls.get("reconnect_settle_until", 0)

                if (
                    source is None
                    and not retained
                    and not was_offline
                    and not rebooted
                    and not is_autonomous
                    and past_reconnect_settle
                    and not state.camera_in_progress
                    and prev_status in ("ON", "OFF")
                    and status != prev_status
                ):
                    # 兼容旧版自研固件（<=1.0.6）与第三方插座：在在线稳定状态下
                    # 插座主动翻转到与已知状态相反的值，视为物理按键手动开关。
                    override_now = _apply_manual_override(node_id, status, now=now, origin="插座手动切灯")
                    sync_needed = True
                else:
                    ls["status"] = status

    if sync_needed and is_mqtt_connected():
        # 同步更新 broker 上的 retained 指令与日程，防止插座弱网重连时被旧 retained 指令弹回
        set_light(node_id, status == "ON", retain=True, expect_ack=False)
        publish_light_schedule(node_id, now=override_now)


def _is_pending_expired(ls, ts, use_mono, mono):
    pending_since = ls.get("pending_since")
    if pending_since is None:
        return False
    pending_mono = ls.get("_pending_since_mono")
    if use_mono and pending_mono is not None:
        return (mono - pending_mono) >= LIGHT_ACK_TIMEOUT_SEC
    return (ts - pending_since) >= LIGHT_ACK_TIMEOUT_SEC


def record_light_feedback(node_id, status, now_ts=None, source=None, retained=False, now=None):
    """记录插座的真实状态回报，刷新在线时间并在非忽略窗口内更新开关态。"""
    # Broker 订阅时推送的 retained 报文属于历史快照（含停电前残留），
    # 不能作为当前在线证明或清除在途探测计时器。
    if retained:
        return
    use_mono = now_ts is None
    ts = time.time() if use_mono else now_ts
    mono = time.monotonic() if use_mono else None
    with _light_lock:
        ls = light_state(node_id)
        was_offline = (
            ls.get("lwt_online") is False
            or _is_pending_expired(ls, ts, use_mono, mono)
        )
        ls["last_feedback_at"] = ts
        ls["pending_since"] = None
        ls["_pending_since_mono"] = None
        ls["_feedback_seq"] = ls.get("_feedback_seq", 0) + 1
        if ls.get("lwt_online") is False:
            ls["lwt_online"] = True
        if was_offline:
            ls["reconnect_settle_until"] = max(
                ls.get("reconnect_settle_until", 0), ts + LIGHT_RECONNECT_SETTLE_SEC
            )
            if use_mono:
                ls["_reconnect_settle_until_mono"] = max(
                    ls.get("_reconnect_settle_until_mono", 0), mono + LIGHT_RECONNECT_SETTLE_SEC
                )
    _cancel_lwt_offline_log(node_id)
    log_recovery(logger, f"light:offline:{node_id}", "✅ 节点 %s 补光灯插座已恢复在线", node_id)
    if status:
        _handle_reported_state(
            node_id,
            status,
            ts,
            now=now,
            source=source,
            retained=retained,
            was_offline=was_offline,
            use_mono=use_mono,
            mono=mono,
        )
    # 插座重连上报 source="connect" 时立刻补推带最新 epoch 的日程，
    # 避免插座仅拿到 broker 上数分钟前的旧 retained schedule 导致校时滞后。
    if source == "connect" and is_mqtt_connected():
        publish_light_schedule(node_id, now=now)


def record_light_status(node_id, data, now_ts=None, retained=False, now=None):
    """处理自研插座发来的 <topic>/status（含 MQTT LWT 遗嘱与轻量遥测）。"""
    if not isinstance(data, dict):
        return
    use_mono = now_ts is None
    ts = time.time() if use_mono else now_ts
    mono = time.monotonic() if use_mono else None
    online = data.get("online")
    if online is False:
        with _light_lock:
            ls = light_state(node_id)
            ls["lwt_online"] = False
        _schedule_lwt_offline_log(node_id, ts, mono=mono)
        return
    if online is True:
        # MQTT 3.1.1 中 broker 仅在 SUBSCRIBE 时对历史保留消息置 retain=True；
        # 实时上报（即使发布时带 retain=True）转发给已订阅客户端时 retain=False。
        # broker 异常掉电重启后可能残留掉电前的 retained online=True，绝不能据此
        # 清除 on_mqtt_connect 发出的 q1 探测、刷新在线时间或误报“已恢复在线”。
        if retained:
            return
        with _light_lock:
            ls = light_state(node_id)
            was_offline = (
                ls.get("lwt_online") is False
                or _is_pending_expired(ls, ts, use_mono, mono)
            )
            prev_uptime = ls.get("plug_meta", {}).get("uptime_s")
            new_uptime = data.get("uptime_s")
            rebooted = (
                isinstance(prev_uptime, (int, float))
                and not isinstance(prev_uptime, bool)
                and isinstance(new_uptime, (int, float))
                and not isinstance(new_uptime, bool)
                and new_uptime < prev_uptime
            )
            ls["lwt_online"] = True
            ls["last_feedback_at"] = ts
            ls["pending_since"] = None
            ls["_pending_since_mono"] = None
            ls["_feedback_seq"] = ls.get("_feedback_seq", 0) + 1
            if was_offline or rebooted:
                ls["reconnect_settle_until"] = max(
                    ls.get("reconnect_settle_until", 0), ts + LIGHT_RECONNECT_SETTLE_SEC
                )
                if use_mono:
                    ls["_reconnect_settle_until_mono"] = max(
                        ls.get("_reconnect_settle_until_mono", 0), mono + LIGHT_RECONNECT_SETTLE_SEC
                    )
            meta = {}
            for k in ("rssi", "ip", "mode", "fw", "build", "time_valid", "schedule_valid", "uptime_s"):
                if k in data:
                    meta[k] = data[k]
            ls["plug_meta"] = meta
        _cancel_lwt_offline_log(node_id)
        log_recovery(logger, f"light:offline:{node_id}", "✅ 节点 %s 补光灯插座已恢复在线", node_id)
        st = data.get("state")
        if st in ("ON", "OFF"):
            _handle_reported_state(
                node_id,
                st,
                ts,
                now=now,
                source=None,
                retained=retained,
                was_offline=was_offline,
                rebooted=rebooted,
                is_pulse=bool(data.get("pulse")),
                is_autonomous=(data.get("mode") == "autonomous"),
                use_mono=use_mono,
                mono=mono,
            )


def light_health(node_id, now_ts=None):
    """返回该节点补光灯插座的在线健康状态。

    online 取值：
      - False: LWT 报告离线，或发出指令/查询超过 LIGHT_ACK_TIMEOUT_SEC 未收到回报
      - True:  已收到过回报，且当前无超时未响应的指令
      - None:  服务刚启动尚未完成首次探测
    """
    ls = light_state(node_id)
    use_mono = now_ts is None
    ts = time.time() if use_mono else now_ts
    mono = time.monotonic() if use_mono else None
    last_feedback_at = ls.get("last_feedback_at")
    if ls.get("lwt_online") is False:
        online = False
    elif _is_pending_expired(ls, ts, use_mono, mono):
        online = False
    elif last_feedback_at is not None:
        online = True
    else:
        online = None
    result = {
        "online": online,
        "last_feedback_at": last_feedback_at,
    }
    meta = ls.get("plug_meta")
    if meta:
        result["meta"] = dict(meta)
    return result


def offline_photo_light_window(node_id):
    """计算离线自治期间供每日拍照使用的补光窗口 (on_min, off_min)；不需要时返回 None。

    只给相机所在节点的补光灯下发（绝不给鱼缸等其它节点），且要求启用了每日照片
    与拍照补光、硬件配置声明了相机；即使该节点的日常定时补光被关闭（如落叶休眠），
    插座离线时也会在这个短窗口内亮灯，保证每日照片拍到明亮画面。
    """
    if node_id != capture_light_node():
        return None
    has_cam = getattr(state.hardware_manager, "has_any_camera", None)
    if callable(has_cam) and not has_cam():
        return None
    cam_cfg = config.global_config.get("camera")
    if isinstance(cam_cfg, dict) and not cam_cfg.get("fill_light", True):
        return None
    photo_cfg = config.global_config.get("daily_photo")
    if not isinstance(photo_cfg, dict) or not photo_cfg.get("enabled", True):
        return None
    hour = photo_cfg.get("hour")
    if isinstance(hour, bool) or not isinstance(hour, int) or not (0 <= hour <= 23):
        return None
    center = hour * 60
    return (center - OFFLINE_PHOTO_LEAD_MIN) % 1440, (center + OFFLINE_PHOTO_TRAIL_MIN) % 1440


def publish_light_schedule(node_id, now=None):
    """向自研插座下发当天生效的定时、校时与离线拍照补光窗口到 <topic>/schedule (retained)。

    旧版卖家固件不订阅子主题，发送对旧插座零副作用。
    """
    cfg = light_config(node_id)
    client = state.global_mqtt_client
    if cfg is None or not is_mqtt_connected(client):
        return False
    actuator = state.hardware_manager.actuators.get(node_id, {}).get(cfg.get("actuator_id", "light"))
    topic = getattr(actuator, "topic", None)
    if not topic:
        return False

    cur = datetime.now() if now is None else now
    on_min, off_min = get_effective_light_times(node_id)
    offset_td = cur.astimezone().utcoffset()
    tz_offset = int(offset_td.total_seconds()) if offset_td is not None else 0
    ls = light_state(node_id)
    manual_until = 0
    if ls.get("manual_override") and ls.get("manual_override_until") is not None:
        try:
            manual_until = int(ls["manual_override_until"].timestamp())
        except (OSError, OverflowError, ValueError):
            manual_until = 0

    photo_window = offline_photo_light_window(node_id)
    payload = {
        "v": 1,
        "enabled": bool(cfg.get("enabled", True)),
        "on_min": int(on_min),
        "off_min": int(off_min),
        "tz_offset": tz_offset,
        "epoch": int(time.time()),
        "manual_until": manual_until,
        "desired": ls.get("status", "OFF"),
        "photo_enabled": photo_window is not None,
        "photo_on_min": photo_window[0] if photo_window is not None else 0,
        "photo_off_min": photo_window[1] if photo_window is not None else 0,
    }
    try:
        info = client.publish(f"{topic}/schedule", json.dumps(payload, separators=(",", ":")), retain=True)
        rc = getattr(info, "rc", 0)
        if isinstance(rc, int) and rc != 0:
            return False
        return True
    except Exception:
        logger.warning("推送节点 %s 补光灯日程失败", node_id)
        return False


def query_light(node_id):
    """主动向插座发一次只读状态查询（不改变开关态），用于保活与离线恢复探测。"""
    cfg = light_config(node_id)
    if cfg is None or not is_mqtt_connected():
        return False
    actuator = state.hardware_manager.actuators.get(node_id, {}).get(cfg.get("actuator_id", "light"))
    if actuator is None or not hasattr(actuator, "query"):
        return False
    with _light_lock:
        prev_seq = light_state(node_id).get("_feedback_seq", 0)
    ok = bool(actuator.query(state.global_mqtt_client))
    if ok:
        with _light_lock:
            ls = light_state(node_id)
            if ls.get("_feedback_seq", 0) == prev_seq and ls.get("pending_since") is None:
                ls["pending_since"] = time.time()
                ls["_pending_since_mono"] = time.monotonic()
    return ok


def capture_light_node():
    """拍照补光该点哪个节点的灯：相机挂在哪个节点就点哪个节点的。

    灯与相机不在同一株植物上时点灯毫无意义，所以不能随便挑一盏。
    配置里没声明相机（默认 rpicam 回退）时，相机就是树莓派自己的，
    按 main 处理，与其它端点默认 main 的约定一致。
    """
    return state.hardware_manager.camera_node_id() or "main"


@lru_cache(maxsize=16)
def _compute_sun_times_minutes(target_date, lat_f, lng_f, utc_offset_hours):
    """NOAA 标准太阳算法，返回本地时间的 (日出分钟数, 日落分钟数)；极昼/极夜返回 None。"""
    y, m, day = target_date.year, target_date.month, target_date.day
    if m <= 2:
        y -= 1
        m += 12
    a = y // 100
    b = 2 - a + a // 4
    jd_utc0 = int(365.25 * (y + 4716)) + int(30.6001 * (m + 1)) + day + b - 1524.5
    jd_noon = jd_utc0 + (12.0 - utc_offset_hours) / 24.0
    t = (jd_noon - 2451545.0) / 36525.0

    geom_mean_long = (280.46646 + t * (36000.76983 + 0.0003032 * t)) % 360.0
    geom_mean_anom = 357.52911 + t * (35999.05029 - 0.0001537 * t)
    eccent = 0.016708634 - t * (0.000042037 + 0.0000001267 * t)

    anom_rad = math.radians(geom_mean_anom)
    sun_eq_ctr = (
        math.sin(anom_rad) * (1.914602 - t * (0.004817 + 0.000014 * t))
        + math.sin(2 * anom_rad) * (0.019993 - 0.000101 * t)
        + math.sin(3 * anom_rad) * 0.000289
    )
    sun_true_long = geom_mean_long + sun_eq_ctr
    omega = 125.04 - 1934.136 * t
    sun_app_long = sun_true_long - 0.00569 - 0.00478 * math.sin(math.radians(omega))

    mean_obliq = 23.0 + (26.0 + (21.448 - t * (46.815 + t * (0.00059 - t * 0.001813))) / 60.0) / 60.0
    obliq_corr = mean_obliq + 0.00256 * math.cos(math.radians(omega))

    decl_rad = math.asin(math.sin(math.radians(obliq_corr)) * math.sin(math.radians(sun_app_long)))

    var_y = math.tan(math.radians(obliq_corr / 2.0)) ** 2
    long_rad = math.radians(geom_mean_long)
    eq_of_time = 4.0 * math.degrees(
        var_y * math.sin(2 * long_rad)
        - 2 * eccent * math.sin(anom_rad)
        + 4 * eccent * var_y * math.sin(anom_rad) * math.cos(2 * long_rad)
        - 0.5 * var_y * var_y * math.sin(4 * long_rad)
        - 1.25 * eccent * eccent * math.sin(2 * anom_rad)
    )

    lat_rad = math.radians(lat_f)
    denom = math.cos(lat_rad) * math.cos(decl_rad)
    if denom == 0:
        return None
    cos_ha = (math.cos(math.radians(90.833)) - math.sin(lat_rad) * math.sin(decl_rad)) / denom
    if cos_ha > 1.0 or cos_ha < -1.0:
        return None
    ha_deg = math.degrees(math.acos(cos_ha))

    solar_noon_min = 720.0 - 4.0 * lng_f - eq_of_time + utc_offset_hours * 60.0
    sr_min = round(solar_noon_min - ha_deg * 4.0) % 1440
    ss_min = round(solar_noon_min + ha_deg * 4.0) % 1440
    return sr_min, ss_min


def get_effective_light_times(node_id="main"):
    """返回该节点当天生效的 (开灯分钟数, 关灯分钟数)。任何异常都退回默认时段。"""
    cfg = light_config(node_id)
    if cfg is None:
        return DEFAULT_ON_MINUTES, DEFAULT_OFF_MINUTES
    if cfg.get("mode", "fixed") == "fixed":
        try:
            on_h, on_m = map(int, cfg["on_time"].split(":"))
            off_h, off_m = map(int, cfg["off_time"].split(":"))
            if not (0 <= on_h <= 23 and 0 <= on_m <= 59 and 0 <= off_h <= 23 and 0 <= off_m <= 59):
                raise ValueError(f"时间越界 on={on_h}:{on_m} off={off_h}:{off_m}")
            return on_h * 60 + on_m, off_h * 60 + off_m
        except (KeyError, ValueError, AttributeError) as e:
            logger.error("固定时段配置非法 (on=%r off=%r)，退回默认 07:30-21:30: %s",
                         cfg.get("on_time"), cfg.get("off_time"), e)
            return DEFAULT_ON_MINUTES, DEFAULT_OFF_MINUTES
    else:
        lat, lng = cfg.get("lat"), cfg.get("lng")
        if lat in (None, "") or lng in (None, ""):
            lat, lng = fetch_ip_location()
            if lat not in (None, "") and lng not in (None, ""):
                cfg["lat"], cfg["lng"] = str(lat), str(lng)
                config.save_config(config.global_config)
            else:
                return DEFAULT_ON_MINUTES, DEFAULT_OFF_MINUTES
        try:
            lat_f, lng_f = float(lat), float(lng)
            offset_td = datetime.now().astimezone().utcoffset()
            utc_offset = offset_td.total_seconds() / 3600.0 if offset_td is not None else 0.0
            sun_times = _compute_sun_times_minutes(date.today(), lat_f, lng_f, utc_offset)
            if sun_times is None:
                # 极昼/极夜：该纬度当天没有日出或日落
                logger.info("当前纬度 %.2f 今日无日出/日落，使用默认时段", lat_f)
                return DEFAULT_ON_MINUTES, DEFAULT_OFF_MINUTES
            sr_min, ss_min = sun_times
            on_time = (sr_min + int(cfg.get("sun_on_offset", 0))) % 1440
            off_time = (ss_min + int(cfg.get("sun_off_offset", 0))) % 1440
            return on_time, off_time
        except (TypeError, ValueError, ZeroDivisionError) as e:
            logger.error("日出日落推算失败 (lat=%r lng=%r)，退回默认时段: %s", lat, lng, e)
            return DEFAULT_ON_MINUTES, DEFAULT_OFF_MINUTES


def set_light(node_id, on, retain=True, expect_ack=True):
    """开灯或关灯。具体下发什么指令由继电器驱动按配置决定。"""
    cfg = light_config(node_id)
    if cfg is None:
        return False
    uses_mqtt = light_uses_mqtt(node_id)
    desired = "ON" if on else "OFF"
    sent_at = time.time()
    sent_mono = time.monotonic()
    with _light_lock:
        ls = light_state(node_id)
        prev_seq = ls.get("_feedback_seq", 0)
        prev_target = ls.get("command_target")
        prev_sent_at = ls.get("command_sent_at")
        prev_sent_mono = ls.get("_command_sent_mono")
        if uses_mqtt and ls.get("reported") != desired:
            ls["command_target"] = desired
            ls["command_sent_at"] = sent_at
            ls["_command_sent_mono"] = sent_mono
    ok = state.hardware_manager.trigger_actuator(
        node_id, cfg.get("actuator_id", "light"),
        mqtt_client=state.global_mqtt_client, state=on, retain=retain
    )
    with _light_lock:
        ls = light_state(node_id)
        if ok:
            if not uses_mqtt:
                ls["last_feedback_at"] = sent_at
                ls["pending_since"] = None
                ls["_pending_since_mono"] = None
                ls["command_target"] = None
                ls["command_sent_at"] = None
                ls["_command_sent_mono"] = None
            elif expect_ack and ls.get("_feedback_seq", 0) == prev_seq:
                if ls.get("pending_since") is None:
                    ls["pending_since"] = sent_at
                    ls["_pending_since_mono"] = sent_mono
        elif ls.get("command_sent_at") == sent_at:
            ls["command_target"] = prev_target
            ls["command_sent_at"] = prev_sent_at
            ls["_command_sent_mono"] = prev_sent_mono
    return ok


class _FillLight:
    """拍照期间借用的补光灯。只负责开、关与等回报，何时开关由拍照流程决定。"""

    def __init__(self, node_id, actuator_id):
        self.node_id = node_id
        self._actuator_id = actuator_id
        self._state = light_state(node_id)
        self._sent_at = None
        self._sent_mono = None
        self._uses_mqtt = light_uses_mqtt(node_id)
        self.lit_confirmed = False

    @property
    def offline(self):
        """已知插座离线：指令仍可照发（万一刚恢复），但不值得等它亮。"""
        if not self._uses_mqtt:
            return False
        return light_health(self.node_id)["online"] is False

    def _trigger(self, **kwargs):
        try:
            return state.hardware_manager.trigger_actuator(
                self.node_id, self._actuator_id, mqtt_client=state.global_mqtt_client, **kwargs)
        except Exception as e:
            logger.warning("拍照补光指令下发失败: %s", e)
            return False

    def on(self, failsafe=FLASH_FAILSAFE_SEC):
        """点亮，最多亮 failsafe 秒（插座自己计时兜底）。可重复调用。"""
        now = time.time()
        mono = time.monotonic()
        # 灯拍完就灭，期间插座回报的 "ON" 不代表用户开了灯（同时记录 monotonic 防校时跳变）
        self._state["ignore_feedback_until"] = now + failsafe + FILL_LIGHT_ECHO_SEC
        self._state["_ignore_feedback_until_mono"] = mono + failsafe + FILL_LIGHT_ECHO_SEC
        # 本地非 MQTT 继电器用 state=True 常开并在 off() 中关闭，避免 duration 阻塞拍照线程
        trigger_kwargs = {"duration": failsafe} if self._uses_mqtt else {"state": True}
        if self._trigger(**trigger_kwargs):
            self._sent_at = self._sent_at or now
            self._sent_mono = self._sent_mono or mono
            if not self._uses_mqtt:
                self.lit_confirmed = True
            return True
        if self._sent_at is None:
            self._state["ignore_feedback_until"] = 0
            self._state["_ignore_feedback_until_mono"] = 0
        return False

    def off(self):
        """关掉。没开过、或已经关过时什么都不做。"""
        if self._sent_at is None:
            return
        self._sent_at = None
        self._sent_mono = None
        # 只在确知灯原本是关着的时候主动关。拍摄期间定时器把灯切成常亮（status
        # 变 ON）就留着；状态未知（"--"）时交给插座到时自行恢复原状（本地继电器直接关断）。
        should_turn_off = (self._state["status"] == "OFF") or (not self._uses_mqtt and self._state["status"] != "ON")
        if should_turn_off and self._trigger(state=False):
            self._state["ignore_feedback_until"] = time.time() + FILL_LIGHT_ECHO_SEC
            self._state["_ignore_feedback_until_mono"] = time.monotonic() + FILL_LIGHT_ECHO_SEC

    def on_and_wait(self):
        """点亮并等插座回报"已亮"，给不会自己看画面的相机用。"""
        self.lit_confirmed = False
        if not self.on(FILL_LIGHT_FAILSAFE_SEC):
            return
        if not self._uses_mqtt:
            self.lit_confirmed = True
            time.sleep(FILL_LIGHT_SETTLE_SEC)
            return
        sent_at, sent_mono, ls = self._sent_at, self._sent_mono, self._state
        if self.offline:
            return
        if ls.get("last_feedback_at") is None:
            time.sleep(FILL_LIGHT_BLIND_WAIT_SEC)
            self.lit_confirmed = True
            return

        def lit():
            if ls.get("reported") != "ON":
                return False
            rep_mono = ls.get("_reported_mono")
            if rep_mono is not None and sent_mono is not None:
                return rep_mono >= sent_mono
            return ls.get("reported_at", 0) >= sent_at

        for attempt in range(FILL_LIGHT_ATTEMPTS):
            if attempt:
                self.on(FILL_LIGHT_FAILSAFE_SEC)    # 弱 WiFi 下单次丢包很常见，重发是幂等的
            with _reported_cond:
                if _reported_cond.wait_for(lit, timeout=FILL_LIGHT_ACK_TIMEOUT_SEC):
                    time.sleep(FILL_LIGHT_SETTLE_SEC)
                    self.lit_confirmed = True
                    log_recovery(logger, f"light:fill:{self.node_id}",
                                 "✅ 节点 %s 拍照补光已恢复", self.node_id)
                    return
        log_failure(logger, f"light:fill:{self.node_id}",
                    "⚠️ 节点 %s 补光灯没有回报已点亮，照片可能偏暗", self.node_id)


def fill_light_ready():
    """判断当前是否具备补光拍摄条件（供每日照片补拍重试门控使用）。

    返回 True 表示：无需补光、灯已常亮、或补光灯当前在线且链路就绪。
    返回 False 表示：需要补光但 MQTT 断开或插座已知离线。
    """
    node_id = capture_light_node()
    enabled = config.global_config.get("camera", {}).get("fill_light", True)
    if not enabled or not has_loaded_light(node_id):
        return True
    if light_state(node_id)["status"] == "ON":
        return True
    if light_uses_mqtt(node_id):
        if not is_mqtt_connected():
            return False
        if light_health(node_id)["online"] is False:
            return False
    return True


@contextmanager
def fill_light_for_capture():
    """借用补光灯拍一张：给出 _FillLight，不需要或不能补光时给出 None；退出时确保关灯。

    只由 `camera.capture_photo()` 使用，且必须在持有 camera_lock 之后进入。
    不要退回"让灯亮 N 秒然后赶紧拍"的写法：灯亮多久与相机多久才曝光
    是两个互不知情的计时器，相机冷启动时必然是灯先灭。

    由 `camera.fill_light` 控制（默认开），因此是一个全局的拍照设置，
    不隶属于每日照片。关掉它的场景是灯离镜头太近导致过曝、或者灯与相机
    根本不在同一株植物上——那时宁可要一张偏暗的原色照片。

    任何失败都只是照片偏暗，不该让拍照本身失败。
    """
    node_id = capture_light_node()
    cfg = light_config(node_id)
    enabled = config.global_config.get("camera", {}).get("fill_light", True)
    if not enabled or not has_loaded_light(node_id) or light_state(node_id)["status"] == "ON":
        yield None
        return
    if light_uses_mqtt(node_id) and not is_mqtt_connected():
        yield None
        return
    lamp = _FillLight(node_id, cfg.get("actuator_id", "light"))
    try:
        yield lamp
    finally:
        lamp.off()


def apply_light_schedule(now, force_republish=True):
    """按当前时刻推进一次所有节点的灯控状态机。

    由 light_scheduler 每分钟调用：状态切换或手动覆盖到期时立刻下发，
    并按固定周期（force_republish=True，默认每 10 分钟）重发一次 MQTT 指令，
    确保继电器掉电重启后能自动恢复到正确状态。
    节点之间互相隔离：一盏灯的配置出错不该让另一盏停摆；本地 GPIO 灯不依赖 MQTT。
    """
    mqtt_up = is_mqtt_connected()
    for node_id in light_nodes():
        if light_uses_mqtt(node_id) and not mqtt_up:
            continue
        try:
            _apply_node_schedule(node_id, now, force_republish=force_republish)
        except Exception:
            logger.exception("节点 %s 的定时灯控失败", node_id)


def _apply_node_schedule(node_id, now, force_republish=True):
    if state.camera_in_progress and node_id == capture_light_node():
        # 正在曝光：此时重发"关"会把补光灭在快门中间（每日照片在整点拍，恰好撞上
        # 整十分的重发）。跳过这一轮即可，状态切换下一分钟会补上，重发本就幂等。
        return

    is_offline = light_health(node_id)["online"] is False
    if is_offline and _should_log_schedule_offline(node_id):
        log_failure(logger, f"light:offline:{node_id}", "⚠️ 节点 %s 补光灯插座无响应（可能已离线）", node_id)

    if not light_config(node_id).get("enabled", True):
        # 定时关闭时仍按保活周期或离线重试探测在线状态，并同步禁用态给自研插座
        if force_republish:
            publish_light_schedule(node_id, now=now)
        if force_republish or is_offline:
            query_light(node_id)
        return

    on_time, off_time = get_effective_light_times(node_id)
    time_val = now.hour * 60 + now.minute
    if on_time < off_time:
        is_light_time = on_time <= time_val < off_time
    else:
        # 跨午夜时段
        is_light_time = time_val >= on_time or time_val < off_time

    ls = light_state(node_id)
    sent = False
    expired_desired = None
    republish_override_on = None
    with _light_lock:
        if ls["manual_override"]:
            if ls["manual_override_until"] and now >= ls["manual_override_until"]:
                # 覆盖到期，交还给定时控制
                ls["manual_override"] = False
                ls["manual_override_until"] = None
                expired_desired = "ON" if is_light_time else "OFF"
                ls["status"] = expired_desired
                if ls.get("reported") != expired_desired:
                    ls["command_target"] = expired_desired
                    ls["command_sent_at"] = time.time()
                    ls["_command_sent_mono"] = time.monotonic()
            elif force_republish:
                republish_override_on = ls["status"] == "ON"

    if expired_desired is not None:
        logger.info("🔄 节点 %s 手动覆盖已到期，恢复定时控制", node_id)
        set_light(node_id, expired_desired == "ON")
        sent = True
    elif republish_override_on is not None:
        # 覆盖期内：周期性重发以维持用户选定的状态
        set_light(node_id, republish_override_on)
        sent = True

    sched_desired = None
    sched_changed = False
    should_send_sched = False
    with _light_lock:
        if not ls["manual_override"]:
            desired = "ON" if is_light_time else "OFF"
            changed = ls["status"] != desired
            if changed:
                ls["status"] = desired
                if ls.get("reported") != desired:
                    ls["command_target"] = desired
                    ls["command_sent_at"] = time.time()
                    ls["_command_sent_mono"] = time.monotonic()
            if changed or force_republish:
                sched_desired = desired
                sched_changed = changed
                should_send_sched = True

    if should_send_sched:
        if sched_changed:
            logger.info("💡 节点 %s 定时灯控: %s", node_id, sched_desired)
        set_light(node_id, sched_desired == "ON")
        sent = True

    if sent:
        publish_light_schedule(node_id, now=now)

    # 离线状态每分钟补发一次只读查询，避免偶发单次丢包误报一整轮 10 分钟，
    # 也能在用户拔插恢复后 1 分钟内消除离线提示。
    if is_offline and not sent:
        query_light(node_id)
