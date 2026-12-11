#!/usr/bin/env bash
# Dewy Network & Cloudflare Tunnel Watchdog
# Checks local Wi-Fi connectivity and Cloudflare Tunnel health, recovering automatically without power-cycling.

set -u

IFACE="${DEWY_NET_INTERFACE:-wlan0}"
CHECK_HOST="223.5.5.5"
FAIL_COUNT_FILE="/run/dewy-watchdog-gw-fails"
FAIL_THRESHOLD=2

# Detect active STA Wi-Fi profile on IFACE, or first autoconnect infrastructure profile
find_wifi_profile() {
    local active
    active="$(nmcli -t -f NAME,TYPE,DEVICE con show --active 2>/dev/null | awk -F: -v dev="$IFACE" '$2=="802-11-wireless" && $3==dev {print $1; exit}')"
    if [ -n "$active" ]; then
        echo "$active"
        return
    fi

    local name mode
    while IFS=: read -r name; do
        [ -z "$name" ] && continue
        mode="$(nmcli -g 802-11-wireless.mode con show "$name" 2>/dev/null || true)"
        if [ "$mode" != "ap" ] && [ "$mode" != "adhoc" ]; then
            echo "$name"
            return
        fi
    done < <(nmcli -t -f NAME,TYPE,AUTOCONNECT con show 2>/dev/null | awk -F: '$2=="802-11-wireless" && $3=="yes" {print $1}')
}

# Detect default gateway dynamically from routing table first (avoids waking nmcli/D-Bus on healthy runs)
WIFI_CON=""
GATEWAY="$(ip route show default dev "$IFACE" 2>/dev/null | awk '/default/{print $3; exit}')"
if [ -z "$GATEWAY" ]; then
    WIFI_CON="$(find_wifi_profile)"
    if [ -n "$WIFI_CON" ]; then
        GATEWAY="$(nmcli -g ipv4.gateway con show "$WIFI_CON" 2>/dev/null || true)"
        [ "$GATEWAY" = "--" ] && GATEWAY=""
    fi
fi

# 1. Check Wi-Fi gateway (require consecutive failures before bouncing Wi-Fi)
if [ -z "$GATEWAY" ] || ! ping -c 2 -W 2 "$GATEWAY" > /dev/null 2>&1; then
    fails=0
    [ -f "$FAIL_COUNT_FILE" ] && fails="$(cat "$FAIL_COUNT_FILE" 2>/dev/null || echo 0)"
    fails=$((fails + 1))
    echo "$fails" > "$FAIL_COUNT_FILE"

    if [ "$fails" -lt "$FAIL_THRESHOLD" ]; then
        logger -t dewy-watchdog "Gateway ${GATEWAY:-<none>} unreachable ($fails/$FAIL_THRESHOLD), waiting before reconnect..."
        exit 0
    fi

    [ -z "$WIFI_CON" ] && WIFI_CON="$(find_wifi_profile)"
    logger -t dewy-watchdog "Gateway ${GATEWAY:-<none>} unreachable ($fails/$FAIL_THRESHOLD), attempting Wi-Fi reconnect (${WIFI_CON:-auto})..."
    if [ -n "$WIFI_CON" ]; then
        nmcli connection up "$WIFI_CON" > /dev/null 2>&1 || nmcli device connect "$IFACE" > /dev/null 2>&1 || true
    else
        nmcli device connect "$IFACE" > /dev/null 2>&1 || true
    fi
    rm -f "$FAIL_COUNT_FILE"
    exit 0
fi

rm -f "$FAIL_COUNT_FILE"

# 2. Check Internet connectivity
if ! ping -c 2 -W 2 "$CHECK_HOST" > /dev/null 2>&1; then
    # Internet is temporarily down (e.g. ISP drop), don't restart services unnecessarily
    exit 0
fi

# 3. Check cloudflared service state
if ! systemctl is-active --quiet cloudflared; then
    logger -t dewy-watchdog "cloudflared inactive, restarting service..."
    systemctl restart cloudflared
fi

