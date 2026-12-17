"""Fail-soft glibc native heap trimming for long-lived hosted processes."""
from __future__ import annotations

import ctypes
import sys
from threading import Lock
import time

_TRIM_LOCK = Lock()
_EXEC_LOCK = Lock()
_LAST_TRIM_MONOTONIC: float | None = None
_DEFAULT_MIN_INTERVAL_SECONDS = 30.0
_LIBC_INITIALIZED = False
_MALLOC_TRIM = None


def _resolve_malloc_trim():
    global _LIBC_INITIALIZED, _MALLOC_TRIM
    if _LIBC_INITIALIZED:
        return _MALLOC_TRIM
    _LIBC_INITIALIZED = True
    if sys.platform != "linux":
        return None
    try:
        libc = ctypes.CDLL("libc.so.6")
        fn = libc.malloc_trim
        fn.argtypes = [ctypes.c_size_t]
        fn.restype = ctypes.c_int
        _MALLOC_TRIM = fn
    except (OSError, AttributeError):
        _MALLOC_TRIM = None
    return _MALLOC_TRIM


def trim_native_heap(
    *,
    force: bool = False,
    min_interval_seconds: float = _DEFAULT_MIN_INTERVAL_SECONDS,
) -> bool:
    """Return free glibc heap pages to the OS, throttled unless forced.

    Returns True when glibc reported releasing memory, False otherwise.
    Always fail-soft and a safe no-op on platforms without glibc malloc_trim.
    """
    global _LAST_TRIM_MONOTONIC
    now = time.monotonic()
    with _TRIM_LOCK:
        fn = _resolve_malloc_trim()
        if fn is None:
            return False
        if (
            not force
            and _LAST_TRIM_MONOTONIC is not None
            and (now - _LAST_TRIM_MONOTONIC) < min_interval_seconds
        ):
            return False
        if not force and not _EXEC_LOCK.acquire(blocking=False):
            return False
        _LAST_TRIM_MONOTONIC = now
    if force:
        with _EXEC_LOCK:
            try:
                return bool(fn(0))
            except Exception:
                return False
    try:
        return bool(fn(0))
    except Exception:
        return False
    finally:
        _EXEC_LOCK.release()
