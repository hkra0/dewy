"""Authenticated MQTT maintenance, GPIO diagnostics and stop-and-wait OTA for light plugs.

Mirrors core/logic/maintenance.py: Pi -> MQTT -> ESP8266 plug with bidirectional
HMAC-SHA256 signatures and per-plug maintenance_key stored privately in
hardware_config.toml under [nodes.<node_id>.actuators.<actuator_id>].
"""

import base64
from collections import deque
import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time

import core.state as state
from core.memory import trim_memory
from core.logic.light import light_config, publish_light_schedule

logger = logging.getLogger(__name__)

MAX_FIRMWARE = 1024 * 1024  # ESP8266 4m1m layout single OTA slot ceiling
_SCAN_CHUNK_SIZE = 65536
_SCAN_OVERLAP = 128
CHUNK_SIZE = 768
WEAK_SIGNAL_CHUNK_SIZE = 240  # 240B 原文 → 320B base64 → 总包 ~510B < 536B (ESP8266 单 TCP MSS)
WEAK_RSSI_THRESHOLD = -72
BOOT_CONFIRM_TIMEOUT = 60
ACTIVE_STATUSES = ("sending", "rebooting")
SAFE_PINS = (0, 2, 4, 5, 12, 13, 14, 15, 16)
ALLOWED_ACTIONS = ("ping", "gpio_read", "gpio_pulse", "set_pins", "reboot", "sync_schedule")

_condition = threading.Condition(threading.RLock())
_nodes = {}
_jobs = {}


def _plug_config(node_id):
    cfg = light_config(node_id)
    if cfg is None:
        return None
    act_id = cfg.get("actuator_id", "light")
    hm = state.hardware_manager
    actuator = hm.actuators.get(node_id, {}).get(act_id)
    topic = getattr(actuator, "topic", None)
    raw_node = hm.nodes.get(node_id, {}) if isinstance(getattr(hm, "nodes", None), dict) else {}
    raw_act = raw_node.get("actuators", {}).get(act_id, {}) if isinstance(raw_node, dict) else {}
    key = raw_act.get("maintenance_key", "") if isinstance(raw_act, dict) else ""
    if not topic:
        return None
    return {"topic": topic, "maintenance_key": key, "actuator_id": act_id}


def has_plug_maintenance(node_id):
    info = _plug_config(node_id)
    return bool(info and isinstance(info["maintenance_key"], str) and len(info["maintenance_key"]) >= 32)


def _require_info(node_id):
    info = _plug_config(node_id)
    if not info:
        raise ValueError("Node has no MQTT light plug")
    key = info["maintenance_key"]
    if not isinstance(key, str) or len(key) < 32 or not key.isascii():
        raise ValueError("Configure a per-plug maintenance_key of at least 32 ASCII characters first")
    return info


def topics():
    result = {}
    hm = state.hardware_manager
    for node_id in list(getattr(hm, "actuators", {})):
        info = _plug_config(node_id)
        if info and isinstance(info["maintenance_key"], str) and len(info["maintenance_key"]) >= 32:
            result[f"{info['topic']}/plug/state"] = node_id
    return result


def receive(topic, envelope):
    node_id = topics().get(topic)
    if node_id is None:
        return False
    body, mac = envelope.get("body"), envelope.get("mac")
    if not isinstance(body, str) or len(body) > 4096 or not isinstance(mac, str):
        return True
    info = _require_info(node_id)
    expected = hmac.new(info["maintenance_key"].encode(), body.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, mac):
        return True
    report = json.loads(body)
    if not isinstance(report, dict) or not isinstance(report.get("boot"), str):
        return True
    with _condition:
        entry = _nodes.setdefault(node_id, {"logs": deque(maxlen=300), "seq": 0})
        prev = entry.get("report", {})
        # 同一次启动周期内的精简心跳 / OTA ACK 只带增量字段，保留完整快照（固件版本、引脚、日程、GPIO 等）；
        # 纯日志/心跳包不含 ack/session/error，不得抹掉刚刚到达的命令/OTA 应答，防止紧随其后的 log 包擦除 ACK。
        if prev.get("boot") == report.get("boot"):
            has_cmd_reply = any(k in report for k in ("ack", "session", "error"))
            transient = ("ack", "session", "offset", "error", "log") if has_cmd_reply else ("log",)
            merged = {k: v for k, v in prev.items() if k not in transient}
            merged.update(report)
        else:
            merged = report
            entry.pop("end_acked_session", None)
        entry["report"] = merged
        entry["seen"] = time.monotonic()
        job = _jobs.get(node_id)
        if (job and job.get("status") == "rebooting"
                and report.get("session") == job["id"]
                and report.get("ack") == "end"
                and report.get("offset") == job["size"]):
            entry["end_acked_session"] = job["id"]
        if isinstance(report.get("log"), str):
            entry["seq"] += 1
            entry["logs"].append({
                "seq": entry["seq"],
                "time": time.time(),
                "boot": report["boot"],
                "text": report["log"][:512],
            })
        _condition.notify_all()
    return True


