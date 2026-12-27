"""系统与网络状态查询。无副作用，供其它模块与 /api/monitor 使用。"""

import glob
import logging
import os
import platform
import re
import socket

from core.paths import DATA_DIR

logger = logging.getLogger(__name__)

# 网卡名不是到处都叫 wlan0：桌面 Linux 上是 wlp2s0 之类，有线接入则是 eth0。
# 留一个环境变量给能确定的人，其余情况自动挑一张已连接的物理网卡。
NET_INTERFACE = os.environ.get("DEWY_NET_INTERFACE", "").strip()

_DEFAULT_CHECK_HOSTS = ("223.5.5.5", "8.8.8.8", "1.1.1.1")
_raw_hosts = os.environ.get("DEWY_CHECK_HOSTS", "").strip()
# 同时兼容逗号与空白分隔（与 scripts/network_watchdog.sh 保持一致）
CHECK_HOSTS = tuple(h for h in re.split(r"[\s,]+", _raw_hosts) if h) if _raw_hosts else _DEFAULT_CHECK_HOSTS
_device_model_cache = None


def get_device_model():
    """读取本机设备型号（树莓派 /proc/device-tree/model），跨平台自动回退。"""
    global _device_model_cache
    if _device_model_cache is not None:
        return _device_model_cache
    for model_path in ("/proc/device-tree/model", "/sys/firmware/devicetree/base/model"):
        try:
            with open(model_path, "r", encoding="utf-8", errors="ignore") as f:
                text = f.read().replace("\x00", "").strip()
            if text:
                _device_model_cache = text
                return _device_model_cache
        except OSError:
            continue
    sys_name = platform.system() or "Unknown"
    machine = platform.machine() or ""
    _device_model_cache = f"{sys_name} ({machine})".strip() if machine else sys_name
    return _device_model_cache


def _carrier_is_up():
    """本机是否有物理网卡已连上链路。/sys 不存在（非 Linux）时返回 False。"""
    if NET_INTERFACE:
        candidates = [f"/sys/class/net/{NET_INTERFACE}/carrier"]
    else:
        # Linux 上 lo/docker0/tailscale0 等虚接口也会暴露 carrier=1；
        # 必须排除 lo 并要求存在 sysfs device 符号链接（物理网卡特征，如树莓派 SDIO wlan0 / eth0），
        # 否则默认自动探测会恒返回 True，导致 UPS 省电模式永远无法进入或立刻误退出。
        candidates = [
            path for path in sorted(glob.glob("/sys/class/net/*/carrier"))
            if os.path.basename(os.path.dirname(path)) != "lo"
            and os.path.exists(os.path.join(os.path.dirname(path), "device"))
        ]

    for path in candidates:
        try:
            with open(path, "r") as f:
                if f.read().strip() == "1":
                    return True
        except OSError:
            continue
    return False


def is_wifi_connected():
    """有网可用即为真。链路层查不出结果时退回实际拨测。"""
    if _carrier_is_up():
        return True
    for host in CHECK_HOSTS:
        try:
            with socket.create_connection((host, 53), timeout=2):
                return True
        except OSError:
            continue
    return False


def _read_cpu_temp():
    """CPU 温度（℃），读不到返回 0.0。

    thermal_zone0 在树莓派上是 CPU，但在别的板子/主机上未必——
    某些平台上 zone0 是电池或无线模块。故遍历所有热区取最高值，
    宁可报一个偏高的机内温度，也好过报一个明显不对的数。
    """
    temps = []
    for path in sorted(glob.glob("/sys/class/thermal/thermal_zone*/temp")):
        try:
            with open(path, "r") as f:
                value = int(f.read().strip()) / 1000.0
        except (OSError, ValueError):
            continue
        # 明显不是摄氏温度的读数（有些热区未启用时报 0 或极大值）直接跳过
        if 0 < value < 150:
            temps.append(value)

    if not temps:
        logger.debug("读取 CPU 温度失败：没有可用的 thermal zone")
        return 0.0
    return max(temps)


def _read_ram_used_pct():
    """内存占用百分比，读不到返回 0.0。

    按字段名解析而非按行号：/proc/meminfo 的字段顺序随内核版本变动过，
    固定下标在别的发行版上会读到完全不相干的值。
    """
    try:
        fields = {}
        with open("/proc/meminfo", "r") as f:
            for line in f:
                name, _, rest = line.partition(":")
                if name in ("MemTotal", "MemAvailable"):
                    fields[name] = int(rest.split()[0])
                    if len(fields) == 2:
                        break
        total, available = fields["MemTotal"], fields["MemAvailable"]
        return round(((total - available) / total) * 100, 1)
    except (OSError, ValueError, KeyError, IndexError, ZeroDivisionError) as e:
        logger.debug("读取内存占用失败: %s", e)
        return 0.0


def _disk_stat_path():
    """优先统计 DATA_DIR 所在挂载点（支持 DEWY_DATA_DIR 指向外置 U 盘），不可访问时回退 /。"""
    if DATA_DIR and os.path.exists(DATA_DIR):
        return DATA_DIR
    return "/"


def get_system_stats():
    """读不到的项返回 0.0——前端显示 0 即代表该项不可用。

    每 30 秒被 /api/monitor 调用一次，故失败只记 debug，避免刷屏。
    """
    cpu_temp = _read_cpu_temp()
    ram_used_pct = _read_ram_used_pct()
    try:
        stat = os.statvfs(_disk_stat_path())
        disk_used_pct = round((((stat.f_blocks - stat.f_bavail) * stat.f_frsize) / (stat.f_blocks * stat.f_frsize)) * 100, 1)
    except (OSError, ZeroDivisionError) as e:
        logger.debug("读取磁盘占用失败: %s", e)
        disk_used_pct = 0.0
    return {"cpu_temperature": round(cpu_temp, 1), "ram_usage_percent": ram_used_pct, "disk_usage_percent": disk_used_pct}


def get_free_disk_gb():
    """返回数据目录所在分区的剩余可用空间（GB）。"""
    try:
        stat = os.statvfs(_disk_stat_path())
        return (stat.f_bavail * stat.f_frsize) / (1024 ** 3)
    except OSError as e:
        # 返回极大值，宁可不清理也不要误删照片
        logger.warning("读取磁盘剩余空间失败，本次跳过照片清理: %s", e)
        return 999.0
