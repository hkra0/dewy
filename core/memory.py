"""轻量级内存归还辅助（零业务依赖，仅使用标准库）。

在树莓派（glibc / 512MB RAM）上，长驻 Python 进程在执行低频大内存操作
（如每日维护、OTA 固件传输）后，glibc malloc arena 往往不会主动把空闲页
归还给内核。按需触发 gc.collect() + malloc_trim(0) 可立刻释放未用堆页。
非 Linux / 非 glibc 平台（如 macOS 开发机、musl）下静默降级为仅 gc.collect()。
"""

import ctypes
import gc
import sys

_libc = None
_libc_checked = False


def _get_libc():
    global _libc, _libc_checked
    if _libc_checked:
        return _libc
    _libc_checked = True
    if sys.platform.startswith("linux"):
        try:
            lib = ctypes.CDLL("libc.so.6")
            if hasattr(lib, "malloc_trim"):
                lib.malloc_trim.argtypes = [ctypes.c_size_t]
                lib.malloc_trim.restype = ctypes.c_int
                _libc = lib
        except OSError:
            _libc = None
    return _libc


def trim_memory():
    """回收循环引用并尝试把 glibc 空闲堆页归还操作系统。"""
    gc.collect()
    libc = _get_libc()
    if libc is not None:
        try:
            libc.malloc_trim(0)
        except Exception:
            pass
