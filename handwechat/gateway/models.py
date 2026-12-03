# -*- coding: utf-8 -*-
"""网关内部数据模型：消息、置顶状态、应用决策。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import time
import uuid

from handwechat.gateway.protocol import Decision


class OfferTimeout(Exception):
    """应用在超时时间内没有返回 decision。"""


class OfferUnavailable(Exception):
    """应用不在线或连接已断开，本条消息无法询问它。"""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _as_confidence(value) -> float:
    """0.0 是合法的低置信度，不能当成缺失值。"""

    if value is None:
        return 1.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 1.0


@dataclass(frozen=True)
class IncomingMessage:
    """上游推送的一条微信消息，dispatch_id 由网关分配。"""

    id: str
    cursor: int
    sender: str
    content: str
    received_at: str
    is_latest: bool
    confidence: float
    dispatch_id: str
    type: str = "text"
    extra: dict = field(default_factory=dict)
    replay_of: str = ""

    @classmethod
    def from_upstream(cls, item: dict) -> "IncomingMessage":
        extra = item.get("extra")
        return cls(
            id=str(item.get("id") or ""),
            cursor=int(item.get("cursor") or 0),
            sender=str(item.get("sender") or ""),
            content=str(item.get("content") or ""),
            received_at=str(item.get("received_at") or now_iso()),
            is_latest=bool(item.get("is_latest", False)),
            confidence=_as_confidence(item.get("confidence")),
            dispatch_id=uuid.uuid4().hex,
            type=str(item.get("type") or "text"),
            extra=dict(extra) if isinstance(extra, dict) else {},
        )

    def to_payload(self) -> dict:
        return {
            "id": self.id,
            "cursor": self.cursor,
            "sender": self.sender,
            "content": self.content,
            "received_at": self.received_at,
            "type": self.type,
            "is_latest": self.is_latest,
            "confidence": self.confidence,
            "extra": dict(self.extra),
        }


@dataclass(frozen=True)
class BotReply:
    """一次 bot_reply 广播的完整内容，只在最终发送成功后发布。"""

    reply_id: str
    chat_title: str
    chat_type: str | None
    text: str
    images: tuple[dict, ...]
    item_id: str
    item_app: str
    sent_at: str
    completed_at: str
    task_id: str
    status: str
    part_index: int
    part_count: int
    app_id: str
    dispatch_id: str
    offer_id: str
    request_id: str

    def to_payload(self) -> dict:
        return {
            "type": "bot_reply",
            "reply_id": self.reply_id,
            "chat": {"title": self.chat_title, "type": self.chat_type},
            "reply": {
                "role": "bot",
                "text": self.text,
                "images": [dict(image) for image in self.images],
                "item_id": self.item_id,
                "item_app": self.item_app,
                "sent_at": self.sent_at,
                "completed_at": self.completed_at,
                "task_id": self.task_id,
                "status": self.status,
                "part_index": self.part_index,
                "part_count": self.part_count,
            },
            "source": {
                "app_id": self.app_id,
                "dispatch_id": self.dispatch_id,
                "offer_id": self.offer_id,
                "request_id": self.request_id,
            },
        }


class ReplyIdGenerator:
    """网关进程内单调唯一标识：启动毫秒戳 + 自增游标。"""

    def __init__(self, epoch_ms: int | None = None) -> None:
        self._epoch = (
            int(time.time() * 1000) if epoch_ms is None else int(epoch_ms)
        )
        self._counter = 0

    def next(self) -> str:
        self._counter += 1
        return f"{self._epoch}-{self._counter}"


@dataclass
class PinState:
    """临时置顶：某个应用在一段时间内拥有最高优先级。"""

    app_id: str
    state: str | None
    hold_seconds: float
    expires_mono: float
    chat_title: str = ""

    def remaining(self, now: float | None = None) -> float:
        return max(0.0, self.expires_mono - (time.monotonic() if now is None else now))

    def to_payload(self, now: float | None = None) -> dict:
        expires_at = datetime.now(timezone.utc).astimezone() + timedelta(
            seconds=self.remaining(now)
        )
        return {
            "app_id": self.app_id,
            "state": self.state,
            "expires_at": expires_at.isoformat(timespec="seconds"),
            "hold_seconds": self.hold_seconds,
            "chat_title": self.chat_title,
        }


@dataclass
class DispatchOutcome:
    consumed_by: str | None = None
    tried: list[str] = field(default_factory=list)
    timed_out: list[str] = field(default_factory=list)
    rewritten_by: list[str] = field(default_factory=list)
    elapsed_ms: float = 0.0
