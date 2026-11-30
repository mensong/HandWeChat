# -*- coding: utf-8 -*-
"""Pure OCR WeChat channel with decoupled capture and parse queues."""

from __future__ import annotations

import atexit
from collections import Counter, deque
import ctypes
from ctypes import wintypes
import hashlib
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import logging
import multiprocessing
from pathlib import Path
import queue
import re
import struct
import threading
import time
from typing import Callable, Optional, Sequence

import numpy as np
from PIL import Image, ImageGrab

from handwechat.errors import HWError, OcrBindError
from handwechat.mentions import split_mentions
from handwechat.models import (
    BaseMessage,
    MessageAttr,
    MessageType,
    SystemMessage,
    TextMessage,
    TimeMessage,
)
from handwechat.ocr_calibration import OcrPalette
from handwechat.ocr_win import _offline_model_args
from handwechat.paths import ocr_models_dir
from handwechat.rate_limit import TokenBucketRateLimiter
from handwechat.sending import SendPayload


SendCompletedCallback = Callable[[str, str, bool, str], None]
SendStartedCallback = Callable[[str, str], None]
MessageCallback = Callable[[BaseMessage], None]
ErrorCallback = Callable[[str, Exception], None]

logger = logging.getLogger("handwechat.ocr")

_MENTION_PICKER_DELAY = 0.3
_MENTION_FILTER_DELAY = 0.5
_MENTION_SELECT_DELAY = 0.2
_IMAGE_PREVIEW_DELAY = 1.0
# 首帧要等 OCR 子进程启动、加载模型并完成一次推理，留足余量。
_FIRST_FRAME_TIMEOUT = 30.0
# OCR 子进程：出错即杀掉重建；重启期间当前帧直接丢弃，不阻塞采集。
_OCR_WORKER_READY_TIMEOUT = 90.0
_OCR_WORKER_REQUEST_TIMEOUT = 30.0
_OCR_WORKER_BACKOFF = (2.0, 5.0, 15.0, 30.0, 60.0)
# 发送结束后等 UI 稳定（浮层收起、气泡动画）再恢复截图。
_SEND_SETTLE_DELAY = 0.5
# Windows 会拒绝后台进程抢前台，单次 SetForegroundWindow 经常失败；
# 多试几次并用 AttachThreadInput 兜底，失败时整体重试一次发送。
_FOCUS_ATTEMPTS = 3
_FOCUS_DELAY = 0.15
_SEND_FOCUS_RETRY_DELAY = 0.6
# 点击输入框后留一点时间让窗口完成激活，再做前台校验。
_CLICK_ACTIVATE_DELAY = 0.1

# 中文引号成对出现；端到端识别偶尔会漏掉末尾引号，用只识别路径复核。
_QUOTE_PAIRS = (("“", "”"), ("「", "」"))
_QUOTE_RETRY_PAD = 4
_QUOTE_RETRY_MIN_SCORE = 0.5

# 小字号的短文本（数字、单字）检测框常常偏松，rec 会给出 ">"、"1" 这类误识，
# 且不一定低分；短文本分数不够高就按墨迹紧裁后再识别一次，取更有把握的结果。
_RETRY_SCORE = 0.97
_RETRY_ACCEPT_SCORE = 0.9
_RETRY_MAX_CHARS = 3
_INK_DELTA = 40

# 手工标定得到的三种底色。背景色是主题常量，运行期只做颜色匹配。
_PALETTE_TOL = 6
_BG_PAGE = "page"
_BG_FRIEND = "friend"
_BG_SELF = "self"
_BG_OTHER = "other"

# 气泡内同一视觉行被空档切成多段时，按间隙宽度估算空格个数，最多补 20 个。
_HGAP_MAX_SPACES = 20

# 取文字框上下左右各偏移若干像素的点判底色：框内是文字，框外仍是气泡/页面背景。
_BG_PROBE_OFFSET = 2
_BG_PROBE_RADIUS = 1
_BG_PROBE_MIN_VOTES = 3


