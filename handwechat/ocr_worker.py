# -*- coding: utf-8 -*-
"""OCR 引擎子进程入口：加载 PaddleOCR 并通过管道处理识别请求。"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import sys
import traceback


class _ProcessMemoryCounters(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def _rss_mb() -> float:
    """当前进程工作集大小，供父进程记录 OCR 子进程的内存水位。"""

    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        psapi = ctypes.windll.psapi
        psapi.GetProcessMemoryInfo.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_ProcessMemoryCounters),
            wintypes.DWORD,
        ]
        counters = _ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(_ProcessMemoryCounters)
        psapi.GetProcessMemoryInfo(
            kernel32.GetCurrentProcess(),
            ctypes.byref(counters),
            counters.cb,
        )
        return counters.WorkingSetSize / 1048576.0
    except Exception:
        return 0.0


def _silence_native_noise() -> None:
    """Paddle 的加载告警直接写 stdout/stderr，子进程里全部丢弃。"""

    devnull = open(os.devnull, "w", encoding="utf-8")
    sys.stdout = devnull
    sys.stderr = devnull


def worker_main(conn) -> None:
    """处理父进程的识别请求，直到管道关闭或收到停止信号。"""

    _silence_native_noise()
    try:
        from PIL import Image

        from handwechat.ocr_channel import PaddleLayoutReader
    except Exception:
        conn.send(("fatal", traceback.format_exc()))
        return

    reader = PaddleLayoutReader()
    try:
        reader.preload()
    except Exception as exc:
        conn.send(("fatal", f"{type(exc).__name__}: {exc}"))
        conn.close()
        return

    conn.send(("ready",))
    try:
        while True:
            try:
                if not conn.poll(1.0):
                    continue
                request = conn.recv()
            except (EOFError, OSError):
                return
            if request is None:
                return
            seq, width, height, rgb = request
            try:
                image = Image.frombytes("RGB", (width, height), rgb)
                lines = reader.recognize_lines(image)
                conn.send((seq, "ok", lines, _rss_mb()))
            except Exception as exc:
                conn.send((seq, "error", f"{type(exc).__name__}: {exc}", _rss_mb()))
    finally:
        try:
            conn.close()
        except OSError:
            pass
