"""Authenticated MQTT maintenance, bounded logs and stop-and-wait OTA transfers.

No firmware URLs or inbound ESP ports: the Pi sends 768-byte chunks over MQTT.
Only a matching, signed result from a validated new boot confirms success.
Runtime state is deliberately bounded and ephemeral; restarting the Pi cancels jobs.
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

logger = logging.getLogger(__name__)

MAX_FIRMWARE = 4 * 1024 * 1024
_SCAN_CHUNK_SIZE = 65536
_SCAN_OVERLAP = 128
CHUNK_SIZE = 768
BOOT_CONFIRM_TIMEOUT = 210  # 120s device trial deadline plus rollback/reconnection budget.
ACTIVE_STATUSES = ("sending", "rebooting", "verifying")
_condition = threading.Condition(threading.RLock())
_nodes = {}
_jobs = {}


def _info(node_id):
    info = state.hardware_manager.mqtt_nodes.get(node_id)
    if not info or not info.get("config_topic"):
        raise ValueError("Unknown maintenance node")
    if len(info.get("maintenance_key", "")) < 32:
        raise ValueError("Configure a per-node maintenance_key of at least 32 characters first")
    return info


def topics():
    return {f"{info['config_topic']}/maintenance/state": node
            for node, info in state.hardware_manager.mqtt_nodes.items()
            if info.get("config_topic") and len(info.get("maintenance_key", "")) >= 32}


def receive(topic, envelope):
    node = topics().get(topic)
    if node is None:
        return False
    body, mac = envelope.get("body"), envelope.get("mac")
    if not isinstance(body, str) or len(body) > 4096 or not isinstance(mac, str):
        return True
    expected = hmac.new(_info(node)["maintenance_key"].encode(), body.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, mac):
        return True
    report = json.loads(body)
    if not isinstance(report, dict) or not isinstance(report.get("boot"), str):
        return True
    with _condition:
        entry = _nodes.setdefault(node, {"logs": deque(maxlen=300), "seq": 0})
        # A retained packet is never used for liveness (firmware publishes non-retained).
        entry["report"] = report
        entry["seen"] = time.monotonic()
        job = _jobs.get(node)
        if job and job.get("status") != "sending":
            _reconcile_result(job, report)
        if isinstance(report.get("log"), str):
            entry["seq"] += 1
            entry["logs"].append({"seq": entry["seq"], "time": time.time(),
                                  "boot": report["boot"], "text": report["log"][:512]})
        _condition.notify_all()
    return True


def status(node_id, after=0):
    _info(node_id)
    with _condition:
        entry = _nodes.get(node_id, {})
        report = entry.get("report", {})
        return {"online": time.monotonic() - entry.get("seen", float("-inf")) < 20,
                "device": {k: report[k] for k in ("boot", "board", "build", "target", "free_heap", "ota_max", "uptime", "dropped_logs", "rollback", "ota_protocol", "boot_state", "update_result") if k in report},
                "job": dict(_jobs[node_id]) if node_id in _jobs else None,
                "cursor": entry.get("seq", 0),
                "logs": [dict(line) for line in entry.get("logs", ()) if line["seq"] > after]}


def _send(node, command):
    info = _info(node)
    body = json.dumps(command, separators=(",", ":"), ensure_ascii=True)
    mac = hmac.new(info["maintenance_key"].encode(), body.encode(), hashlib.sha256).hexdigest()
    client = state.global_mqtt_client
    if client is None or not client.is_connected():
        raise RuntimeError("MQTT broker disconnected")
    result = client.publish(f"{info['config_topic']}/maintenance/set",
                            json.dumps({"body": body, "mac": mac}), qos=1, retain=False)
    if result.rc != 0:
        raise RuntimeError("MQTT publish failed")


def _exchange(node, command, expected_offset):
    # Repeated begin/chunk/end commands are idempotent on the device.
    for _ in range(4):
        _send(node, command)
        deadline = time.monotonic() + 5
        with _condition:
            while time.monotonic() < deadline:
                report = _nodes[node]["report"]
                if report.get("boot") != command["boot"]:
                    raise RuntimeError("Node rebooted during transfer")
                if report.get("session") == command["session"]:
                    if report.get("error"):
                        raise RuntimeError(report["error"])
                    if report.get("offset") == expected_offset and report.get("ack") == command["op"]:
                        return
                _condition.wait(max(0, deadline - time.monotonic()))
    raise RuntimeError("Node acknowledgement timed out; old firmware remains active until commit")


def _is_file_like(obj):
    return hasattr(obj, "read") and hasattr(obj, "seek")


def _inspect_image(image, node, board):
    """校验固件镜像并单遍流式计算 (size, build, sha256_hex, md5_hex)。

    兼容 bytes/bytearray（单元测试）与文件对象（生产 HTTP 流式临时文件，峰值内存 < 64 KB）。
    """
    marker = f"DEWY_TARGET:{node}:{board}".encode() + b"\x00"
    proto = b"DEWY_OTA:2\x00"
    build_re = re.compile(rb"DEWY_BUILD:([0-9a-f]{32})\x00")

    if not _is_file_like(image):
        size = len(image)
        if not 256 <= size <= MAX_FIRMWARE or image[0] != 0xE9:
            raise ValueError("Select an ESP32 application firmware.bin (256 bytes–4 MiB)")
        if marker not in image:
            raise ValueError("Firmware target does not match this node/board; rebuild with DEWY_NODE")
        if proto not in image:
            raise ValueError("Firmware lacks delayed boot validation/rollback protocol v2; rebuild before updating")
        builds = build_re.findall(image)
        if len(set(builds)) != 1:
            raise ValueError("Missing or ambiguous firmware build identity")
        return size, builds[0].decode(), hashlib.sha256(image).hexdigest(), hashlib.md5(image).hexdigest()

    image.seek(0, 2)
    size = image.tell()
    image.seek(0)
    first = image.read(1)
    if not 256 <= size <= MAX_FIRMWARE or not first or first[0] != 0xE9:
        raise ValueError("Select an ESP32 application firmware.bin (256 bytes–4 MiB)")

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
        raise ValueError("Firmware lacks delayed boot validation/rollback protocol v2; rebuild before updating")
    if len(builds) != 1:
        raise ValueError("Missing or ambiguous firmware build identity")
    return size, next(iter(builds)).decode(), sha256_h.hexdigest(), md5_h.hexdigest()


def validate_image(image, node, board):
    _, build, _, _ = _inspect_image(image, node, board)
    return build


def start_update(node_id, image):
    _info(node_id)
    with _condition:
        current = status(node_id)
        if not current["online"]:
            raise RuntimeError("Node offline or maintenance firmware not installed")
        device = current["device"]
        if device.get("rollback") is not True or device.get("ota_protocol") != "DEWY_OTA:2":
            raise ValueError("Install the rollback-enabled maintenance baseline with USB before remote updates")
        if device.get("boot_state") != "valid":
            raise RuntimeError("Current firmware is still awaiting boot validation")
        size, build, sha256_hex, md5_hex = _inspect_image(image, node_id, device.get("board", ""))
        if size > device.get("ota_max", 0):
            raise ValueError("Firmware exceeds the node's OTA partition")
        if current["job"] and current["job"]["status"] in ACTIVE_STATUSES:
            raise RuntimeError("An update is already running for this node")
        session = secrets.token_hex(16)
        job = {"id": session, "status": "sending", "sent": 0, "size": size,
               "sha256": sha256_hex, "build": build, "error": None,
               "error_code": None, "boot": device["boot"], "started_at": time.time()}
        _jobs[node_id] = job
        source = image if (_is_file_like(image) or isinstance(image, bytes)) else bytes(image)
        threading.Thread(target=_transfer, args=(node_id, source, dict(device), job, size, md5_hex),
                         daemon=True, name=f"ota-{node_id}").start()
        return dict(job)


def _reconcile_result(job, report):
    """Only a matching persisted device result can settle a reboot/rollback outcome."""
    result = report.get("update_result")
    if not isinstance(result, dict) or result.get("session") != job["id"] or result.get("build") != job["build"]:
        return False
    if result.get("status") == "rolled_back":
        job.update(status="failed", error_code="rolled_back", device_error=result.get("code", "boot_failed_or_interrupted"),
                   error="New firmware failed its boot trial; the previous firmware has been restored",
                   finished_at=time.time())
        return True
    if result.get("status") == "failed":
        job.update(status="failed", error_code="device_rejected", device_error=result.get("code"),
                   error="Device rejected the candidate image; inspect device_error and logs", finished_at=time.time())
        return True
    if (result.get("status") == "succeeded" and report.get("boot_state") == "valid"
            and report.get("build") == job["build"] and report.get("boot") != job["boot"]):
        job.update(status="succeeded", error=None, error_code=None, finished_at=time.time())
        return True
    return False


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


def _transfer(node, image, device, job, size=None, md5_hex=None):
    common = {"boot": device["boot"], "session": job["id"]}
    is_file = _is_file_like(image)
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

        _exchange(node, {**common, "op": "begin", "size": size, "target": node,
                         "board": device["board"], "md5": md5_hex}, 0)
        for offset, chunk in _iter_chunks(image, CHUNK_SIZE):
            _exchange(node, {**common, "op": "chunk", "offset": offset,
                             "data": base64.b64encode(chunk).decode()}, offset + len(chunk))
            with _condition:
                job["sent"] = offset + len(chunk)
        # 传输完毕立刻释放固件引用/关闭临时文件，不必等到 210s 重启验证结束
        if is_file:
            image.close()
            is_file = False
        image = None
        # End ACK can be lost as the node restarts; a verified new boot is decisive.
        with _condition:
            job["status"] = "rebooting"
        end_cmd = {**common, "op": "end", "build": job["build"]}
        last_end_sent = float("-inf")
        try:
            _send(node, end_cmd)
            last_end_sent = time.monotonic()
        except RuntimeError as exc:
            logger.warning("OTA end 首次发送失败（节点 %s，将在验证期内重试）: %s", node, exc)
        deadline = time.monotonic() + BOOT_CONFIRM_TIMEOUT
        while time.monotonic() < deadline:
            cmd_to_send = None
            with _condition:
                if job["status"] in ("succeeded", "failed"):
                    return
                report = _nodes[node]["report"]
                if _reconcile_result(job, report):
                    return
                if report.get("boot") != device["boot"] and report.get("build") == job["build"]:
                    job["status"] = "verifying"
                    if report.get("boot_state") == "pending_verify" and report.get("health_ready") is True:
                        cmd_to_send = {"op": "confirm", "boot": report["boot"],
                                       "session": job["id"], "build": job["build"]}
                if report.get("session") == job["id"] and report.get("error"):
                    raise RuntimeError(report["error"])
            if cmd_to_send is not None:
                # 在释放 _condition 后发送 MQTT，避免阻塞同锁上的心跳/状态读取；
                # 提交后遇到瞬时 MQTT 断连不能中止验证循环，否则健康新固件会因收不到 confirm 而回滚。
                try:
                    _send(node, cmd_to_send)
                except RuntimeError as exc:
                    logger.warning("OTA confirm 发送失败（节点 %s，将在验证期内重试）: %s", node, exc)
                with _condition:
                    if job["status"] in ("succeeded", "failed") or _reconcile_result(job, _nodes[node]["report"]):
                        return
            # Retry commit if its MQTT delivery was lost (throttled to >= 3s so serial logs don't flood).
            with _condition:
                _condition.wait(3)
                if job["status"] in ("succeeded", "failed") or _reconcile_result(job, _nodes[node]["report"]):
                    return
                should_retry_end = (
                    job["status"] == "rebooting"
                    and _nodes[node]["report"].get("boot") == device["boot"]
                    and (time.monotonic() - last_end_sent) >= 3.0
                )
            if should_retry_end:
                try:
                    _send(node, end_cmd)
                    last_end_sent = time.monotonic()
                except RuntimeError as exc:
                    logger.warning("OTA end 重发失败（节点 %s，将在验证期内重试）: %s", node, exc)
        with _condition:
            if job["status"] in ("succeeded", "failed") or _reconcile_result(job, _nodes[node]["report"]):
                return
        raise TimeoutError("Boot/rollback outcome is unconfirmed; inspect current build and connectivity before retrying")
    except Exception as exc:
        after_commit = False
        with _condition:
            if job["status"] in ("succeeded", "failed"):
                return
            after_commit = job["status"] in ("rebooting", "verifying")
            job["status"] = "failed"
            job["error"] = str(exc)
            job["error_code"] = "outcome_unknown" if after_commit else "transfer_failed"
            job["finished_at"] = time.time()
        if not after_commit:
            try:
                _send(node, {**common, "op": "abort"})
            except Exception:
                pass  # The device independently aborts an idle transfer after 30 seconds.
    finally:
        if is_file and image is not None:
            try:
                image.close()
            except Exception:
                pass
        trim_memory()
