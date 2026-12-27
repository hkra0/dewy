#!/usr/bin/env python3
"""Dewy mDNS Unicast Responder Helper.

Listens on UDP port 5353 (mDNS).
When an mDNS query (QR=0) for '<hostname>.local' is received from the local LAN (e.g. ESP32),
it immediately replies with a UNICAST mDNS A-record response directed to the querier.
This bypasses Wi-Fi client isolation / multicast filtering on home optical modems.
"""

from __future__ import annotations

import fcntl
import logging
import os
import socket
import struct
import time

log_level = getattr(logging, os.environ.get("DEWY_LOG_LEVEL", "INFO").upper(), logging.INFO)
logging.basicConfig(level=log_level, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("mdns_helper")

MDNS_GROUP = "224.0.0.251"
MDNS_PORT = 5353
TARGET_IFACE = os.environ.get("DEWY_NET_INTERFACE", "wlan0").strip() or "wlan0"
MDNS_HOST = (os.environ.get("DEWY_MDNS_HOST") or socket.gethostname()).split(".")[0].lower()
PROBE_HOST = os.environ.get("DEWY_PROBE_HOST", "8.8.8.8").strip() or "8.8.8.8"
RATE_LIMIT_SEC = 1.0
MAX_RATE_TRACKED = 64


def _get_iface_ip(iface: str) -> str | None:
    """Return the primary IPv4 address of iface, falling back to default-route IP."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            packed = fcntl.ioctl(
                s.fileno(),
                0x8915,  # SIOCGIFADDR
                struct.pack("256s", iface[:15].encode("utf-8")),
            )
            return socket.inet_ntoa(packed[20:24])
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((PROBE_HOST, 53))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        pass
    return None


def _get_local_ips(primary_ip: str | None) -> set[str]:
    """Collect all local IPv4 addresses so we never reply to our own packets."""
    ips = {"127.0.0.1", "0.0.0.0"}
    if primary_ip:
        ips.add(primary_ip)
    try:
        with open("/proc/net/fib_trie", "r", encoding="utf-8") as f:
            prev = ""
            for line in f:
                if "/32 host LOCAL" in line:
                    ip = prev.strip().lstrip("|--").strip()
                    if ip.count(".") == 3:
                        ips.add(ip)
                prev = line
    except OSError:
        pass
    return ips


def _encode_dns_name(host: str) -> bytes:
    """Encode '<host>.local' in DNS wire label format."""
    labels = [host.encode("idna"), b"local"]
    return b"".join(bytes([len(lbl)]) + lbl for lbl in labels) + b"\x00"


def _build_response(host: str, ip: str, txid: int = 0, legacy_unicast: bool = False) -> bytes:
    """Build an authoritative mDNS A-record response for <host>.local -> ip."""
    resp = bytearray()
    # Flags: 0x8400 (QR=1 Authoritative Response), ANCOUNT=1
    resp += struct.pack(">HHHHHH", txid if legacy_unicast else 0, 0x8400, 0, 1, 0, 0)
    resp += _encode_dns_name(host)
    rr_class = 0x0001 if legacy_unicast else 0x8001
    ttl = 10 if legacy_unicast else 120
    resp += struct.pack(">HHIH4s", 1, rr_class, ttl, 4, socket.inet_aton(ip))
    return bytes(resp)


def _match_mdns_a_query(data: bytes, target_host: str) -> tuple[bool, int]:
    """Parse DNS header & question section; return (matches_A_or_ANY_for_host_local, txid)."""
    if len(data) < 12:
        return False, 0
    txid, flags, qdcount, _, _, _ = struct.unpack(">HHHHHH", data[:12])
    if (flags & 0x8000) or qdcount <= 0:
        return False, 0

    pos = 12
    expected = (target_host.lower(), "local")
    for _ in range(min(qdcount, 16)):
        labels = []
        jumped = False
        orig_pos = pos
        steps = 0
        while pos < len(data) and steps < 64:
            steps += 1
            length = data[pos]
            if length == 0:
                pos += 1
                break
            if (length & 0xC0) == 0xC0:
                if pos + 1 >= len(data):
                    return False, 0
                ptr = ((length & 0x3F) << 8) | data[pos + 1]
                if not jumped:
                    orig_pos = pos + 2
                    jumped = True
                pos = ptr
                continue
            pos += 1
            if pos + length > len(data):
                return False, 0
            labels.append(data[pos:pos + length].decode("ascii", errors="ignore").lower())
            pos += length
        if jumped:
            pos = orig_pos
        if pos + 4 > len(data):
            return False, 0
        qtype, _ = struct.unpack(">HH", data[pos:pos + 4])
        pos += 4
        if tuple(labels) == expected and qtype in (1, 255):  # A or ANY
            return True, txid
    return False, 0


def _join_multicast(sock: socket.socket, ip: str | None, quiet: bool = False) -> str | None:
    """Join 224.0.0.251 using 8-byte ip_mreq (4s4s) safely on both 32-bit and 64-bit platforms."""
    iface_ip = ip or "0.0.0.0"
    mreq = struct.pack("4s4s", socket.inet_aton(MDNS_GROUP), socket.inet_aton(iface_ip))
    log = logger.debug if quiet else logger.warning
    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        return iface_ip
    except OSError as e:
        log("Could not add multicast membership for %s: %s", iface_ip, e)
        if iface_ip != "0.0.0.0":
            try:
                fallback = struct.pack("4s4s", socket.inet_aton(MDNS_GROUP), socket.inet_aton("0.0.0.0"))
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, fallback)
                return "0.0.0.0"
            except OSError as e2:
                log("Fallback INADDR_ANY multicast join also failed: %s", e2)
    return None


def _drop_multicast(sock: socket.socket, joined_ip: str | None) -> None:
    if not joined_ip:
        return
    try:
        mreq = struct.pack("4s4s", socket.inet_aton(MDNS_GROUP), socket.inet_aton(joined_ip))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_DROP_MEMBERSHIP, mreq)
    except OSError:
        pass


def main():
    pi_ip = _get_iface_ip(TARGET_IFACE)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    except AttributeError:
        pass

    sock.bind(("", MDNS_PORT))
    sock.settimeout(15.0)
    joined_ip = _join_multicast(sock, pi_ip) if pi_ip else None
    join_failed_logged = (pi_ip is not None and joined_ip is None)

    logger.info(
        "Dewy mDNS Unicast Helper started on %s:%d for %s.local -> %s",
        MDNS_GROUP, MDNS_PORT, MDNS_HOST, pi_ip or "pending",
    )

    last_sent: dict[str, float] = {}
    local_ips = _get_local_ips(pi_ip)
    last_refresh = time.monotonic()

    while True:
        try:
            now = time.monotonic()
            # 省电模式或断网无 IP 时按 15s 周期重试，避免被本机 lo 包唤醒后高频轮询与刷盘警告日志
            refresh_sec = 60.0 if (pi_ip and joined_ip) else 15.0
            if now - last_refresh >= refresh_sec:
                new_ip = _get_iface_ip(TARGET_IFACE)
                if new_ip != pi_ip or (new_ip is not None and joined_ip is None):
                    _drop_multicast(sock, joined_ip)
                    if new_ip is not None:
                        joined_ip = _join_multicast(sock, new_ip, quiet=join_failed_logged)
                        if joined_ip is None:
                            if not join_failed_logged:
                                logger.warning("mDNS multicast join unavailable for %s; will retry silently", new_ip)
                                join_failed_logged = True
                        else:
                            join_failed_logged = False
                    else:
                        joined_ip = None
                        join_failed_logged = False
                    if new_ip != pi_ip:
                        logger.info("mDNS IP updated: %s -> %s", pi_ip or "none", new_ip or "none")
                    pi_ip = new_ip
                local_ips = _get_local_ips(pi_ip)
                last_refresh = now

            try:
                data, addr = sock.recvfrom(2048)
            except socket.timeout:
                continue

            sender_ip, sender_port = addr
            if not pi_ip or sender_ip in local_ips:
                continue
            matched, txid = _match_mdns_a_query(data, MDNS_HOST)
            if not matched:
                continue

            now = time.monotonic()
            if now - last_sent.get(sender_ip, 0.0) < RATE_LIMIT_SEC:
                continue
            if len(last_sent) >= MAX_RATE_TRACKED:
                last_sent = {k: v for k, v in last_sent.items() if now - v < 60.0}
            last_sent[sender_ip] = now

            legacy = (sender_port != MDNS_PORT)
            sock.sendto(_build_response(MDNS_HOST, pi_ip, txid=txid, legacy_unicast=legacy), addr)
            logger.debug("Sent unicast mDNS response (%s.local -> %s) to %s:%d", MDNS_HOST, pi_ip, sender_ip, sender_port)
        except Exception as e:
            logger.error("Error handling mDNS packet: %s", e)


if __name__ == "__main__":
    main()

