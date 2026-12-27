#!/usr/bin/env bash
# Dewy Network & Cloudflare Tunnel Watchdog
# Checks local Wi-Fi connectivity and Cloudflare Tunnel health, recovering automatically without power-cycling.

set -u

# 省电模式正在故意关闭 Wi-Fi（看门狗定时器激活）时静默退出，不与 power_saver.sh 打架
if systemctl is-active --quiet dewy-powersave-watchdog-a.timer 2>/dev/null \
    || systemctl is-active --quiet dewy-powersave-watchdog-b.timer 2>/dev/null \
    || systemctl is-active --quiet dewy-powersave-watchdog.timer 2>/dev/null; then
    exit 0
fi

detect_iface() {
    if [ -n "${DEWY_NET_INTERFACE:-}" ]; then
        echo "$DEWY_NET_INTERFACE"
        return
    fi
    local def_dev
    def_dev="$(ip route show default 2>/dev/null | awk '/default/{for(i=1;i<=NF;i++) if($i=="dev"){print $(i+1); exit}}')"
    if [ -n "$def_dev" ]; then
        echo "$def_dev"
        return
    fi
    local wl
    for wl in /sys/class/net/wl*; do
        if [ -d "$wl" ]; then
            basename "$wl"
            return
        fi
    done
    echo "wlan0"
}

IFACE="$(detect_iface)"
# Accept both comma- and space-separated DEWY_CHECK_HOSTS (matches core/logic/system.py)
CHECK_HOSTS="${DEWY_CHECK_HOSTS:-223.5.5.5 8.8.8.8 1.1.1.1}"
CHECK_HOSTS="${CHECK_HOSTS//,/ }"
TUNNEL_SERVICE="${DEWY_TUNNEL_SERVICE:-cloudflared}"
FAIL_COUNT_FILE="/run/dewy-watchdog-gw-fails"
FAIL_THRESHOLD=2

run_timed() {
    if command -v timeout >/dev/null 2>&1; then
        timeout 20 "$@"
    else
        "$@"
    fi
}

# Detect active STA Wi-Fi profile on IFACE, or first autoconnect infrastructure profile
find_wifi_profile() {
    command -v nmcli >/dev/null 2>&1 || return
    local active
    active="$(nmcli -t -f DEVICE,TYPE,NAME con show --active 2>/dev/null | awk -F: -v dev="$IFACE" '$1==dev && $2=="802-11-wireless" {sub(/^[^:]*:[^:]*:/, ""); gsub(/\\:/, ":"); print; exit}')"
    if [ -n "$active" ]; then
        echo "$active"
        return
    fi

    local name mode
    while IFS= read -r name; do
        [ -z "$name" ] && continue
        mode="$(nmcli -g 802-11-wireless.mode con show "$name" 2>/dev/null || true)"
        if [ "$mode" != "ap" ] && [ "$mode" != "adhoc" ]; then
            echo "$name"
            return
        fi
    done < <(nmcli -t -f TYPE,AUTOCONNECT,NAME con show 2>/dev/null | awk -F: '$1=="802-11-wireless" && $2=="yes" {sub(/^[^:]*:[^:]*:/, ""); gsub(/\\:/, ":"); print}')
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
    if [ -f "$FAIL_COUNT_FILE" ]; then
        raw_fails="$(cat "$FAIL_COUNT_FILE" 2>/dev/null || echo 0)"
        [[ "$raw_fails" =~ ^[0-9]+$ ]] && fails="$raw_fails"
    fi
    fails=$((fails + 1))
    echo "$fails" > "$FAIL_COUNT_FILE"

    if [ "$fails" -lt "$FAIL_THRESHOLD" ]; then
        logger -t dewy-watchdog "Gateway ${GATEWAY:-<none>} unreachable ($fails/$FAIL_THRESHOLD), waiting before reconnect..."
        exit 0
    fi

    [ -z "$WIFI_CON" ] && WIFI_CON="$(find_wifi_profile)"
    logger -t dewy-watchdog "Gateway ${GATEWAY:-<none>} unreachable ($fails/$FAIL_THRESHOLD), attempting Wi-Fi reconnect (${WIFI_CON:-auto})..."
    if command -v nmcli >/dev/null 2>&1; then
        if [ -n "$WIFI_CON" ]; then
            run_timed nmcli connection up "$WIFI_CON" > /dev/null 2>&1 || run_timed nmcli device connect "$IFACE" > /dev/null 2>&1 || true
        else
            run_timed nmcli device connect "$IFACE" > /dev/null 2>&1 || true
        fi
    fi
    rm -f "$FAIL_COUNT_FILE"
    exit 0
fi

rm -f "$FAIL_COUNT_FILE"

# 2. Check Internet connectivity (any configured host reachable = online)
internet_ok=0
for host in $CHECK_HOSTS; do
    if ping -c 2 -W 2 "$host" > /dev/null 2>&1; then
        internet_ok=1
        break
    fi
done
if [ "$internet_ok" -ne 1 ]; then
    # Internet is temporarily down (e.g. ISP drop), don't restart services unnecessarily
    exit 0
fi

# 3. Check tunnel service state ONLY if the service is actually installed & enabled
if systemctl is-enabled --quiet "$TUNNEL_SERVICE" 2>/dev/null; then
    if ! systemctl is-active --quiet "$TUNNEL_SERVICE"; then
        logger -t dewy-watchdog "${TUNNEL_SERVICE} inactive, restarting service..."
        systemctl restart "$TUNNEL_SERVICE"
    fi
fi

