#!/usr/bin/env python3
"""Dewy mDNS Unicast Responder Helper.

Listens on UDP port 5353 (mDNS).
When an mDNS query (QR=0) for '<hostname>.local' is received from the local LAN (e.g. ESP32),
it immediately replies with a UNICAST mDNS A-record response directed to the querier.
This bypasses Wi-Fi client isolation / multicast filtering on home optical modems.
"""

import fcntl
import logging
import os
import socket
import struct
import time

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("mdns_helper")

MDNS_GROUP = "224.0.0.251"
MDNS_PORT = 5353
TARGET_IFACE = os.environ.get("DEWY_NET_INTERFACE", "wlan0").strip() or "wlan0"
MDNS_HOST = (os.environ.get("DEWY_MDNS_HOST") or socket.gethostname()).split(".")[0].lower()
RATE_LIMIT_SEC = 1.0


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
            s.connect(("223.5.5.5", 53))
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
    labels = [host.encode("ascii"), b"local"]
    return b"".join(bytes([len(lbl)]) + lbl for lbl in labels) + b"\x00"


def _build_response(host: str, ip: str) -> bytes:
    """Build an authoritative mDNS A-record response for <host>.local -> ip."""
    resp = bytearray()
    # Transaction ID: 0, Flags: 0x8400 (QR=1 Authoritative Response), ANCOUNT=1
    resp += struct.pack(">HHHHHH", 0, 0x8400, 0, 1, 0, 0)
    resp += _encode_dns_name(host)
    resp += struct.pack(">HHIH4s", 1, 0x8001, 120, 4, socket.inet_aton(ip))
    return bytes(resp)


def _is_mdns_query(data: bytes) -> bool:
    """Return True only if packet is a valid DNS/mDNS Query (QR bit == 0, QDCOUNT > 0)."""
    if len(data) < 12:
        return False
    _, flags, qdcount, _, _, _ = struct.unpack(">HHHHHH", data[:12])
    is_response = bool(flags & 0x8000)
    return (not is_response) and (qdcount > 0)


def main():
    pi_ip = _get_iface_ip(TARGET_IFACE)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    except AttributeError:
        pass

    sock.bind(("", MDNS_PORT))

    if pi_ip:
        mreq = struct.pack("4s4s", socket.inet_aton(MDNS_GROUP), socket.inet_aton(pi_ip))
    else:
        mreq = struct.pack("4sl", socket.inet_aton(MDNS_GROUP), socket.INADDR_ANY)
    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
    except Exception as e:
        logger.warning("Could not add multicast membership for %s: %s", pi_ip or "INADDR_ANY", e)
        mreq = struct.pack("4sl", socket.inet_aton(MDNS_GROUP), socket.INADDR_ANY)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)

    logger.info(
        "Dewy mDNS Unicast Helper started on %s:%d for %s.local -> %s",
        MDNS_GROUP, MDNS_PORT, MDNS_HOST, pi_ip or "pending",
    )

    host_token = MDNS_HOST.encode("ascii")
    last_sent: dict[str, float] = {}
    local_ips = _get_local_ips(pi_ip)
    last_refresh = time.monotonic()

    while True:
        try:
            data, addr = sock.recvfrom(2048)
            now = time.monotonic()
            if now - last_refresh >= 60.0 or not pi_ip:
                pi_ip = _get_iface_ip(TARGET_IFACE)
                local_ips = _get_local_ips(pi_ip)
                last_refresh = now

            sender_ip, sender_port = addr
            if not pi_ip or sender_ip in local_ips:
                continue
            if not _is_mdns_query(data):
                continue
            if host_token not in data.lower():
                continue

            if now - last_sent.get(sender_ip, 0.0) < RATE_LIMIT_SEC:
                continue
            last_sent[sender_ip] = now

            sock.sendto(_build_response(MDNS_HOST, pi_ip), addr)
            logger.info("Sent unicast mDNS response (%s.local -> %s) to %s:%d", MDNS_HOST, pi_ip, sender_ip, sender_port)
        except Exception as e:
            logger.error("Error handling mDNS packet: %s", e)


if __name__ == "__main__":
    main()

