# -*- coding: utf-8 -*-
"""消息轨迹：最近若干条消息经过应用的记录，供管理页下钻。"""

from __future__ import annotations

from collections import deque, OrderedDict
from datetime import datetime

MAX_ITEMS = 1000
MAX_RECENT = 1000
_MAX_CONTENT = 2000
_MAX_PENDING_IDS = 20
_MAX_PENDING_REPLIES = 50


def clip(text: str, limit: int = _MAX_CONTENT) -> str:
    value = str(text or "")
    if len(value) <= limit:
        return value
    return value[:limit] + "…"


class MessageLog:
    """内存环形缓冲；网关重启后清空，不落盘。"""

    def __init__(self, max_items: int = MAX_ITEMS) -> None:
        self._items: deque[dict] = deque(maxlen=max(1, max_items))
        # 应用可能在 consume 决策到达前就主动 send，先按 dispatch_id 暂存。
        self._pending: OrderedDict[str, list[dict]] = OrderedDict()

    def add(self, record: dict) -> None:
        dispatch_id = str(record.get("id") or "")
        pending = self._pending.pop(dispatch_id, None) if dispatch_id else None
        if pending:
            record.setdefault("replies", []).extend(pending)
        self._items.append(record)

    def get(self, trace_id: str) -> dict | None:
        return self._find(str(trace_id or ""))

    def append_reply(self, dispatch_id: str, entry: dict) -> None:
        """给对应消息追加一条实际提交的回复；轨迹尚未写入时暂存。"""

        key = str(dispatch_id or "")
        if not key or not entry:
            return
        record = self._find(key)
        if record is not None:
            record.setdefault("replies", []).append(dict(entry))
            return
        pending = self._pending.get(key)
        if pending is None:
            pending = self._pending[key] = []
        if len(pending) >= _MAX_PENDING_REPLIES:
            pending.pop(0)
        pending.append(dict(entry))
        self._pending.move_to_end(key)
        while len(self._pending) > _MAX_PENDING_IDS:
            self._pending.popitem(last=False)

    def update_reply(self, dispatch_id: str, reply_id: str, **fields) -> None:
        """更新一条回复的状态与完成时间；轨迹已滑出时忽略。"""

        key = str(dispatch_id or "")
        if not key or not reply_id:
            return
        record = self._find(key)
        if record is not None:
            entries = record.get("replies") or []
        else:
            entries = self._pending.get(key) or []
        for entry in reversed(entries):
            if entry.get("reply_id") == reply_id:
                entry.update(fields)
                return

    def _find(self, trace_id: str) -> dict | None:
        for record in reversed(self._items):
            if record.get("id") == trace_id:
                return record
        return None

    def recent(self, limit: int = 50) -> list[dict]:
        size = max(1, min(int(limit), MAX_RECENT))
        return [
            _summary(record) for record in list(self._items)[-size:][::-1]
        ]

    def records(self) -> list[dict]:
        return list(self._items)

    def __len__(self) -> int:
        return len(self._items)


def _summary(record: dict) -> dict:
    reply = record.get("reply") or {}
    replies = record.get("replies") or []
    return {
        "id": record.get("id"),
        "message_id": record.get("message_id"),
        "replay_of": record.get("replay_of") or "",
        "received_at": record.get("received_at"),
        "recorded_at": record.get("recorded_at"),
        "sender": record.get("sender"),
        "chat": record.get("chat"),
        "content": record.get("content"),
        "final_content": record.get("final_content"),
        "consumed_by": record.get("consumed_by"),
        "reason": record.get("reason"),
        "elapsed_ms": record.get("elapsed_ms"),
        "tried": record.get("tried") or [],
        "steps": len(record.get("steps") or []),
        "reply_parts": len(replies) if replies else reply.get("parts", 0),
    }


class SendLog:
    """网关已提交发送的内存环形缓冲；按 reply_id 回写终态。"""

    def __init__(self, max_items: int = MAX_ITEMS) -> None:
        self._items: deque[dict] = deque(maxlen=max(1, max_items))

    def append(self, entry: dict) -> None:
        self._items.append(dict(entry))

    def update(self, reply_id: str, **fields) -> None:
        key = str(reply_id or "")
        if not key:
            return
        for entry in reversed(self._items):
            if entry.get("reply_id") == key:
                entry.update(fields)
                return

    def get(self, reply_id: str) -> dict | None:
        key = str(reply_id or "")
        for entry in reversed(self._items):
            if entry.get("reply_id") == key:
                return entry
        return None

    def records(self) -> list[dict]:
        return list(self._items)

    def __len__(self) -> int:
        return len(self._items)


def _incoming_event(record: dict) -> dict:
    item = _summary(record)
    item["kind"] = "incoming"
    item["event_at"] = record.get("received_at") or record.get("recorded_at") or ""
    return item


def _outgoing_event(entry: dict) -> dict:
    item = _send_summary(entry)
    item["kind"] = "outgoing"
    item["event_at"] = entry.get("sent_at") or ""
    return item


def timeline(
    messages: MessageLog,
    sends: SendLog,
    limit: int = 50,
    direction: str = "all",
) -> list[dict]:
    """按事件时间倒序合并接收轨迹与发送记录。

    发送发生在对应接收之后，因此最新在上的列表里发送行在接收行上方；
    同一秒内显式让发送排在接收前，避免秒级时间戳把两者判成相同。
    """

    size = max(1, min(int(limit), MAX_RECENT))
    events: list[tuple[float, int, int, dict]] = []
    if direction in ("all", "in"):
        for index, record in enumerate(messages.records()):
            item = _incoming_event(record)
            events.append((_epoch(item["event_at"]), 0, index, item))
    if direction in ("all", "out"):
        for index, entry in enumerate(sends.records()):
            item = _outgoing_event(entry)
            events.append((_epoch(item["event_at"]), 1, index, item))
    events.sort(key=lambda event: (event[0], event[1], event[2]), reverse=True)
    return [event[3] for event in events[:size]]


def _epoch(value: str) -> float:
    try:
        return datetime.fromisoformat(str(value or "")).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _send_summary(entry: dict) -> dict:
    return {
        "reply_id": entry.get("reply_id"),
        "source": entry.get("source") or "send",
        "app_id": entry.get("app_id") or "",
        "item_app": entry.get("item_app") or entry.get("app_id") or "",
        "dispatch_id": entry.get("dispatch_id") or "",
        "request_id": entry.get("request_id") or "",
        "text": entry.get("text") or "",
        "images": entry.get("images") or [],
        "status": entry.get("status") or "",
        "task_id": entry.get("task_id") or "",
        "sent_at": entry.get("sent_at") or "",
        "completed_at": entry.get("completed_at") or "",
        "error": entry.get("error"),
        "part_index": entry.get("part_index", 0),
        "part_count": entry.get("part_count", 1),
        "chat": entry.get("chat") or "",
        "chat_type": entry.get("chat_type"),
    }