def status(node_id, after=0):
    _require_info(node_id)
    with _condition:
        entry = _nodes.get(node_id, {})
        report = entry.get("report", {})
        fields = (
            "boot", "board", "build", "fw", "target", "free_heap", "ota_max",
            "uptime", "rssi", "ip", "state", "mode", "time_valid", "epoch",
            "reset_reason", "watchdog_reboots", "crash_streak", "dropped_logs",
            "ota_protocol", "schedule", "pins", "gpio",
        )
        return {
            "online": time.monotonic() - entry.get("seen", float("-inf")) < 30,
            "safe_pins": list(SAFE_PINS),
            "device": {k: report[k] for k in fields if k in report},
            "job": dict(_jobs[node_id]) if node_id in _jobs else None,
            "cursor": entry.get("seq", 0),
            "logs": [dict(line) for line in entry.get("logs", ()) if line["seq"] > after],
        }


def _send(node_id, command):
    info = _require_info(node_id)
    body = json.dumps(command, separators=(",", ":"), ensure_ascii=True)
    mac = hmac.new(info["maintenance_key"].encode(), body.encode(), hashlib.sha256).hexdigest()
    client = state.global_mqtt_client
    if client is None or not client.is_connected():
        raise RuntimeError("MQTT broker disconnected")
    # 应用层已有停等 ACK 与重试；使用 qos=0 避免 ESP8266 PubSubClient
    # 在处理 QoS 1 PUBACK 时因共享收发缓冲触发 malformed packet 断连。
    result = client.publish(
        f"{info['topic']}/plug/set",
        json.dumps({"body": body, "mac": mac}),
        qos=0,
        retain=False,
    )
    if result.rc != 0:
        raise RuntimeError("MQTT publish failed")


def _exchange(node_id, command, expected_offset=None, retries=4, timeout_sec=5.0):
    for _ in range(retries):
        _send(node_id, command)
        deadline = time.monotonic() + timeout_sec
        with _condition:
            while time.monotonic() < deadline:
                entry = _nodes.get(node_id, {})
                report = entry.get("report", {})
                if command.get("boot") and report.get("boot") != command["boot"]:
                    raise RuntimeError("Plug rebooted during command")
                if report.get("session") == command["session"]:
                    if report.get("error"):
                        raise RuntimeError(report["error"])
                    if report.get("ack") == command["op"]:
                        if expected_offset is None or report.get("offset") == expected_offset:
                            return report
                _condition.wait(max(0.0, deadline - time.monotonic()))
    raise RuntimeError("Plug acknowledgement timed out")


def send_action(node_id, op, params=None):
    if op not in ALLOWED_ACTIONS:
        raise ValueError(f"Unsupported plug action: {op}")
    _require_info(node_id)

    if op == "sync_schedule":
        if not publish_light_schedule(node_id):
            raise RuntimeError("Failed to publish schedule (MQTT disconnected?)")
        return status(node_id)

    with _condition:
        current = status(node_id)
        if not current["online"]:
            raise RuntimeError("Plug offline or dewy plug firmware not installed")
        if current["job"] and current["job"]["status"] in ACTIVE_STATUSES:
            raise RuntimeError("Firmware update is currently running for this plug")
        boot = current["device"]["boot"]

    session = secrets.token_hex(8)
    cmd = {"op": op, "boot": boot, "session": session}
    params = params or {}

    if op == "gpio_pulse":
        pin = int(params.get("pin", -1))
        if pin not in SAFE_PINS:
            raise ValueError(f"Unsafe GPIO pin: {pin}")
        ms = max(200, min(10000, int(params.get("ms", 2000))))
        cmd.update(pin=pin, high=bool(params.get("high", True)), ms=ms)
    elif op == "set_pins":
        for key in ("relay_pin", "blue_led_pin", "red_led_pin", "button_pin"):
            if key in params:
                pin = int(params[key])
                if pin != -1 and pin not in SAFE_PINS:
                    raise ValueError(f"Unsafe GPIO pin for {key}: {pin}")
                cmd[key] = pin
        for key in ("relay_active_low", "blue_led_active_low", "red_led_active_low", "button_active_low"):
            if key in params:
                cmd[key] = bool(params[key])

    _exchange(node_id, cmd, expected_offset=None, retries=2, timeout_sec=4.0)
    return status(node_id)


def _is_file_like(obj):
    return hasattr(obj, "read") and hasattr(obj, "seek")


