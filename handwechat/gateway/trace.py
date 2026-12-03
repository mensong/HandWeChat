# -*- coding: utf-8 -*-
"""消息轨迹：最近若干条消息经过应用的记录，供管理页下钻。"""

from __future__ import annotations

from collections import deque, OrderedDict

MAX_ITEMS = 200
MAX_RECENT = 200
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