def configure_ocr_logging(log_path: str | Path) -> None:
    """Attach the UTF-8 file handler used for OCR diagnostics."""

    target = Path(log_path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for handler in logger.handlers:
        if isinstance(handler, logging.FileHandler) and getattr(
            handler, "baseFilename", None
        ) == str(target):
            return
    handler = logging.FileHandler(target, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    logger.addHandler(handler)


class OcrEngineUnavailableError(HWError):
    """Raised when the bundled offline OCR models cannot be initialized."""


class OcrPaletteMissingError(HWError):
    """Raised when listening starts before the background palette is calibrated."""


class WeChatFocusError(RuntimeError):
    """微信窗口在发送前没能拿到前台焦点。"""


@dataclass(frozen=True)
class OcrLine:
    text: str
    x0: int
    y0: int
    x1: int
    y1: int
    score: float
    bg: str = ""
    bg_color: Optional[tuple[int, int, int]] = None

    @property
    def center_x(self) -> float:
        return (self.x0 + self.x1) / 2.0

    @property
    def center_y(self) -> float:
        return (self.y0 + self.y1) / 2.0

    @property
    def height(self) -> int:
        return max(1, self.y1 - self.y0)


@dataclass(frozen=True)
class OcrMessage:
    attr: str
    text: str
    sender: str
    score: float = 0.0


@dataclass(frozen=True)
class CapturedFrame:
    hwnd: int
    left: int
    top: int
    right: int
    bottom: int
    captured_at: float
    image: Image.Image
    signature: str

    @property
    def size(self) -> tuple[int, int]:
        return self.image.size


@dataclass(frozen=True)
class ParsedFrame:
    chat_title: str
    messages: tuple[OcrMessage, ...]
    captured_at: float
    ocr_ms: float = 0.0
    bubbles: int = 0
    clipped: int = 0
    palette_stale: bool = False


@dataclass(frozen=True)
class _ParseStats:
    bubbles: int = 0
    clipped: int = 0
    stale: bool = False
    legacy: bool = False


@dataclass
class _Bubble:
    lines: list[OcrLine]
    bg: str
    color: tuple[int, int, int]
    y0: int
    y1: int
    x0: int
    x1: int

    @classmethod
    def start(cls, line: OcrLine) -> "_Bubble":
        return cls(
            lines=[line],
            bg=line.bg,
            color=line.bg_color or (0, 0, 0),
            y0=line.y0,
            y1=line.y1,
            x0=line.x0,
            x1=line.x1,
        )

    def append(self, line: OcrLine) -> None:
        self.lines.append(line)
        self.y0 = min(self.y0, line.y0)
        self.y1 = max(self.y1, line.y1)
        self.x0 = min(self.x0, line.x0)
        self.x1 = max(self.x1, line.x1)

    @property
    def height(self) -> int:
        return max(1, self.y1 - self.y0)


@dataclass
class OcrListenState:
    last_seq: int = 0
    updated_at: str = ""

    def to_dict(self) -> dict:
        return {
            "last_seq": self.last_seq,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "OcrListenState":
        return cls(
            last_seq=int(data.get("last_seq") or 0),
            updated_at=str(data.get("updated_at") or ""),
        )


def _now_text() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _log_record(**fields) -> str:
    return json.dumps(fields, ensure_ascii=False, separators=(",", ":"))


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", "", str(text)).strip().lower()


_UNKNOWN_SENDER = "对方"

_CLOCK = r"\d{1,2}:\d{2}(?::\d{2})?"
_DATE = r"(?:\d{4}[-/\.年]\d{1,2}[-/\.月]\d{1,2}日?|\d{1,2}[-/\.月]\d{1,2}日?)"
_REL_DAY = r"(?:今天|昨天|前天|星期[一二三四五六日天]|周[一二三四五六日天])"
_PERIOD = r"(?:上午|下午|凌晨|晚上|中午|早上|傍晚)?"
_TIMESTAMP_PATTERN = re.compile(
    rf"(?:{_DATE}|{_REL_DAY})?{_PERIOD}{_CLOCK}|{_DATE}|{_REL_DAY}"
)


def _message_signature(message: OcrMessage) -> str:
    """Identity used to tell "the message changed" apart from "same message".

    The sender is always part of it: two people saying the same thing in a
    group must stay distinguishable.
    """

    return "\x1f".join(
        (
            message.attr,
            _normalize_text(message.sender),
            _normalize_text(message.text),
        )
    )


def _find_tail_alignment(
    previous: Sequence[str], current: Sequence[str]
) -> Optional[tuple[int, int]]:
    """Longest block ending `previous` that also occurs contiguously in `current`.

    Returns the (start, length) of the block's last occurrence. Preferring the
    last occurrence keeps an unchanged screen from being reported again just
    because a later frame changed a pixel.
    """

    for length in range(min(len(previous), len(current)), 0, -1):
        needle = tuple(previous[-length:])
        for start in range(len(current) - length, -1, -1):
            if tuple(current[start : start + length]) == needle:
                return start, length
    return None


def _select_pending(
    previous: Sequence[str],
    messages: Sequence[OcrMessage],
    last_emitted: str,
) -> tuple[tuple[OcrMessage, ...], str, bool, int]:
    """Return the messages past the previous frame's tail.

    The anchor is the full signature list of the previous frame, self/bot
    replies included, aligned as the longest contiguous tail block found in
    this frame. Self messages only take part in that alignment; they are never
    selected for emission.
    """

    current = tuple(_message_signature(message) for message in messages)
    match = _find_tail_alignment(previous, current)
    if match is not None:
        start, length = match
        pending = tuple(
            message
            for message in messages[start + length :]
            if message.attr != MessageAttr.SELF
        )
        if pending:
            return pending, "aligned", True, length
        return (), "same", True, length
    # The anchor scrolled out of view or was misread; fall back to the last
    # emitted message, then to the single latest message.
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if (
            message.attr != MessageAttr.SELF
            and _message_signature(message) == last_emitted
        ):
            pending = tuple(
                other
                for other in messages[index + 1 :]
                if other.attr != MessageAttr.SELF
            )
            # Keep the older anchor when nothing was emitted: this frame is the
            # suspect one, so the next frame still aligns against it.
            return pending, "fallback_anchor", bool(pending), 0
    latest = tuple(
        message for message in messages if message.attr != MessageAttr.SELF
    )
    return (latest[-1],), "fallback_latest", True, 0


def _confidence_for(repeats: int) -> float:
    """Linear confidence: first sighting 1.0, then -0.3 per repeat, floor 0.1."""

    return max(0.1, round(1.0 - 0.3 * (repeats - 1), 2))


def _frame_signature(
    image: Image.Image,
    chat_box: tuple[int, int, int, int],
) -> str:
    """Hash only the region that is fed into OCR.

    The hash covers pixels instead of a timestamp or window position, so moving
    the window does not trigger OCR again when the visible content is unchanged.
    The title strip is left out: it is read once per listener start, and its
    member/unread counters change without anything new to recognize.
    """

    digest = hashlib.sha256()
    digest.update(f"{image.mode}:{image.width}x{image.height}".encode("ascii"))
    crop = image.crop(chat_box)
    digest.update(str(crop.size).encode("ascii"))
    digest.update(crop.tobytes())
    return digest.hexdigest()


_shared_paddle_reader: Optional[SubprocessPaddleReader] = None
_shared_paddle_reader_lock = threading.Lock()


def get_paddle_layout_reader() -> SubprocessPaddleReader:
    """Reuse one OCR subprocess across channel restarts."""

    global _shared_paddle_reader
    if _shared_paddle_reader is None:
        with _shared_paddle_reader_lock:
            if _shared_paddle_reader is None:
                _shared_paddle_reader = SubprocessPaddleReader()
    return _shared_paddle_reader


class PaddleLayoutReader:
    """Thread-safe wrapper that preserves OCR coordinates."""

    def __init__(self) -> None:
        self._engine = None
        self._lock = threading.Lock()

    def _initialize(self):
        if self._engine is not None:
            return self._engine
        with self._lock:
            if self._engine is not None:
                return self._engine
            args = _offline_model_args()
            if not args:
                missing = ocr_models_dir()
                raise OcrEngineUnavailableError(
                    f"离线 OCR 模型不完整，请确认 {missing}/det,rec,cls 目录"
                )
            try:
                from paddleocr import PaddleOCR
            except (ImportError, OSError) as exc:
                raise OcrEngineUnavailableError(
                    f"无法加载 PaddleOCR：{type(exc).__name__}: {exc}"
                ) from exc
            self._engine = PaddleOCR(
                use_angle_cls=False,
                lang="ch",
                show_log=False,
                # 默认 960 会把放大后的截图再缩回去，单字消息经常漏检；
                # 放宽检测阈值并保留低分短文本，交给 _retry_short_line 复核。
                det_limit_side_len=1920,
                det_db_box_thresh=0.3,
                drop_score=0.1,
                **args,
            )
            return self._engine

    def preload(self) -> None:
        """在子进程开始接活前完成引擎加载，尽早暴露模型缺失等问题。"""

        self._initialize()

    def recognize_lines(self, image: Image.Image) -> list[OcrLine]:
        engine = self._initialize()
        rgb = image.convert("RGB")
        scale = _ocr_upscale_factor(rgb.size)
        if scale > 1.0:
            rgb = rgb.resize(
                (max(1, round(rgb.width * scale)), max(1, round(rgb.height * scale))),
                Image.Resampling.LANCZOS,
            )
        bgr = np.asarray(rgb)[:, :, ::-1]
        with self._lock:
            pages = engine.ocr(bgr, cls=False)

        lines: list[OcrLine] = []
        for page in pages or []:
            for item in page or []:
                try:
                    box, (text, score) = item
                    if not text or not str(text).strip():
                        continue
                    text = str(text).strip()
                    score = float(score)
                    # 低分短文本二次识别
                    if score < _RETRY_SCORE and len(text) <= _RETRY_MAX_CHARS:
                        text, score = self._retry_short_line(
                            engine, rgb, box, text, score
                        )
                    # 中文引号不平衡时，用只识别路径复核末尾引号。
                    if _quote_imbalance(text) > 0:
                        text, score = self._retry_quote_line(
                            engine, rgb, box, text, score
                        )
                    xs = [int(point[0] / scale) for point in box]
                    ys = [int(point[1] / scale) for point in box]
                    lines.append(
                        OcrLine(
                            text=text,
                            x0=min(xs),
                            y0=min(ys),
                            x1=max(xs),
                            y1=max(ys),
                            score=score,
                        )
                    )
                except (TypeError, ValueError, IndexError):
                    continue
        return sorted(lines, key=lambda line: (line.y0, line.x0))

    def _retry_short_line(
        self,
        engine,
        image: Image.Image,
        box,
        text: str,
        score: float,
    ) -> tuple[str, float]:
        """低置信度短文本再识别一次：把检测框收紧到墨迹范围后只做 rec。

        单个数字/汉字的位置上，检测框常带大量留白，rec 会把它读成 ">" 这类符号；
        收紧到墨迹后同一模型能给出正确结果，因此重识别更有把握时采用它。
        """

        try:
            crop = _crop_detect_box(image, box)
            if crop is None:
                return text, score
            tightened = _tighten_crop(crop)
            if tightened is None:
                return text, score
            bgr = np.asarray(tightened)[:, :, ::-1]
            with self._lock:
                result = engine.ocr(bgr, det=False)
            retried = _first_rec_result(result)
            if retried is None:
                return text, score
            retry_text, retry_score = retried
            # 只有重识别更有把握时才替换，避免两个低分结果来回换。
            if (
                retry_text.strip()
                and retry_score >= _RETRY_ACCEPT_SCORE
                and retry_score > score
            ):
                return retry_text.strip(), retry_score
        except Exception:
            return text, score
        return text, score

    def _retry_quote_line(
        self,
        engine,
        image: Image.Image,
        box,
        text: str,
        score: float,
    ) -> tuple[str, float]:
        """Re-recognize an unbalanced-quote line with a slightly padded crop.

        End-to-end detection sometimes drops the trailing quote even with a high
        score; rec-only on the padded crop usually keeps it.
        """

        try:
            crop = _crop_detect_box(image, box, pad=_QUOTE_RETRY_PAD)
            if crop is None:
                return text, score
            bgr = np.asarray(crop)[:, :, ::-1]
            with self._lock:
                result = engine.ocr(bgr, det=False)
            retried = _first_rec_result(result)
            if retried is None:
                return text, score
            retry_text, retry_score = retried
            retry_text = retry_text.strip()
            if (
                retry_text
                and retry_score >= _QUOTE_RETRY_MIN_SCORE
                and _quote_imbalance(retry_text) < _quote_imbalance(text)
            ):
                return retry_text, retry_score
        except Exception:
            return text, score
        return text, score


class OcrWorkerError(HWError):
    """OCR 子进程失败；调用方记录状态后丢弃当前帧。"""


class OcrWorkerCoolingDownError(OcrWorkerError):
    """子进程重建冷却期内不重复上报，静默丢帧。"""


class SubprocessPaddleReader:
    """把 Paddle 引擎放进独立子进程，出错时杀掉重建。

    Paddle 2.6.2 的 CPU 推理默认启用 oneDNN，rec 输入宽度随文本行宽度变化，
    内存会随不同输入形状无限增长，长时间运行后必然出现
    ``RuntimeError: could not create a primitive``。引擎状态一旦损坏无法在
    进程内恢复（重建也只能回收部分内存），因此只有重启子进程才能自愈。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._process: Optional[multiprocessing.process.BaseProcess] = None
        self._conn = None
        self._seq = 0
        self._failures = 0
        self._next_retry_at = 0.0
        self._last_rss_mb = 0.0
        self._successes_since_log = 0
        atexit.register(self.close)

    def recognize_lines(self, image: Image.Image) -> list[OcrLine]:
        rgb = image.convert("RGB")
        payload = (rgb.width, rgb.height, rgb.tobytes())
        with self._lock:
            # 子进程故障多可通过重建恢复；同一次调用内重试一次，避免首帧因
            # 一次异常直接让监听启动失败。重启期间当前帧丢弃，不阻塞采集。
            for attempt in range(2):
                self._ensure_worker_locked()
                try:
                    lines = self._exchange_locked(payload)
                except (OcrWorkerError, OcrEngineUnavailableError):
                    self._destroy_locked()
                    if attempt == 0:
                        continue
                    self._record_failure_locked()
                    raise
                self._failures = 0
                self._next_retry_at = 0.0
                self._log_progress_locked()
                return lines

    def close(self) -> None:
        try:
            with self._lock:
                self._destroy_locked()
        except Exception:
            pass

    def _ensure_worker_locked(self) -> None:
        if self._process is not None and self._process.is_alive():
            return
        self._destroy_locked()
        remaining = self._next_retry_at - time.monotonic()
        if remaining > 0:
            raise OcrWorkerCoolingDownError(
                f"OCR 子进程重建冷却中，剩余 {remaining:.0f}s"
            )
        self._start_worker_locked()

    def _start_worker_locked(self) -> None:
        from handwechat.ocr_worker import worker_main

        context = multiprocessing.get_context("spawn")
        parent_conn, child_conn = context.Pipe()
        process = context.Process(
            target=worker_main,
            args=(child_conn,),
            daemon=True,
        )
        process.start()
        child_conn.close()
        self._process = process
        self._conn = parent_conn
        try:
            if not parent_conn.poll(_OCR_WORKER_READY_TIMEOUT):
                raise OcrWorkerError("OCR 子进程启动超时")
            message = parent_conn.recv()
        except OSError as exc:
            raise OcrWorkerError(
                f"OCR 子进程启动失败：{type(exc).__name__}"
            ) from exc
        if not message or message[0] != "ready":
            detail = message[1] if message and len(message) > 1 else "未知原因"
            raise OcrEngineUnavailableError(str(detail))

    def _exchange_locked(self, payload: tuple[int, int, bytes]) -> list[OcrLine]:
        self._seq += 1
        seq = self._seq
        assert self._conn is not None
        try:
            self._conn.send((seq, *payload))
        except (OSError, ValueError) as exc:
            raise OcrWorkerError(
                f"OCR 子进程通信失败：{type(exc).__name__}"
            ) from exc
        deadline = time.monotonic() + _OCR_WORKER_REQUEST_TIMEOUT
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise OcrWorkerError(
                    f"OCR 子进程响应超时（{_OCR_WORKER_REQUEST_TIMEOUT:.0f}s）"
                )
            if not self._conn.poll(min(remaining, 1.0)):
                if self._process is not None and not self._process.is_alive():
                    raise OcrWorkerError("OCR 子进程已退出")
                continue
            try:
                message = self._conn.recv()
            except OSError as exc:
                raise OcrWorkerError(
                    f"OCR 子进程通信中断：{type(exc).__name__}"
                ) from exc
            if message and message[0] == seq:
                break
        if len(message) >= 2 and message[1] == "ok":
            self._last_rss_mb = float(message[3]) if len(message) > 3 else 0.0
            return list(message[2] or ())
        detail = message[2] if len(message) > 2 else "未知错误"
        raise OcrWorkerError(str(detail))

    def _record_failure_locked(self) -> None:
        self._failures += 1
        index = min(self._failures - 1, len(_OCR_WORKER_BACKOFF) - 1)
        self._next_retry_at = time.monotonic() + _OCR_WORKER_BACKOFF[index]

    def _log_progress_locked(self) -> None:
        self._successes_since_log += 1
        if self._successes_since_log < 100:
            return
        self._successes_since_log = 0
        logger.info(
            _log_record(event="ocr_worker", rss_mb=round(self._last_rss_mb, 1))
        )

    def _destroy_locked(self) -> None:
        process = self._process
        conn = self._conn
        self._process = None
        self._conn = None
        if conn is not None:
            try:
                conn.send(None)
            except (OSError, ValueError):
                pass
            try:
                conn.close()
            except OSError:
                pass
        if process is not None:
            try:
                if process.is_alive():
                    process.terminate()
                process.join(timeout=5)
            except (OSError, ValueError):
                pass


def _window_info(hwnd: int) -> str:
    """Describe one top-level window for send-failure diagnostics."""

    try:
        if not hwnd:
            return "无窗口"
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.DWORD),
        ]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        length = user32.GetWindowTextLengthW(wintypes.HWND(hwnd))
        title = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(wintypes.HWND(hwnd), title, length + 1)
        class_name = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(wintypes.HWND(hwnd), class_name, len(class_name))
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
        process = ""
        handle = kernel32.OpenProcess(0x1000, False, pid.value)
        if handle:
            path = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(len(path))
            if kernel32.QueryFullProcessImageNameW(
                handle, 0, path, ctypes.byref(size)
            ):
                process = Path(path.value).name
            kernel32.CloseHandle(handle)
        return (
            f"hwnd=0x{int(hwnd):x} 标题={title.value!r} "
            f"类名={class_name.value!r} 进程={process or '?'}"
        )
    except Exception as exc:
        return f"窗口信息读取失败：{type(exc).__name__}: {exc}"


def _foreground_window_info() -> str:
    """Describe the current foreground window for send-failure diagnostics."""

    user32 = ctypes.windll.user32
    user32.GetForegroundWindow.restype = wintypes.HWND
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return "无前台窗口"
    return _window_info(int(hwnd))


def _point_root_window(x: int, y: int) -> int:
    """返回屏幕坐标处最上层窗口的顶层句柄，用来确认点击落点。"""

    user32 = ctypes.windll.user32
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    under = user32.WindowFromPoint(wintypes.POINT(int(x), int(y)))
    if not under:
        return 0
    return int(user32.GetAncestor(under, 2) or 0)  # GA_ROOT


def _find_wechat_window() -> tuple[int, tuple[int, int, int, int]] | None:
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.SetProcessDPIAware()

    result: list[tuple[int, tuple[int, int, int, int]]] = []

    def callback(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        title = buffer.value.strip()
        if title not in {"微信", "WeChat"}:
            return True

        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        process_path_buffer = ctypes.create_unicode_buffer(1024)
        process_handle = kernel32.OpenProcess(
            0x1000, False, pid.value
        )
        process_name = ""
        if process_handle:
            size = wintypes.DWORD(len(process_path_buffer))
            if kernel32.QueryFullProcessImageNameW(
                process_handle, 0, process_path_buffer, ctypes.byref(size)
            ):
                process_name = Path(process_path_buffer.value).name.lower()
            kernel32.CloseHandle(process_handle)
        if process_name != "weixin.exe":
            return True

        rect = wintypes.RECT()
        if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            result.append(
                (
                    int(hwnd),
                    (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)),
                )
            )
        return True

    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows(enum_proc(callback), 0)
    if not result:
        return None
    return result[0]


def _crop_box(
    size: tuple[int, int],
    *,
    left: float,
    top: float,
    right: float = 1.0,
    bottom: float = 1.0,
) -> tuple[int, int, int, int]:
    width, height = size
    x0 = max(0, min(width - 1, int(width * left)))
    y0 = max(0, min(height - 1, int(height * top)))
    x1 = max(x0 + 1, min(width, int(width * right)))
    y1 = max(y0 + 1, min(height, int(height * bottom)))
    return x0, y0, x1, y1


def _ocr_upscale_factor(size: tuple[int, int]) -> float:
    """Small chat crops need a little enlargement for stable recall."""

    width = max(1, int(size[0]))
    if width >= 700:
        return 1.0
    return min(3.0, max(2.0, 700.0 / width))


def _crop_detect_box(
    image: Image.Image, box, pad: int = 2
) -> Optional[Image.Image]:
    """Crop the detected polygon with a few pixels of slack."""

    xs = [float(point[0]) for point in box]
    ys = [float(point[1]) for point in box]
    x0 = max(0, int(min(xs)) - pad)
    y0 = max(0, int(min(ys)) - pad)
    x1 = min(image.width, int(max(xs)) + pad + 1)
    y1 = min(image.height, int(max(ys)) + pad + 1)
    if x1 - x0 < 2 or y1 - y0 < 2:
        return None
    return image.crop((x0, y0, x1, y1))


def _tighten_crop(crop: Image.Image) -> Optional[Image.Image]:
    """Re-crop to the ink bounds so the recognizer sees the glyph alone."""

    gray = crop.convert("L")
    histogram = gray.histogram()
    half = sum(histogram) / 2
    background = 255
    running = 0
    for value, count in enumerate(histogram):
        running += count
        if running >= half:
            background = value
            break
    mask = gray.point(
        lambda value: 255 if abs(value - background) > _INK_DELTA else 0
    )
    bounds = mask.getbbox()
    if bounds is None:
        return None
    left, top, right, bottom = bounds
    left = max(0, left - 2)
    top = max(0, top - 2)
    right = min(crop.width, right + 2)
    bottom = min(crop.height, bottom + 2)
    if right - left < 2 or bottom - top < 2:
        return None
    return crop.crop((left, top, right, bottom))


def _first_rec_result(result) -> Optional[tuple[str, float]]:
    """Pull the first (text, score) pair out of a rec-only result."""

    pending = list(result or [])
    while pending:
        item = pending.pop(0)
        if not isinstance(item, (list, tuple)):
            continue
        if len(item) == 2 and isinstance(item[0], str):
            try:
                return item[0], float(item[1])
            except (TypeError, ValueError):
                continue
        pending[0:0] = list(item)
    return None


def _quote_imbalance(text: str) -> int:
    return sum(
        abs(text.count(left) - text.count(right))
        for left, right in _QUOTE_PAIRS
    )


def _dominant_color(pixels: np.ndarray) -> Optional[tuple[int, int, int]]:
    """Most common color in a region; text ink and antialiasing stay minorities."""

    flat = pixels.reshape(-1, 3)
    if flat.size == 0:
        return None
    if len(flat) > 4000:
        flat = flat[:: max(1, len(flat) // 4000)]
    quantized = ((flat // 4) * 4).astype(np.int32)
    keys = (quantized[:, 0] << 16) | (quantized[:, 1] << 8) | quantized[:, 2]
    values, counts = np.unique(keys, return_counts=True)
    best = values[int(counts.argmax())]
    selected = flat[keys == best]
    return tuple(int(value) for value in np.median(selected, axis=0))


def _color_close(
    color: Optional[tuple[int, int, int]],
    target: Optional[tuple[int, int, int]],
    tolerance: int = _PALETTE_TOL,
) -> bool:
    if color is None or target is None:
        return False
    return all(
        abs(int(color[index]) - int(target[index])) <= tolerance
        for index in range(3)
    )


def _match_palette(
    color: Optional[tuple[int, int, int]], palette: OcrPalette
) -> str:
    if _color_close(color, palette.own):
        return _BG_SELF
    if _color_close(color, palette.friend):
        return _BG_FRIEND
    if _color_close(color, palette.page):
        return _BG_PAGE
    return _BG_OTHER


def _row_overlap_ratio(line: OcrLine, other: OcrLine) -> float:
    overlap = min(line.y1, other.y1) - max(line.y0, other.y0)
    if overlap <= 0:
        return 0.0
    return overlap / max(1, min(line.height, other.height))


def _aligned(previous: OcrLine, line: OcrLine, bg: str) -> bool:
    tolerance = max(16.0, 1.2 * max(previous.height, line.height))
    if bg == _BG_SELF:
        return abs(line.x1 - previous.x1) <= tolerance
    return abs(line.x0 - previous.x0) <= tolerance


def _gap_is_color(
    array: np.ndarray,
    upper: OcrLine,
    lower: OcrLine,
    color: tuple[int, int, int],
) -> Optional[bool]:
    """Whether the space between two lines is filled with the bubble color."""

    gap = lower.y0 - upper.y1
    if gap <= 0:
        return None
    overlap_x0 = max(upper.x0, lower.x0)
    overlap_x1 = min(upper.x1, lower.x1)
    if overlap_x1 - overlap_x0 < 6:
        return None
    inset = max(1, (overlap_x1 - overlap_x0) // 4)
    xs = (overlap_x0 + inset, (overlap_x0 + overlap_x1) // 2, overlap_x1 - inset)
    ys = tuple(
        upper.y1 + max(1, int(gap * fraction)) for fraction in (0.3, 0.5, 0.7)
    )
    hits = 0
    total = 0
    for y in ys:
        if y <= upper.y1 or y >= lower.y0:
            continue
        for x in xs:
            total += 1
            if _color_close(tuple(int(value) for value in array[y, x]), color):
                hits += 1
    if total == 0:
        return None
    if hits == total:
        return True
    if hits == 0:
        return False
    return None


def _hgap_is_color(
    array: np.ndarray,
    left: OcrLine,
    right: OcrLine,
    color: Optional[tuple[int, int, int]],
) -> Optional[bool]:
    """Whether the space between two segments of one visual row is the bubble color."""

    if color is None:
        return None
    gap = right.x0 - left.x1
    if gap <= 0:
        return None
    overlap_y0 = max(left.y0, right.y0)
    overlap_y1 = min(left.y1, right.y1)
    if overlap_y1 - overlap_y0 < 6:
        return None
    inset = max(1, (overlap_y1 - overlap_y0) // 4)
    ys = (overlap_y0 + inset, (overlap_y0 + overlap_y1) // 2, overlap_y1 - inset)
    xs = tuple(
        left.x1 + max(1, int(gap * fraction)) for fraction in (0.3, 0.5, 0.7)
    )
    height, width = array.shape[:2]
    hits = 0
    total = 0
    for x in xs:
        if x <= left.x1 or x >= right.x0 or x < 0 or x >= width:
            continue
        for y in ys:
            if y < 0 or y >= height:
                continue
            total += 1
            if _color_close(tuple(int(value) for value in array[y, x]), color):
                hits += 1
    if total == 0:
        return None
    if hits == total:
        return True
    if hits == 0:
        return False
    return None


def _join_visual_row(previous: OcrLine, line: OcrLine, separator: str) -> OcrLine:
    return replace(
        previous,
        text=previous.text + separator + line.text,
        x0=min(previous.x0, line.x0),
        y0=min(previous.y0, line.y0),
        x1=max(previous.x1, line.x1),
        y1=max(previous.y1, line.y1),
        score=round((previous.score + line.score) / 2, 4),
    )


class OcrSendQueue:
    """Serial queue for OCR send actions."""

    def __init__(
        self,
        sender: Callable[[SendPayload], bool],
        *,
        max_per_minute: int = 20,
        on_send_started: Optional[SendStartedCallback] = None,
        on_send_completed: Optional[SendCompletedCallback] = None,
    ) -> None:
        self._sender = sender
        self._rate_limiter = TokenBucketRateLimiter(max_per_minute)
        self._queue: "queue.Queue[tuple[SendPayload, str] | None]" = queue.Queue()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._on_send_started = on_send_started
        self._on_send_completed = on_send_completed

    def submit(self, payload: SendPayload, *, task_id: str) -> None:
        self._queue.put((payload, task_id))

    @property
    def size(self) -> int:
        return self._queue.qsize()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="handwechat-ocr-send",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        self._queue.put(None)
        thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout)

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                break
            text, task_id = item
            if self._on_send_started:
                try:
                    self._on_send_started(task_id, text.display_text())
                except Exception:
                    pass
            detail = ""
            try:
                self._rate_limiter.wait_one()
                ok = bool(self._sender(text))
            except Exception as exc:
                ok = False
                detail = f"{type(exc).__name__}: {exc}"
            if self._on_send_completed:
                try:
                    self._on_send_completed(
                        task_id, text.display_text(), ok, detail
                    )
                except Exception:
                    pass


class OcrChannel:
    """Current-chat OCR listener and clipboard sender for WeChat 4.x."""

    def __init__(
        self,
        *,
        poll_interval: float = 2.0,
        max_send_per_minute: int = 20,
        state_path: str | Path = "data/ocr_listener_state.json",
        history_size: int = 10,
        input_x_ratio: float = 0.9352678571428571,
        input_y_ratio: float = 0.8842592592592593,
        title_box: tuple[float, float, float, float] = (
            0.34486607142857145,
            0.05246913580246913,
            0.8370535714285714,
            0.11265432098765432,
        ),
        chat_box: tuple[float, float, float, float] = (
            0.41183035714285715,
            0.19135802469135801,
            0.9196428571428571,
            0.7654320987654321,
        ),
        window_size: Optional[tuple[int, int]] = None,
        window_maximized: bool = False,
        palette: Optional[OcrPalette] = None,
        bg_probe_offset: int = _BG_PROBE_OFFSET,
        on_message: Optional[MessageCallback] = None,
        on_error: Optional[ErrorCallback] = None,
        on_send_started: Optional[SendStartedCallback] = None,
        on_send_completed: Optional[SendCompletedCallback] = None,
    ) -> None:
        self.poll_interval = max(0.2, float(poll_interval))
        self.max_send_per_minute = max(1, int(max_send_per_minute))
        self._history_size = max(1, int(history_size))
        self._history: deque[dict] = deque()
        self._last_signature = ""
        self._prev_signatures: tuple[str, ...] = ()
        self._baseline_ready = False
        self.input_x_ratio = min(0.99, max(0.01, float(input_x_ratio)))
        self.input_y_ratio = min(0.99, max(0.01, float(input_y_ratio)))
        self.title_box = title_box
        self.chat_box = chat_box
        self.window_size = self._valid_window_size(window_size)
        self.window_maximized = bool(window_maximized)
        self.palette = palette
        self._palette_stale = False
        self._bg_probe_offset = max(1, int(bg_probe_offset))
        self.state_path = Path(state_path)
        self._reader = get_paddle_layout_reader()
        self._capture_queue: "queue.Queue[CapturedFrame]" = queue.Queue(maxsize=8)
        self._parse_queue: "queue.Queue[ParsedFrame]" = queue.Queue(maxsize=8)
        self._state_lock = threading.RLock()
        self._status_lock = threading.RLock()
        self._stop_event = threading.Event()
        self._capture_thread: Optional[threading.Thread] = None
        self._ocr_thread: Optional[threading.Thread] = None
        self._parse_thread: Optional[threading.Thread] = None
        self._message_callbacks: list[MessageCallback] = []
        self._error_callbacks: list[ErrorCallback] = []
        if on_message:
            self._message_callbacks.append(on_message)
        if on_error:
            self._error_callbacks.append(on_error)

        self._state = OcrListenState()
        self._load_state()
        self._last_error: Optional[str] = None
        self._chat_title = ""
        self._chat_type: Optional[str] = None
        # 会话标题只在一次启动的首帧识别一次，之后不再读标题区。
        self._title_pending = True
        self._first_frame_ready = threading.Event()
        self._first_frame_error = ""
        self._last_frame_signature: Optional[str] = None
        self._last_accepted_signature: Optional[str] = None
        self._ocr_skip_identical_count = 0
        self._running = False
        self._send_lock = threading.RLock()
        self.send_queue = OcrSendQueue(
            self._send_payload,
            max_per_minute=self.max_send_per_minute,
            on_send_started=on_send_started,
            on_send_completed=on_send_completed,
        )

    @property
    def running(self) -> bool:
        return bool(
            self._running
            and self._capture_thread
            and self._capture_thread.is_alive()
            and self._ocr_thread
            and self._ocr_thread.is_alive()
            and self._parse_thread
            and self._parse_thread.is_alive()
        )

    @property
    def last_error(self) -> Optional[str]:
        with self._status_lock:
            return self._last_error

    @property
    def chat_title(self) -> str:
        with self._status_lock:
            return self._chat_title

    @property
    def chat_type(self) -> Optional[str]:
        with self._status_lock:
            return self._chat_type

    @property
    def capture_queue_size(self) -> int:
        return self._capture_queue.qsize()

    @property
    def parse_queue_size(self) -> int:
        return self._parse_queue.qsize()

    @property
    def history_size(self) -> int:
        with self._state_lock:
            return self._history_size

    @history_size.setter
    def history_size(self, value: int) -> None:
        size = max(1, int(value))
        with self._state_lock:
            self._history_size = size
            while len(self._history) > size:
                self._history.popleft()

    def clear_history(self) -> int:
        """Drop the OCR history; returns how many entries were removed."""

        with self._state_lock:
            cleared = len(self._history)
            self._history.clear()
        if cleared:
            logger.info(_log_record(event="history_clear", cleared=cleared))
        return cleared

    def history_snapshot(self) -> dict:
        """Return the last emitted OCR messages with their confidence."""

        with self._state_lock:
            capacity = self._history_size
            entries = [dict(entry) for entry in self._history]

        for index, entry in enumerate(entries):
            entry["is_latest"] = index == len(entries) - 1
            if entry["is_latest"]:
                # 最新一条恒为 1.0，重复度只在它变成旧消息后才体现。
                entry["confidence"] = 1.0
        return {
            "capacity": capacity,
            "size": len(entries),
            "items": entries,
        }

    def status(self) -> dict:
        with self._status_lock:
            last_frame_signature = self._last_frame_signature
            last_accepted_signature = self._last_accepted_signature
            ocr_skip_identical_count = self._ocr_skip_identical_count

        with self._state_lock:
            history_capacity = self._history_size
            history_count = len(self._history)

        return {
            "running": self.running,
            "chat_title": self.chat_title,
            "chat_type": self.chat_type,
            "capture_queue_size": self.capture_queue_size,
            "parse_queue_size": self.parse_queue_size,
            "send_queue_size": self.send_queue.size,
            "poll_interval": self.poll_interval,
            "max_send_per_minute": self.max_send_per_minute,
            "last_frame_signature": last_frame_signature,
            "last_accepted_signature": last_accepted_signature,
            "ocr_skip_identical_count": ocr_skip_identical_count,
            "history_capacity": history_capacity,
            "history_size": history_count,
            "last_error": self.last_error,
            "palette_ready": self.palette is not None,
            "palette_stale": self._palette_stale,
        }

    def set_palette(self, palette: Optional[OcrPalette]) -> None:
        with self._status_lock:
            self.palette = palette
            self._palette_stale = False

    def start(self) -> None:
        if self.running:
            return
        if self.palette is None:
            raise OcrPaletteMissingError(
                "缺少 OCR 底色标定，请先完成「OCR 区域标定」并保存三种底色"
            )

        # The active chat is only known after the first OCR frame, so the
        # baseline is rebuilt from it.
        with self._state_lock:
            self._baseline_ready = False
            self._last_signature = ""
            self._prev_signatures = ()
            self._history.clear()

        with self._status_lock:
            self._chat_title = ""
            self._chat_type = None
            self._title_pending = True
            self._first_frame_error = ""
            # 上次监听的截图签名不能沿用，否则首帧会被当成重复帧跳过、绑定永远等不到。
            self._last_accepted_signature = None
            self._last_frame_signature = None
        self._first_frame_ready.clear()

        self._stop_event.clear()
        self._running = True
        self._capture_thread = threading.Thread(
            target=self._capture_loop,
            name="handwechat-ocr-capture",
            daemon=True,
        )
        self._ocr_thread = threading.Thread(
            target=self._ocr_loop,
            name="handwechat-ocr-engine",
            daemon=True,
        )
        self._parse_thread = threading.Thread(
            target=self._parse_loop,
            name="handwechat-ocr-parser",
            daemon=True,
        )
        self._capture_thread.start()
        self._ocr_thread.start()
        self._parse_thread.start()
        self.send_queue.start()

        # 一次启动绑定一个会话：等首帧给出标题，识别不到就整体回滚。
        if not self._first_frame_ready.wait(_FIRST_FRAME_TIMEOUT):
            self.stop(timeout=4.0)
            raise OcrBindError(
                "启动监听超时：首帧未能完成，无法确定当前会话"
            )
        if self._first_frame_error:
            detail = self._first_frame_error
            self.stop(timeout=4.0)
            raise OcrBindError(detail)
        if self._stop_event.is_set():
            raise OcrBindError("启动监听期间收到停止请求，未绑定会话")

    def stop(self, timeout: float = 4.0) -> None:
        self._stop_event.set()
        self._running = False
        self.send_queue.stop(timeout=timeout)
        for thread in (self._capture_thread, self._ocr_thread, self._parse_thread):
            if thread and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout)
        with self._status_lock:
            self._chat_title = ""
            self._chat_type = None
            self._title_pending = True
        # 释放仍在等首帧的 start()。
        self._first_frame_ready.set()
        self._save_state()

    def send(self, payload: SendPayload, *, task_id: str) -> None:
        self.send_queue.submit(payload, task_id=task_id)

    def _send_payload(self, payload: SendPayload) -> bool:
        """Type the payload into the active chat and send it with Ctrl+Enter."""

        if not payload.text and payload.image_path is None:
            raise ValueError("发送内容不能为空")
        if payload.image_path is not None and not payload.image_path.is_file():
            raise ValueError(f"图片不存在：{payload.image_path}")
        for attempt in range(2):
            with self._send_lock:
                try:
                    hwnd, rect = self._confirm_chat()
                    # 先点击输入框：合成点击属于用户输入，不受前台锁限制，
                    # 是后台进程让微信拿到键盘焦点最可靠的方式。
                    self._click_input(hwnd, rect)
                    self._assert_wechat_foreground(hwnd, "点击输入框后")
                    self._clear_input()
                    for kind, value in split_mentions(payload.text):
                        if kind == "mention_all":
                            self._type_mention_all()
                        elif kind == "mention":
                            self._type_mention(value)
                        else:
                            self._paste_text(value)
                    if payload.image_path is not None:
                        self._paste_image(payload.image_path)
                        time.sleep(_IMAGE_PREVIEW_DELAY)
                    time.sleep(0.15)
                    self._press_send_shortcut()
                    return True
                except WeChatFocusError:
                    # 抢焦点失败时还没有输入任何内容，整体重试一次。
                    if attempt >= 1:
                        raise
                finally:
                    # 无论成功失败都留出 UI 稳定时间，期间截图保持暂停。
                    time.sleep(_SEND_SETTLE_DELAY)
            time.sleep(_SEND_FOCUS_RETRY_DELAY)

    def _capture_loop(self) -> None:
        while not self._stop_event.is_set():
            # 发送期间不抓帧：@ 提及浮层会遮住最新消息，抓到半截会造成误报。
            if not self._send_lock.acquire(blocking=False):
                self._stop_event.wait(self.poll_interval)
                continue
            try:
                self._capture_frame_once()
            finally:
                self._send_lock.release()
            self._stop_event.wait(self.poll_interval)

    def _capture_frame_once(self) -> None:
        try:
            located = _find_wechat_window()
        except Exception as exc:
            self._report_error("OCR 窗口定位", exc)
            self._fail_pending_bind("启动监听失败：无法定位微信主窗口")
            return
        if located is None:
            self._set_status_error("未找到微信主窗口")
            self._fail_pending_bind("启动监听失败：未找到微信主窗口")
            return
        hwnd, (left, top, right, bottom) = located
        try:
            if self._restore_window_size(hwnd):
                located = _find_wechat_window()
                if located is None:
                    self._set_status_error("恢复窗口尺寸后未找到微信主窗口")
                    self._fail_pending_bind("启动监听失败：恢复窗口尺寸后未找到微信主窗口")
                    return
                hwnd, (left, top, right, bottom) = located
        except Exception as exc:
            self._report_error("OCR 恢复窗口尺寸", exc)
        if right <= left or bottom <= top:
            self._set_status_error("微信窗口尺寸无效")
            self._fail_pending_bind("启动监听失败：微信窗口尺寸无效")
            return
        try:
            temporary_topmost = self._bring_window_to_front(hwnd)
            try:
                image = ImageGrab.grab(
                    bbox=(left, top, right, bottom), all_screens=True
                )
            finally:
                if temporary_topmost:
                    self._release_window_front(hwnd)
            width, height = image.size
            chat_box = _crop_box(
                (width, height),
                left=self.chat_box[0],
                top=self.chat_box[1],
                right=self.chat_box[2],
                bottom=self.chat_box[3],
            )
            signature = _frame_signature(image, chat_box)
            self._set_last_frame_signature(signature)
            if signature == self._last_accepted_signature:
                self._increment_ocr_skip_count()
                return
            frame = CapturedFrame(
                hwnd=hwnd,
                left=left,
                top=top,
                right=right,
                bottom=bottom,
                captured_at=time.time(),
                image=image,
                signature=signature,
            )
            # A bounded put intentionally back-pressures capture when OCR is slow.
            while not self._stop_event.is_set():
                try:
                    self._capture_queue.put(frame, timeout=0.5)
                    break
                except queue.Full:
                    continue
        except Exception as exc:
            self._report_error("OCR 截屏", exc)

    def _ocr_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                frame = self._capture_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                if frame.signature == self._last_accepted_signature:
                    self._increment_ocr_skip_count()
                    continue
                parsed = self._read_frame(frame)
                self._mark_signature_accepted(frame.signature)
                self._parse_queue.put(parsed)
            except OcrWorkerCoolingDownError:
                # 首次失败已经记录过状态，冷却期内静默丢帧，等下次重建。
                continue
            except Exception as exc:
                self._report_error("OCR 解析", exc)
                self._fail_pending_bind("启动监听失败：首帧 OCR 解析异常")

    def _parse_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                frame = self._parse_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self._consume_frame(frame)
            except Exception as exc:
                self._report_error("OCR 消息差异计算", exc)

    def _read_frame(self, frame: CapturedFrame) -> ParsedFrame:
        width, height = frame.image.size
        chat_box = _crop_box((width, height), left=self.chat_box[0], top=self.chat_box[1], right=self.chat_box[2], bottom=self.chat_box[3])
        # 会话标题只在启动首帧识别一次；同一次监听内不再读标题区。
        chat_title = ""
        if self._title_pending:
            title_box = _crop_box((width, height), left=self.title_box[0], top=self.title_box[1], right=self.title_box[2], bottom=self.title_box[3])
            title_lines = self._reader.recognize_lines(frame.image.crop(title_box))
            chat_title = self._select_title(title_lines)
        started_at = time.perf_counter()
        chat_image = frame.image.crop(chat_box)
        chat_lines = self._reader.recognize_lines(chat_image)
        ocr_ms = (time.perf_counter() - started_at) * 1000
        messages, stats = self._parse_chat_lines(
            chat_lines,
            width=chat_box[2] - chat_box[0],
            image=chat_image,
            palette=self.palette,
        )
        return ParsedFrame(
            chat_title=chat_title,
            messages=tuple(messages),
            captured_at=frame.captured_at,
            ocr_ms=ocr_ms,
            bubbles=stats.bubbles,
            clipped=stats.clipped,
            palette_stale=stats.stale,
        )

    def _set_last_frame_signature(self, signature: str) -> None:
        with self._status_lock:
            self._last_frame_signature = signature

    def _mark_signature_accepted(self, signature: str) -> None:
        with self._status_lock:
            self._last_accepted_signature = signature

    def _increment_ocr_skip_count(self) -> None:
        with self._status_lock:
            self._ocr_skip_identical_count += 1

    def _fail_pending_bind(self, message: str) -> None:
        """首帧失败时立即结束启动等待；会话只绑定一次，不重试。"""

        with self._status_lock:
            if not self._title_pending:
                return
            self._title_pending = False
            self._first_frame_error = message
        self._first_frame_ready.set()

    def _select_title(self, lines: Sequence[OcrLine]) -> str:
        if not lines:
            return ""
        candidates = [line for line in lines if line.text.strip()]
        if not candidates:
            return ""
        return max(candidates, key=lambda line: len(line.text)).text.strip()

    def _parse_chat_lines(
        self,
        lines: Sequence[OcrLine],
        *,
        width: int,
        image: Image.Image,
        palette: Optional[OcrPalette],
    ) -> tuple[list[OcrMessage], _ParseStats]:
        if palette is None:
            return (
                self._parse_chat_lines_legacy(lines, width=width, is_group=True),
                _ParseStats(legacy=True),
            )

        normalized = self._dedupe_ocr_lines(lines)
        if not normalized:
            return [], _ParseStats()

        array = np.asarray(image.convert("RGB")).astype(np.int16)
        labeled = self._label_lines(array, normalized, palette)
        matched = sum(
            1 for line in labeled if line.bg in (_BG_PAGE, _BG_FRIEND, _BG_SELF)
        )
        stale = len(labeled) >= 3 and matched / len(labeled) < 0.2
        if stale:
            return (
                self._parse_chat_lines_legacy(lines, width=width, is_group=True),
                _ParseStats(stale=stale, legacy=True),
            )

        merged = self._merge_visual_rows(array, labeled)
        bubbles = self._build_bubbles(array, merged)
        clipped = [self._is_top_clipped(array, bubble) for bubble in bubbles]
        visible = [
            bubble
            for bubble, is_clipped in zip(bubbles, clipped)
            if not is_clipped
        ]
        senders = self._assign_senders(bubbles, visible, merged)
        return (
            self._build_messages(visible, senders, merged, width),
            _ParseStats(
                bubbles=len(bubbles),
                clipped=sum(1 for value in clipped if value),
                stale=stale,
            ),
        )

    def _parse_chat_lines_legacy(
        self, lines: Sequence[OcrLine], *, width: int, is_group: bool = False
    ) -> list[OcrMessage]:
        normalized = self._dedupe_ocr_lines(lines)
        if not normalized:
            return []

        nickname_indexes = (
            self._find_group_nicknames(normalized) if is_group else set()
        )
        clusters: list[list[OcrLine]] = []
        nickname_by_cluster: dict[int, str] = {}

        current_cluster: list[OcrLine] = []
        pending_nickname = ""
        for index, line in enumerate(normalized):
            if self._is_timestamp_text(line.text):
                if current_cluster:
                    clusters.append(current_cluster)
                    if pending_nickname:
                        nickname_by_cluster[len(clusters) - 1] = pending_nickname
                    current_cluster = []
                    pending_nickname = ""
                pending_nickname = ""
                continue

            if index in nickname_indexes:
                if current_cluster:
                    clusters.append(current_cluster)
                    if pending_nickname:
                        nickname_by_cluster[len(clusters) - 1] = pending_nickname
                    current_cluster = []
                    pending_nickname = ""
                pending_nickname = re.sub(r"[:：]\s*$", "", line.text).strip()
                continue

            if current_cluster:
                last = current_cluster[-1]
                if self._same_bubble_line(last, line, width):
                    current_cluster.append(line)
                    continue

            if current_cluster:
                clusters.append(current_cluster)
                if pending_nickname:
                    nickname_by_cluster[len(clusters) - 1] = pending_nickname
                pending_nickname = ""
            current_cluster = [line]

        if current_cluster:
            clusters.append(current_cluster)
            if pending_nickname:
                nickname_by_cluster[len(clusters) - 1] = pending_nickname

        messages: list[OcrMessage] = []
        for index, cluster in enumerate(clusters):
            text = "\n".join(line.text for line in cluster).strip()
            if not text:
                continue
            center_ratio = (
                sum(line.center_x for line in cluster) / len(cluster)
            ) / max(1, width)
            attr = (
                MessageAttr.SELF
                if center_ratio >= 0.55
                else MessageAttr.FRIEND
            )
            sender = (
                "我"
                if attr == MessageAttr.SELF
                else nickname_by_cluster.get(index, _UNKNOWN_SENDER)
            )
            score = sum(line.score for line in cluster) / len(cluster)
            messages.append(
                OcrMessage(
                    attr=attr,
                    text=text,
                    sender=sender,
                    score=round(score, 3),
                )
            )
        return messages

    def _label_lines(
        self,
        array: np.ndarray,
        lines: Sequence[OcrLine],
        palette: OcrPalette,
    ) -> list[OcrLine]:
        labeled: list[OcrLine] = []
        for line in lines:
            region = array[
                max(0, line.y0):line.y1,
                max(0, line.x0):line.x1,
            ]
            color = _dominant_color(region)
            bg = self._vote_label(self._probe_edge_labels(array, line, palette))
            if bg is None:
                # 投票不足（越界或平票）时回退到文字框内的众数色。
                bg = _match_palette(color, palette)
            if bg == _BG_PAGE:
                color = palette.page
            elif bg == _BG_FRIEND:
                color = palette.friend
            elif bg == _BG_SELF:
                color = palette.own
            labeled.append(replace(line, bg=bg, bg_color=color))
        return labeled

    def _probe_edge_labels(
        self, array: np.ndarray, line: OcrLine, palette: OcrPalette
    ) -> list[str]:
        """Sample the four points just outside the text box, where only background remains."""

        offset = getattr(self, "_bg_probe_offset", _BG_PROBE_OFFSET)
        center_x = (line.x0 + line.x1) // 2
        center_y = (line.y0 + line.y1) // 2
        points = (
            (center_x, line.y0 - offset),
            (center_x, line.y1 + offset),
            (line.x0 - offset, center_y),
            (line.x1 + offset, center_y),
        )
        height, width = array.shape[:2]
        labels: list[str] = []
        for x, y in points:
            if x < 0 or y < 0 or x >= width or y >= height:
                continue
            radius = _BG_PROBE_RADIUS
            patch = array[
                max(0, y - radius):y + radius + 1,
                max(0, x - radius):x + radius + 1,
            ]
            labels.append(_match_palette(_dominant_color(patch), palette))
        return labels

    @staticmethod
    def _vote_label(labels: Sequence[str]) -> Optional[str]:
        if not labels:
            return None
        label, count = Counter(labels).most_common(1)[0]
        return label if count >= _BG_PROBE_MIN_VOTES else None

    def _merge_visual_rows(
        self, array: np.ndarray, lines: Sequence[OcrLine]
    ) -> list[OcrLine]:
        merged: list[OcrLine] = []
        for line in lines:
            if merged:
                previous = merged[-1]
                if (
                    previous.bg == line.bg
                    and previous.bg != _BG_OTHER
                    and _row_overlap_ratio(previous, line) >= 0.6
                ):
                    gap = line.x0 - previous.x1
                    height = max(previous.height, line.height)
                    if -0.5 * height <= gap <= max(4, 1.5 * height):
                        separator = "" if gap <= 0.8 * height else " "
                        merged[-1] = _join_visual_row(previous, line, separator)
                        continue
                    if (
                        previous.bg in (_BG_FRIEND, _BG_SELF)
                        and gap > max(4, 1.5 * height)
                    ):
                        color = previous.bg_color
                        if color is None and self.palette is not None:
                            color = (
                                self.palette.own
                                if previous.bg == _BG_SELF
                                else self.palette.friend
                            )
                        if _hgap_is_color(array, previous, line, color) is True:
                            spaces = min(
                                _HGAP_MAX_SPACES,
                                max(1, round(gap / max(1.0, 0.5 * height))),
                            )
                            merged[-1] = _join_visual_row(
                                previous, line, " " * spaces
                            )
                            continue
            merged.append(line)
        return merged

    def _build_bubbles(
        self, array: np.ndarray, lines: Sequence[OcrLine]
    ) -> list[_Bubble]:
        bubbles: list[_Bubble] = []
        current: Optional[_Bubble] = None
        for line in lines:
            in_bubble = line.bg in (_BG_FRIEND, _BG_SELF)
            adjusted = line
            if (
                not in_bubble
                and current is not None
                and line.bg_color is not None
                and _color_close(line.bg_color, current.color)
            ):
                in_bubble = True
                adjusted = replace(line, bg=current.bg, bg_color=current.color)
            if not in_bubble:
                current = None
                continue
            if current is not None and self._continues_bubble(
                array, current, adjusted
            ):
                current.append(adjusted)
            else:
                current = _Bubble.start(adjusted)
                bubbles.append(current)
        return bubbles

    def _continues_bubble(
        self, array: np.ndarray, bubble: _Bubble, line: OcrLine
    ) -> bool:
        last = bubble.lines[-1]
        heights = sorted(item.height for item in bubble.lines)
        height = heights[len(heights) // 2]
        gap = line.y0 - bubble.y1
        if gap < -2 or gap > 6 * height:
            return False
        if line.y1 - bubble.y0 > 40 * height:
            return False
        if line.bg != bubble.bg:
            return False
        if gap > 0:
            verdict = _gap_is_color(array, last, line, bubble.color)
            if verdict is not None:
                return verdict
        return _aligned(last, line, bubble.bg)

    def _is_top_clipped(self, array: np.ndarray, bubble: _Bubble) -> bool:
        first = min(bubble.lines, key=lambda item: item.y0)
        if first.y0 <= 1:
            return True
        span = max(1, first.x1 - first.x0)
        xs = [first.x0 + int(span * fraction) for fraction in (0.3, 0.5, 0.7)]
        for y in range(first.y0 - 1, -1, -1):
            for x in xs:
                if not _color_close(
                    tuple(int(value) for value in array[y, x]), bubble.color
                ):
                    return False
        return True

    def _assign_senders(
        self,
        bubbles: Sequence[_Bubble],
        visible: Sequence[_Bubble],
        lines: Sequence[OcrLine],
    ) -> dict[int, str]:
        page_lines = [line for line in lines if line.bg == _BG_PAGE]
        visible_ids = {id(bubble) for bubble in visible}
        senders: dict[int, str] = {}
        previous_bottom = -1
        for bubble in bubbles:
            if bubble.bg == _BG_SELF or id(bubble) not in visible_ids:
                previous_bottom = max(previous_bottom, bubble.y1)
                continue
            heights = sorted(item.height for item in bubble.lines)
            height = heights[len(heights) // 2]
            sender = _UNKNOWN_SENDER
            candidates = [
                line
                for line in page_lines
                if line.y0 > previous_bottom and line.y1 <= bubble.y0
            ]
            candidates.sort(key=lambda item: item.y1, reverse=True)
            for candidate in candidates:
                gap = bubble.y0 - candidate.y1
                if gap > 2.5 * max(candidate.height, height):
                    break
                if self._is_timestamp_text(candidate.text):
                    continue
                if len(candidate.text.strip()) > 20:
                    continue
                offset = candidate.x0 - bubble.x0
                if not -2.0 * height <= offset <= 1.5 * height:
                    continue
                sender = candidate.text.strip()
                break
            senders[id(bubble)] = sender
            previous_bottom = max(previous_bottom, bubble.y1)
        return senders

    def _build_messages(
        self,
        bubbles: Sequence[_Bubble],
        senders: dict[int, str],
        lines: Sequence[OcrLine],
        width: int,
    ) -> list[OcrMessage]:
        entries: list[tuple[int, OcrMessage]] = []
        for bubble in bubbles:
            text = "\n".join(line.text for line in bubble.lines).strip()
            if not text:
                continue
            own = bubble.bg == _BG_SELF
            attr = MessageAttr.SELF if own else MessageAttr.FRIEND
            sender = "我" if own else senders.get(id(bubble), _UNKNOWN_SENDER)
            score = sum(line.score for line in bubble.lines) / len(bubble.lines)
            entries.append(
                (
                    bubble.y0,
                    OcrMessage(
                        attr=attr,
                        text=text,
                        sender=sender,
                        score=round(score, 3),
                    ),
                )
            )

        for line in lines:
            text = line.text.strip()
            if not text:
                continue
            if self._is_timestamp_text(text):
                entries.append(
                    (
                        line.y0,
                        OcrMessage(
                            attr=MessageAttr.TIME,
                            text=text,
                            sender="",
                            score=round(line.score, 3),
                        ),
                    )
                )
            elif line.bg == _BG_PAGE and self._is_system_notice(line, width):
                entries.append(
                    (
                        line.y0,
                        OcrMessage(
                            attr=MessageAttr.SYSTEM,
                            text=text,
                            sender="",
                            score=round(line.score, 3),
                        ),
                    )
                )

        entries.sort(key=lambda item: item[0])
        return [message for _, message in entries]

    @staticmethod
    def _is_system_notice(line: OcrLine, width: int) -> bool:
        """WeChat renders system notices centered; nicknames hug the left edge."""

        centered = abs(line.center_x - width / 2) <= 0.15 * width
        return line.x0 >= 0.08 * width and centered

    def _same_bubble_line(self, previous: OcrLine, line: OcrLine, width: int) -> bool:
        """Whether `line` continues the bubble above it.

        WeChat aligns friend bubbles on their left edge and own bubbles on
        their right edge, so a multi-line message has to be matched on the
        edge that belongs to its side.
        """

        row_gap = line.y0 - previous.y1
        heights = (line.height, previous.height)
        if row_gap < 0 or row_gap > max(24.0, 1.8 * max(heights)):
            return False

        tolerance = max(16.0, 1.2 * max(heights))
        previous_self = self._is_self_line(previous, width)
        if previous_self != self._is_self_line(line, width):
            return False
        if previous_self:
            return abs(line.x1 - previous.x1) <= tolerance
        return abs(line.x0 - previous.x0) <= tolerance

    @staticmethod
    def _is_self_line(line: OcrLine, width: int) -> bool:
        return line.center_x / max(1, width) >= 0.55

    def _dedupe_ocr_lines(self, lines: Sequence[OcrLine]) -> list[OcrLine]:
        """Remove duplicate OCR boxes without touching distinct repeated text."""

        normalized = sorted(lines, key=lambda line: (line.y0, line.x0))
        kept: list[OcrLine] = []
        for line in normalized:
            duplicate = False
            for prior in reversed(kept):
                vertical_distance = abs(line.center_y - prior.center_y)
                if vertical_distance > max(12.0, 1.5 * max(line.height, prior.height)):
                    continue
                if not self._same_ocr_row(line, prior):
                    continue
                if _normalize_text(line.text) != _normalize_text(prior.text):
                    continue
                if self._is_same_text_box(line, prior):
                    duplicate = True
                    break
            if not duplicate:
                kept.append(line)
        return kept

    def _is_same_text_box(self, line: OcrLine, other: OcrLine) -> bool:
        overlap = min(line.x1, other.x1) - max(line.x0, other.x0)
        if overlap <= 0:
            return False
        shorter_width = max(1, min(line.x1 - line.x0, other.x1 - other.x0))
        return overlap / shorter_width >= 0.70

    def _find_group_nicknames(self, lines: Sequence[OcrLine]) -> set[int]:
        """Find nickname rows before clustering so quoted rows are not split."""

        nickname_indexes: set[int] = set()
        previous_content_index: Optional[int] = None
        for index, line in enumerate(lines):
            if not self._is_nickname_text(line.text):
                continue

            for candidate_index in range(index + 1, len(lines)):
                candidate = lines[candidate_index]
                if self._same_ocr_row(line, candidate):
                    break
                if self._is_timestamp_text(candidate.text):
                    continue
                if self._is_nickname_above_bubble(line, candidate):
                    nickname_indexes.add(index)
                break

            if index not in nickname_indexes and previous_content_index is not None:
                previous = lines[previous_content_index]
                if self._is_nickname_after_bubble(line, previous):
                    nickname_indexes.add(index)
            if index not in nickname_indexes and not self._is_timestamp_text(line.text):
                previous_content_index = index
        return nickname_indexes

    def _is_nickname_text(self, text: str) -> bool:
        value = text.strip()
        return bool(value) and len(value) <= 32 and not self._is_timestamp_text(value)

    def _is_timestamp_text(self, text: str) -> bool:
        # 只按形态匹配，不校验时分范围：OCR 会把 12:54 读成 12:64。
        value = re.sub(r"\s+", "", text).replace("：", ":")
        return bool(value) and bool(_TIMESTAMP_PATTERN.fullmatch(value))

    def _is_nickname_above_bubble(
        self, nickname: OcrLine, bubble_line: OcrLine
    ) -> bool:
        vertical_gap = bubble_line.y0 - nickname.y1
        height = max(nickname.height, bubble_line.height)
        if vertical_gap < 0 or vertical_gap > max(36.0, 2.5 * height):
            return False

        left_offset = bubble_line.x0 - nickname.x0
        if left_offset < 0.2 * height or left_offset > 1.5 * height:
            return False
        return nickname.height <= bubble_line.height + 8

    def _is_nickname_after_bubble(
        self, nickname: OcrLine, previous_bubble: OcrLine
    ) -> bool:
        """Treat a left-anchored short row after a bubble as a missing-text sender."""

        height = max(nickname.height, previous_bubble.height)
        vertical_gap = nickname.y0 - previous_bubble.y1
        if vertical_gap < 0 or vertical_gap > max(36.0, 2.5 * height):
            return False
        left_offset = previous_bubble.x0 - nickname.x0
        if left_offset < 0.2 * height or left_offset > 1.5 * height:
            return False
        return nickname.height <= previous_bubble.height + 8

    def _same_ocr_row(self, line: OcrLine, other: OcrLine) -> bool:
        overlap = min(line.y1, other.y1) - max(line.y0, other.y0)
        if overlap <= 0:
            return False
        overlap_ratio = overlap / min(line.height, other.height)
        if overlap_ratio < 0.55:
            return False

        horizontal_gap = max(0, max(line.x0, other.x0) - min(line.x1, other.x1))
        return horizontal_gap <= max(32.0, 2.5 * max(line.height, other.height))

    def _consume_frame(self, frame: ParsedFrame) -> None:
        started_at = time.perf_counter()
        with self._status_lock:
            self._palette_stale = frame.palette_stale
        # The whole frame feeds the diff, self/bot replies included: a reply
        # that lands under the last incoming message must not make that message
        # look new again. Only non-self messages are ever emitted.
        messages = frame.messages
        incoming = tuple(
            message for message in messages if message.attr != MessageAttr.SELF
        )
        if not incoming:
            decision = "empty"
            match_state = "self_only" if messages else "empty"
        else:
            decision = "skip"
            match_state = "same"
        new_count = 0
        confidence = 0.0
        anchor_length = 0
        emitted: list[tuple[int, OcrMessage, float, int, bool]] = []

        with self._status_lock:
            bind_title = self._title_pending
            if bind_title:
                if frame.chat_title:
                    self._chat_title = frame.chat_title
                    self._chat_type = "group"
                    self._first_frame_error = ""
                else:
                    self._first_frame_error = (
                        "启动监听失败：未能从标题栏识别当前会话，请先打开目标会话再重试"
                    )
                self._title_pending = False

        if bind_title:
            self._first_frame_ready.set()

        with self._state_lock:
            previous_anchor_len = len(self._prev_signatures)

            if incoming:
                signatures = tuple(
                    _message_signature(message) for message in messages
                )
                if not self._baseline_ready:
                    # The first frame of every listener start is the baseline.
                    self._baseline_ready = True
                    self._prev_signatures = signatures
                    self._last_signature = _message_signature(incoming[-1])
                    decision = "first"
                    match_state = "baseline"
                    self._state.updated_at = _now_text()
                    self._save_state_locked()
                else:
                    # Everything past the previous frame's tail is new, even
                    # when several messages landed between two captures.
                    (
                        pending,
                        match_state,
                        advance_anchor,
                        anchor_length,
                    ) = _select_pending(
                        self._prev_signatures, messages, self._last_signature
                    )
                    new_count = len(pending)
                    for position, message in enumerate(pending):
                        signature = _message_signature(message)
                        repeats = (
                            sum(
                                1
                                for entry in self._history
                                if entry["signature"] == signature
                            )
                            + 1
                        )
                        confidence = _confidence_for(repeats)
                        self._state.last_seq += 1
                        is_latest = position == len(pending) - 1
                        message_class = TextMessage
                        message_type = MessageType.TEXT
                        if message.attr == MessageAttr.SYSTEM:
                            message_class = SystemMessage
                            message_type = MessageType.SYSTEM
                        elif message.attr == MessageAttr.TIME:
                            message_class = TimeMessage
                            message_type = MessageType.TIME
                        base = message_class(
                            sender=message.sender,
                            content=message.text,
                            attr=message.attr,
                            type=message_type,
                            index=self._state.last_seq,
                            is_latest=is_latest,
                            confidence=confidence,
                        )
                        base.extra["listen_time"] = _now_text()
                        self._history.append(
                            {
                                "signature": signature,
                                "attr": message.attr,
                                "sender": message.sender,
                                "text": message.text,
                                "confidence": confidence,
                            }
                        )
                        while len(self._history) > self._history_size:
                            self._history.popleft()
                        emitted.append(
                            (
                                self._state.last_seq,
                                message,
                                confidence,
                                repeats,
                                is_latest,
                            )
                        )
                        self._emit_message(base)
                    if advance_anchor:
                        self._prev_signatures = signatures
                    if pending:
                        self._last_signature = _message_signature(pending[-1])
                        self._state.updated_at = _now_text()
                        self._save_state_locked()
                        decision = "emit"

            history_count = len(self._history)

        for seq, message, message_confidence, repeats, is_latest in emitted:
            logger.info(
                _log_record(
                    event="emit",
                    seq=seq,
                    attr=message.attr,
                    sender=message.sender,
                    text=message.text,
                    confidence=message_confidence,
                    ocr_score=message.score,
                    repeats=repeats,
                    is_latest=is_latest,
                )
            )
        self._log_frame(
            frame,
            decision=decision,
            confidence=confidence,
            history_count=history_count,
            elapsed_ms=(time.perf_counter() - started_at) * 1000,
            match_state=match_state,
            new_count=new_count,
            friend_count=len(incoming),
            prev_len=previous_anchor_len,
            anchor_len=anchor_length,
        )

    def _log_frame(
        self,
        frame: ParsedFrame,
        *,
        decision: str,
        confidence: float,
        history_count: int,
        elapsed_ms: float,
        match_state: str,
        new_count: int,
        friend_count: int,
        prev_len: int,
        anchor_len: int,
    ) -> None:
        if not logger.isEnabledFor(logging.INFO):
            return
        last = frame.messages[-1] if frame.messages else None
        payload = {
            "event": "frame",
            "parsed": len(frame.messages),
            "last": (
                hashlib.sha256(
                    _message_signature(last).encode("utf-8")
                ).hexdigest()[:8]
                if last is not None
                else ""
            ),
            "last_score": round(last.score, 3) if last is not None else None,
            "decision": decision,
            "match": match_state,
            "new_count": new_count,
            "friends": friend_count,
            "prev_len": prev_len,
            "anchor_len": anchor_len,
            "bubbles": frame.bubbles,
            "clipped": frame.clipped,
            "palette_stale": frame.palette_stale,
            "history_size": history_count,
            "ocr_ms": round(frame.ocr_ms, 1),
            "elapsed_ms": round(elapsed_ms, 1),
            "age_ms": round((time.time() - frame.captured_at) * 1000, 1),
        }
        if decision == "emit":
            payload["confidence"] = confidence
        logger.info(_log_record(**payload))


    def _emit_message(self, message: BaseMessage) -> None:
        for callback in tuple(self._message_callbacks):
            try:
                callback(message)
            except Exception as exc:
                self._report_error("OCR 消息回调", exc)

    def _report_error(self, context: str, exc: Exception) -> None:
        text = f"{context}: {type(exc).__name__}: {exc}"
        logger.warning(_log_record(event="error", context=context, error=text))
        self._set_status_error(text)
        for callback in tuple(self._error_callbacks):
            try:
                callback(context, exc)
            except Exception:
                pass

    def _set_status_error(self, message: str) -> None:
        with self._status_lock:
            self._last_error = message

    def _load_state(self) -> None:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            self._state = OcrListenState.from_dict(data)
        except (OSError, json.JSONDecodeError):
            self._state = OcrListenState()

    def _save_state(self) -> None:
        with self._state_lock:
            self._save_state_locked()

    def _save_state_locked(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(
            json.dumps(self._state.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _confirm_chat(self) -> tuple[int, tuple[int, int, int, int]]:
        """Locate the WeChat window and make a best-effort attempt to focus it."""

        located = _find_wechat_window()
        if located is None:
            raise RuntimeError("未找到微信主窗口")
        hwnd, rect = located
        self._focus_window(hwnd)
        return hwnd, rect

    def _assert_wechat_foreground(self, hwnd: int, stage: str = "") -> None:
        user32 = ctypes.windll.user32
        user32.GetForegroundWindow.restype = wintypes.HWND
        foreground = user32.GetForegroundWindow()
        if int(foreground or 0) != int(hwnd):
            where = f"（{stage}）" if stage else ""
            raise WeChatFocusError(
                "微信窗口未能获得前台焦点，可能桌面正被占用"
                f"{where}（当前前台：{_foreground_window_info()}）"
            )

    def _click_input(self, hwnd: int, rect: tuple[int, int, int, int]) -> None:
        left, top, right, bottom = rect
        width = right - left
        height = bottom - top
        x = int(width * self.input_x_ratio)
        y = int(height * self.input_y_ratio)
        # 临时置顶，确保点击落点是微信而不是挡在前面的窗口。
        raised = self._bring_window_to_front(hwnd)
        try:
            root = _point_root_window(left + x, top + y)
            if root != int(hwnd):
                raise WeChatFocusError(
                    "微信输入框坐标被其他窗口占用，未执行点击"
                    f"（坐标 {left + x},{top + y}，窗口：{_window_info(root)}）"
                )
            self._click_window_point(rect, x, y)
            time.sleep(_CLICK_ACTIVATE_DELAY)
        finally:
            if raised:
                self._release_window_front(hwnd)

    def _clear_input(self) -> None:
        self._press_combo(0x11, 0x41)  # Ctrl+A
        self._tap(0x2E)  # Delete

    def _paste_clipboard(self) -> None:
        self._press_combo(0x11, 0x56)  # Ctrl+V

    def _paste_text(self, text: str) -> None:
        self._set_clipboard_text(text)
        self._paste_clipboard()
        time.sleep(0.1)

    def _paste_image(self, path: Path) -> None:
        self._set_clipboard_files([path])
        self._paste_clipboard()

    def _type_mention(self, name: str) -> None:
        """Trigger the mention picker, filter it by name and select the match."""

        self._type_at_sign()
        time.sleep(_MENTION_PICKER_DELAY)
        self._set_clipboard_text(name)
        self._paste_clipboard()
        time.sleep(_MENTION_FILTER_DELAY)
        self._press_enter()
        time.sleep(_MENTION_SELECT_DELAY)

    def _type_mention_all(self) -> None:
        """Trigger the mention picker and take the first entry (所有人)."""

        self._type_at_sign()
        time.sleep(_MENTION_PICKER_DELAY)
        self._press_enter()
        time.sleep(_MENTION_SELECT_DELAY)

    def _type_at_sign(self) -> None:
        self._press_combo(0x10, 0x32)  # Shift+2

    def _press_send_shortcut(self) -> None:
        self._press_combo(0x11, 0x0D)  # Ctrl+Enter

    def _press_enter(self) -> None:
        self._tap(0x0D)  # Enter

    def _focus_window(self, hwnd: int) -> None:
        """专注微信窗口；后台进程常被前台锁拦住，必要时强制切换。"""

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.restype = wintypes.BOOL
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.IsIconic.restype = wintypes.BOOL
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.ShowWindow.restype = wintypes.BOOL
        user32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.DWORD),
        ]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.AttachThreadInput.argtypes = [
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.BOOL,
        ]
        user32.AttachThreadInput.restype = wintypes.BOOL
        user32.BringWindowToTop.argtypes = [wintypes.HWND]
        user32.BringWindowToTop.restype = wintypes.BOOL
        switch_to_window = getattr(user32, "SwitchToThisWindow", None)
        if switch_to_window is not None:
            switch_to_window.argtypes = [wintypes.HWND, wintypes.BOOL]
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        target = wintypes.HWND(hwnd)

        def _is_foreground() -> bool:
            foreground = user32.GetForegroundWindow()
            return int(foreground or 0) == int(hwnd)

        if user32.IsIconic(target):
            user32.ShowWindow(target, 9)  # SW_RESTORE
            time.sleep(0.12)

        for _attempt in range(_FOCUS_ATTEMPTS):
            user32.SetForegroundWindow(target)
            time.sleep(_FOCUS_DELAY)
            if _is_foreground():
                return
            # 只有前台线程才有权切换前台：临时接管它的输入队列再试一次。
            foreground = user32.GetForegroundWindow()
            if foreground:
                pid = wintypes.DWORD(0)
                foreground_thread = user32.GetWindowThreadProcessId(
                    foreground, ctypes.byref(pid)
                )
                current_thread = kernel32.GetCurrentThreadId()
                attached = False
                if foreground_thread and foreground_thread != current_thread:
                    attached = bool(
                        user32.AttachThreadInput(
                            current_thread, foreground_thread, True
                        )
                    )
                try:
                    user32.BringWindowToTop(target)
                    user32.SetForegroundWindow(target)
                finally:
                    if attached:
                        user32.AttachThreadInput(
                            current_thread, foreground_thread, False
                        )
                time.sleep(_FOCUS_DELAY)
                if _is_foreground():
                    return
            if switch_to_window is not None:
                switch_to_window(target, True)
            time.sleep(_FOCUS_DELAY)
            if _is_foreground():
                return

    def _bring_window_to_front(self, hwnd: int) -> bool:
        """Put WeChat above overlapping windows before reading screen pixels."""

        user32 = ctypes.windll.user32
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            time.sleep(0.08)
        user32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        user32.SetWindowPos.restype = wintypes.BOOL
        if user32.GetWindowLongW(hwnd, -20) & 0x0008:  # WS_EX_TOPMOST
            return False
        return bool(
            user32.SetWindowPos(
                wintypes.HWND(hwnd),
                wintypes.HWND(-1),  # HWND_TOPMOST
                0,
                0,
                0,
                0,
                0x0001 | 0x0002 | 0x0010,
            )
        )

    def _release_window_front(self, hwnd: int) -> None:
        user32 = ctypes.windll.user32
        user32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        user32.SetWindowPos.restype = wintypes.BOOL
        user32.SetWindowPos(
            wintypes.HWND(hwnd),
            wintypes.HWND(-2),  # HWND_NOTOPMOST
            0,
            0,
            0,
            0,
            0x0001 | 0x0002 | 0x0010,
        )

    @staticmethod
    def _valid_window_size(
        value: Optional[tuple[int, int]],
    ) -> Optional[tuple[int, int]]:
        if not value:
            return None
        try:
            width, height = int(value[0]), int(value[1])
        except (TypeError, ValueError, IndexError):
            return None
        if width <= 0 or height <= 0:
            return None
        return width, height

    def _restore_window_size(self, hwnd: int) -> bool:
        """Put WeChat back to its calibrated size before capturing pixels."""

        target = self.window_size
        if target is None:
            return False
        width, height = target
        user32 = ctypes.windll.user32
        if self.window_maximized:
            if user32.IsZoomed(hwnd):
                return False
            user32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE
            time.sleep(0.15)
            logger.info("OCR 窗口已恢复为最大化")
            return True

        changed = False
        if user32.IsZoomed(hwnd) or user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            changed = True
        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return changed
        current_width = int(rect.right - rect.left)
        current_height = int(rect.bottom - rect.top)
        if abs(current_width - width) <= 2 and abs(current_height - height) <= 2:
            return changed
        user32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        user32.SetWindowPos.restype = wintypes.BOOL
        resized = bool(
            user32.SetWindowPos(
                wintypes.HWND(hwnd),
                wintypes.HWND(0),
                0,
                0,
                width,
                height,
                0x0002 | 0x0004 | 0x0010,  # NOMOVE | NOZORDER | NOACTIVATE
            )
        )
        if resized:
            logger.info(
                "OCR 窗口尺寸已恢复：%sx%s -> %sx%s",
                current_width,
                current_height,
                width,
                height,
            )
            time.sleep(0.15)
        return resized or changed

    def _click_window_point(
        self, rect: tuple[int, int, int, int], x: int, y: int
    ) -> None:
        left, top, _right, _bottom = rect
        user32 = ctypes.windll.user32
        user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
        user32.SetCursorPos.restype = wintypes.BOOL
        if not user32.SetCursorPos(left + x, top + y):
            raise RuntimeError(
                f"移动鼠标到输入框失败（坐标 {left + x},{top + y}）"
            )
        time.sleep(0.03)
        user32.mouse_event(0x0002, 0, 0, 0, 0)
        user32.mouse_event(0x0004, 0, 0, 0, 0)

    def _set_clipboard_bytes(self, format_id: int, payload: bytes) -> None:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        GMEM_MOVEABLE = 0x0002
        kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
        kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
        kernel32.GlobalLock.restype = wintypes.LPVOID
        kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        kernel32.GlobalUnlock.restype = wintypes.BOOL
        kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
        kernel32.GlobalFree.restype = wintypes.HGLOBAL
        user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        user32.SetClipboardData.restype = wintypes.HANDLE
        handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(payload))
        if not handle:
            raise OSError("GlobalAlloc failed")
        locked = kernel32.GlobalLock(handle)
        if not locked:
            kernel32.GlobalFree(handle)
            raise OSError("GlobalLock failed")
        try:
            ctypes.memmove(locked, payload, len(payload))
        finally:
            kernel32.GlobalUnlock(handle)

        if not user32.OpenClipboard(None):
            kernel32.GlobalFree(handle)
            raise OSError("OpenClipboard failed")
        try:
            user32.EmptyClipboard()
            if not user32.SetClipboardData(format_id, handle):
                kernel32.GlobalFree(handle)
                raise OSError("SetClipboardData failed")
        finally:
            user32.CloseClipboard()

    def _set_clipboard_text(self, text: str) -> None:
        self._set_clipboard_bytes(13, text.encode("utf-16le") + b"\x00\x00")

    def _set_clipboard_files(self, paths: Sequence[Path]) -> None:
        """Put files on the clipboard as CF_HDROP, like Explorer copy."""

        entries = "".join(f"{Path(path).resolve()}\0" for path in paths) + "\0"
        header = struct.pack("<IiiII", 20, 0, 0, 0, 1)  # DROPFILES, fWide=1
        self._set_clipboard_bytes(15, header + entries.encode("utf-16le"))

    def _press_combo(self, modifier: int, key: int) -> None:
        user32 = ctypes.windll.user32
        user32.keybd_event(modifier, 0, 0, 0)
        user32.keybd_event(key, 0, 0, 0)
        user32.keybd_event(key, 0, 2, 0)
        user32.keybd_event(modifier, 0, 2, 0)

    def _tap(self, key: int) -> None:
        user32 = ctypes.windll.user32
        user32.keybd_event(key, 0, 0, 0)
        user32.keybd_event(key, 0, 2, 0)
