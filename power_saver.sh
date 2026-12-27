#!/bin/bash
# Power-Saver script for Raspberry Pi Zero 2 W
#
# Usage:
#   ./power_saver.sh enable  [--no-watchdog]   进入省电模式（默认自动挂看门狗）
#   ./power_saver.sh disable                   退出省电模式并撤销看门狗
#   ./power_saver.sh pet                       续期看门狗（由 core/logic/power.py 定期调用）
#   ./power_saver.sh status                    查看当前 rfkill 与看门狗状态
#
# ── 为什么需要看门狗 ────────────────────────────────────────────────
# enable 会 rfkill block wifi + bluetooth，这台设备没有网口，一旦断网
# 就完全失联、只能物理断电。为避免这种情况，enable 默认会挂一个
# systemd 瞬态定时器：到点自动执行 disable 把网络放回来。
#
# 想长期停留在省电模式的调用方（core/logic/power.py）必须周期性执行
# `pet` 来续期。任何异常——服务崩溃、电流传感器读不到值、恢复逻辑卡死——
# 都会导致无人续期，看门狗到点触发，网络自动恢复。
#
# 超时时间默认 30 分钟，可用环境变量 DEWY_POWERSAVE_WATCHDOG_MIN 覆盖。
# --no-watchdog 可跳过（仅限有物理访问的场合，例如接了屏幕键盘调试）。
# ────────────────────────────────────────────────────────────────

ACTION="${1:-}"
OPTION="${2:-}"

SCRIPT_PATH="$(readlink -f "$0")"
WATCHDOG_UNIT="dewy-powersave-watchdog"
WATCHDOG_MINUTES="${DEWY_POWERSAVE_WATCHDOG_MIN:-30}"
if ! [[ "$WATCHDOG_MINUTES" =~ ^[1-9][0-9]*$ ]]; then
    echo "WARNING: DEWY_POWERSAVE_WATCHDOG_MIN=$WATCHDOG_MINUTES 非法，退回默认 30 分钟" >&2
    WATCHDOG_MINUTES=30
fi

# 以 root 运行时不需要 sudo；非 root 使用 -n 非交互模式，避免无 TTY 时挂起等待密码
if [ "$(id -u)" -eq 0 ]; then SUDO=""; else SUDO="sudo -n"; fi

# ==============================================================================
# 看门狗（双槽轮换：先成功挂新定时器，再停旧定时器，pet 失败时绝不丢安全网）
# ==============================================================================

_stop_unit() {
    local unit="$1"
    $SUDO systemctl stop "${unit}.timer" >/dev/null 2>&1 || true
    $SUDO systemctl reset-failed "${unit}.timer" "${unit}.service" >/dev/null 2>&1 || true
}

arm_watchdog() {
    if ! command -v systemd-run >/dev/null 2>&1; then
        return 1
    fi

    # 选一个当前未激活的槽位先挂起新定时器；新定时器确认挂载成功后再停旧槽位
    local next_unit prev_unit err
    if systemctl is-active --quiet "${WATCHDOG_UNIT}-a.timer" 2>/dev/null; then
        next_unit="${WATCHDOG_UNIT}-b"
        prev_unit="${WATCHDOG_UNIT}-a"
    else
        next_unit="${WATCHDOG_UNIT}-a"
        prev_unit="${WATCHDOG_UNIT}-b"
    fi

    _stop_unit "$next_unit"
    if ! err="$($SUDO systemd-run \
        --unit="$next_unit" \
        --description="dewy power-save auto-revert" \
        --on-active="${WATCHDOG_MINUTES}min" \
        --timer-property=AccuracySec=5s \
        --setenv=DEWY_WATCHDOG_FIRED=1 \
        "$SCRIPT_PATH" disable 2>&1)"; then
        echo "ERROR: systemd-run 挂载看门狗失败: $err" >&2
        return 1
    fi

    _stop_unit "$prev_unit"
    _stop_unit "$WATCHDOG_UNIT"
    return 0
}

cancel_watchdog() {
    # 由看门狗自己触发的 disable 不去停自己，避免自锁；但清理其余遗留槽位
    if [ "${DEWY_WATCHDOG_FIRED:-}" = "1" ]; then
        return 0
    fi
    _stop_unit "${WATCHDOG_UNIT}-a"
    _stop_unit "${WATCHDOG_UNIT}-b"
    _stop_unit "$WATCHDOG_UNIT"
    return 0
}

watchdog_active() {
    systemctl is-active --quiet "${WATCHDOG_UNIT}-a.timer" 2>/dev/null \
        || systemctl is-active --quiet "${WATCHDOG_UNIT}-b.timer" 2>/dev/null \
        || systemctl is-active --quiet "${WATCHDOG_UNIT}.timer" 2>/dev/null
}

# ==============================================================================
# 省电模式开关
# ==============================================================================