def _inspect_image(image, node_id, board):
    """校验插座固件镜像并单遍流式计算 (size, build, sha256_hex, md5_hex)。"""
    marker = f"DEWY_PLUG_TARGET:{node_id}:{board}".encode() + b"\x00"
    proto = b"DEWY_PLUG_OTA:1\x00"
    build_re = re.compile(rb"DEWY_PLUG_BUILD:([0-9a-f]{32})\x00")

    if not _is_file_like(image):
        size = len(image)
        if not 256 <= size <= MAX_FIRMWARE or image[0] != 0xE9:
            raise ValueError("Select an ESP8266 application firmware.bin (256 bytes–1 MiB)")
        if marker not in image:
            raise ValueError("Firmware target does not match this node/board; rebuild with DEWY_NODE")
        if proto not in image:
            raise ValueError("Firmware lacks DEWY_PLUG_OTA:1 protocol marker")
        builds = build_re.findall(image)
        if len(set(builds)) != 1:
            raise ValueError("Missing or ambiguous firmware build identity")
        return size, builds[0].decode(), hashlib.sha256(image).hexdigest(), hashlib.md5(image).hexdigest()

    image.seek(0, 2)
    size = image.tell()
    image.seek(0)
    first = image.read(1)
    if not 256 <= size <= MAX_FIRMWARE or not first or first[0] != 0xE9:
        raise ValueError("Select an ESP8266 application firmware.bin (256 bytes–1 MiB)")

    image.seek(0)
    sha256_h = hashlib.sha256()
    md5_h = hashlib.md5()
    has_marker = False
    has_proto = False
    builds = set()
    tail = b""
    while True:
        chunk = image.read(_SCAN_CHUNK_SIZE)
        if not chunk:
            break
        sha256_h.update(chunk)
        md5_h.update(chunk)
        window = tail + chunk
        if not has_marker and marker in window:
            has_marker = True
        if not has_proto and proto in window:
            has_proto = True
        for b in build_re.findall(window):
            builds.add(b)
        tail = window[-_SCAN_OVERLAP:]
    image.seek(0)

    if not has_marker:
        raise ValueError("Firmware target does not match this node/board; rebuild with DEWY_NODE")
    if not has_proto:
        raise ValueError("Firmware lacks DEWY_PLUG_OTA:1 protocol marker")
    if len(builds) != 1:
        raise ValueError("Missing or ambiguous firmware build identity")
    return size, next(iter(builds)).decode(), sha256_h.hexdigest(), md5_h.hexdigest()


def validate_image(image, node_id, board):
    _, build, _, _ = _inspect_image(image, node_id, board)
    return build


def start_update(node_id, image):
    _require_info(node_id)
    with _condition:
        current = status(node_id)
        if not current["online"]:
            raise RuntimeError("Plug offline or dewy plug firmware not installed")
        device = current["device"]
        if device.get("ota_protocol") != "DEWY_PLUG_OTA:1":
            raise ValueError("Plug is not running DEWY_PLUG_OTA:1 firmware")
        size, build, sha256_hex, md5_hex = _inspect_image(image, node_id, device.get("board", "esp12e"))
        if size > device.get("ota_max", 0):
            raise ValueError("Firmware exceeds the plug's available OTA flash space")
        if current["job"] and current["job"]["status"] in ACTIVE_STATUSES:
            raise RuntimeError("An update is already running for this plug")
        session = secrets.token_hex(16)
        job = {
            "id": session,
            "status": "sending",
            "sent": 0,
            "size": size,
            "sha256": sha256_hex,
            "build": build,
            "error": None,
            "boot": device["boot"],
            "started_at": time.time(),
        }
        _jobs[node_id] = job
        source = image if (_is_file_like(image) or isinstance(image, bytes)) else bytes(image)
        threading.Thread(
            target=_transfer,
            args=(node_id, source, dict(device), job, size, md5_hex),
            daemon=True,
            name=f"plug-ota-{node_id}",
        ).start()
        return dict(job)


def _iter_chunks(image, chunk_size):
    if _is_file_like(image):
        image.seek(0)
        offset = 0
        while True:
            chunk = image.read(chunk_size)
            if not chunk:
                break
            yield offset, chunk
            offset += len(chunk)
    else:
        for offset in range(0, len(image), chunk_size):
            yield offset, image[offset:offset + chunk_size]