do_enable() {
    echo "Enabling Power-Saving Mode..."

    # 1. Turn off HDMI
    if command -v vcgencmd >/dev/null 2>&1; then
        vcgencmd display_power 0 || true
    elif command -v tvservice >/dev/null 2>&1; then
        tvservice -o || true
    fi

    # 2. Turn off ACT and PWR LEDs (先关 trigger 防止 mmc0 立刻点亮 ACT)
    if [ -f /sys/class/leds/ACT/trigger ]; then
        echo none | $SUDO tee /sys/class/leds/ACT/trigger >/dev/null 2>&1 || true
    fi
    if [ -f /sys/class/leds/ACT/brightness ]; then
        echo 0 | $SUDO tee /sys/class/leds/ACT/brightness >/dev/null 2>&1 || true
    fi
    if [ -f /sys/class/leds/PWR/trigger ]; then
        echo none | $SUDO tee /sys/class/leds/PWR/trigger >/dev/null 2>&1 || true
    fi
    if [ -f /sys/class/leds/PWR/brightness ]; then
        echo 0 | $SUDO tee /sys/class/leds/PWR/brightness >/dev/null 2>&1 || true
    fi

    # 3. Block Wi-Fi and Bluetooth to save radio power
    echo "Blocking WiFi and Bluetooth..."
    if command -v rfkill >/dev/null 2>&1; then
        $SUDO rfkill block wifi bluetooth || return 1
    fi

    # 4. CPU Hotplug: Disable secondary CPU cores dynamically (keep cpu0 alive)
    echo "Disabling extra CPU cores..."
    for cpu_online in /sys/devices/system/cpu/cpu[1-9]*/online; do
        if [ -f "$cpu_online" ]; then
            echo 0 | $SUDO tee "$cpu_online" >/dev/null 2>&1 || true
        fi
    done

    echo "Power-Saving Mode ENABLED."
    return 0
}

do_disable() {
    echo "Disabling Power-Saving Mode..."
    local rc=0

    # 1. Unblock Wi-Fi and Bluetooth FIRST (最关键：必须确认解封成功)
    echo "Unblocking WiFi and Bluetooth..."
    if command -v rfkill >/dev/null 2>&1; then
        if ! $SUDO rfkill unblock wifi bluetooth; then
            echo "ERROR: rfkill unblock 失败，保留看门狗兜底" >&2
            rc=1
        fi
    fi

    # 2. CPU Hotplug: Enable all secondary CPU cores dynamically
    echo "Enabling all CPU cores..."
    for cpu_online in /sys/devices/system/cpu/cpu[1-9]*/online; do
        if [ -f "$cpu_online" ]; then
            echo 1 | $SUDO tee "$cpu_online" >/dev/null 2>&1 || true
        fi
    done

    # 3. Turn on HDMI
    if command -v vcgencmd >/dev/null 2>&1; then
        vcgencmd display_power 1 || true
    elif command -v tvservice >/dev/null 2>&1; then
        tvservice -p || true
    fi

    # 4. Turn on ACT and PWR LEDs (Restore to default triggers)
    if [ -f /sys/class/leds/ACT/trigger ]; then
        echo mmc0 | $SUDO tee /sys/class/leds/ACT/trigger >/dev/null 2>&1 || true
    fi
    if [ -f /sys/class/leds/PWR/trigger ]; then
        echo default-on | $SUDO tee /sys/class/leds/PWR/trigger >/dev/null 2>&1 || true
    fi

    echo "Power-Saving Mode DISABLED."
    return $rc
}

# ==============================================================================
# 入口
# ==============================================================================

case "$ACTION" in
    enable)
        if [ "$OPTION" = "--no-watchdog" ]; then
            echo "WARNING: 未挂看门狗，断网后只能物理断电恢复。"
            do_enable
        else
            # 先挂看门狗再断网：万一 arm 失败，此时网络还在，来得及拒绝
            if arm_watchdog; then
                echo "看门狗已挂载：${WATCHDOG_MINUTES} 分钟后自动恢复网络（除非期间执行 pet 续期）。"
                if ! do_enable; then
                    cancel_watchdog
                    exit 1
                fi
            else
                echo "ERROR: 无法挂载看门狗（systemd-run 不可用或权限不足），已拒绝进入省电模式。" >&2
                echo "       如确实需要，请用: $0 enable --no-watchdog" >&2
                exit 1
            fi
        fi
        ;;

    disable)
        # 先确认网络恢复成功，再撤销看门狗；解封失败时保留看门狗兜底
        if do_disable; then
            cancel_watchdog
        else
            exit 1
        fi
        ;;

    pet)
        if ! arm_watchdog; then
            echo "ERROR: 看门狗续期失败（原有看门狗若已激活则保持不变）。" >&2
            exit 1
        fi
        echo "看门狗已续期 ${WATCHDOG_MINUTES} 分钟。"
        ;;

    watchdog-cancel)
        cancel_watchdog
        echo "看门狗已撤销（省电状态未改变）。"
        ;;

    status)
        if command -v rfkill >/dev/null 2>&1; then
            rfkill list wifi bluetooth 2>/dev/null | grep -E "^[0-9]+:|Soft blocked"
        fi
        if watchdog_active; then
            echo "watchdog: ARMED"
            systemctl list-timers "${WATCHDOG_UNIT}*.timer" --no-pager 2>/dev/null | head -4
        else
            echo "watchdog: not armed"
        fi
        ;;

    *)
        echo "Usage: $0 [enable [--no-watchdog]|disable|pet|watchdog-cancel|status]"
        exit 1
        ;;
esac