def _transfer(node_id, image, device, job, size=None, md5_hex=None):
    common = {"boot": device["boot"], "session": job["id"]}
    is_file = _is_file_like(image)
    rssi = device.get("rssi")
    weak_link = isinstance(rssi, (int, float)) and rssi < 0 and rssi <= WEAK_RSSI_THRESHOLD
    chunk_size = WEAK_SIGNAL_CHUNK_SIZE if weak_link else CHUNK_SIZE
    begin_retries, begin_timeout = (12, 2.5) if weak_link else (6, 3.0)
    chunk_retries, chunk_timeout = (14, 2.0) if weak_link else (6, 3.0)
    try:
        if size is None:
            if is_file:
                image.seek(0, 2)
                size = image.tell()
                image.seek(0)
            else:
                size = len(image)
        if md5_hex is None:
            if is_file:
                h = hashlib.md5()
                image.seek(0)
                while True:
                    b = image.read(_SCAN_CHUNK_SIZE)
                    if not b:
                        break
                    h.update(b)
                md5_hex = h.hexdigest()
                image.seek(0)
            else:
                md5_hex = hashlib.md5(image).hexdigest()

        _exchange(node_id, {
            **common,
            "op": "begin",
            "size": size,
            "target": node_id,
            "board": device["board"],
            "md5": md5_hex,
            "sha256": job["sha256"],
        }, expected_offset=0, retries=begin_retries, timeout_sec=begin_timeout)
        for offset, chunk in _iter_chunks(image, chunk_size):
            _exchange(node_id, {
                **common,
                "op": "chunk",
                "offset": offset,
                "data": base64.b64encode(chunk).decode(),
            }, expected_offset=offset + len(chunk), retries=chunk_retries, timeout_sec=chunk_timeout)
            with _condition:
                job["sent"] = offset + len(chunk)

        if is_file:
            image.close()
            is_file = False
        image = None

        with _condition:
            job["status"] = "rebooting"
        # end 指令会触发插座刷写完 350ms 后重启；弱 Wi-Fi 下 QoS-0 end ACK 容易丢包，
        # 因此允许直接靠新 boot + 目标 build 确认成功，而不是把重启误判为失败。
        end_cmd = {**common, "op": "end", "build": job["build"]}
        end_acked = False
        last_end_sent = float("-inf")
        try:
            _send(node_id, end_cmd)
            last_end_sent = time.monotonic()
        except RuntimeError as exc:
            logger.warning("插座 OTA end 首次发送失败（节点 %s，将在验证期内重试）: %s", node_id, exc)

        confirm_timeout = 120 if weak_link else BOOT_CONFIRM_TIMEOUT
        deadline = time.monotonic() + confirm_timeout
        while time.monotonic() < deadline:
            resend_end = False
            with _condition:
                entry = _nodes.get(node_id, {})
                report = entry.get("report", {})
                if report.get("boot") != device["boot"] and report.get("build") == job["build"]:
                    job.update(status="succeeded", error=None, finished_at=time.time())
                    return
                if entry.get("end_acked_session") == job["id"] or (
                    report.get("session") == job["id"]
                    and report.get("ack") == "end"
                    and report.get("offset") == size
                ):
                    end_acked = True
                elif (report.get("boot") == device["boot"]
                      and report.get("session") == job["id"]
                      and report.get("error")
                      and not (end_acked and report.get("error") == "no_active_session")):
                    raise RuntimeError(report["error"])
                _condition.wait(2.0)
                entry = _nodes.get(node_id, {})
                report = entry.get("report", {})
                if report.get("boot") != device["boot"] and report.get("build") == job["build"]:
                    job.update(status="succeeded", error=None, finished_at=time.time())
                    return
                if entry.get("end_acked_session") == job["id"] or (
                    report.get("session") == job["id"]
                    and report.get("ack") == "end"
                    and report.get("offset") == size
                ):
                    end_acked = True
                elif (report.get("boot") == device["boot"]
                      and report.get("session") == job["id"]
                      and report.get("error")
                      and not (end_acked and report.get("error") == "no_active_session")):
                    raise RuntimeError(report["error"])
                if (not end_acked
                        and report.get("boot") == device["boot"]
                        and (time.monotonic() - last_end_sent) >= 4.0):
                    resend_end = True
            if resend_end:
                try:
                    _send(node_id, end_cmd)
                    last_end_sent = time.monotonic()
                except RuntimeError as exc:
                    logger.warning("插座 OTA end 重发失败（节点 %s，将在验证期内重试）: %s", node_id, exc)
        with _condition:
            report = _nodes.get(node_id, {}).get("report", {})
            if job["status"] in ("succeeded", "failed"):
                return
            if report.get("boot") != device["boot"] and report.get("build") == job["build"]:
                job.update(status="succeeded", error=None, finished_at=time.time())
                return
        raise TimeoutError(f"New firmware boot was not confirmed within {confirm_timeout}s")
    except Exception as exc:
        after_commit = False
        with _condition:
            if job["status"] in ("succeeded", "failed"):
                return
            after_commit = job["status"] == "rebooting"
            job.update(status="failed", error=str(exc), finished_at=time.time())
        if not after_commit:
            try:
                _send(node_id, {**common, "op": "abort"})
            except Exception:
                pass
    finally:
        if is_file and image is not None:
            try:
                image.close()
            except Exception:
                pass
        trim_memory()
