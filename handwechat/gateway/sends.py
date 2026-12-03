# -*- coding: utf-8 -*-
"""发送协调：统一代发，并向应用回执每个 part 的入队与最终结果。"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from dataclasses import replace
from typing import Awaitable, Callable

from handwechat.gateway.models import BotReply, ReplyIdGenerator, now_iso
from handwechat.gateway.trace import MessageLog, SendLog, clip
from handwechat.gateway.upstream import UpstreamClient

logger = logging.getLogger("handwechat.gateway")

NotifyFunc = Callable[[str, dict], Awaitable[bool]]
PublishReplyFunc = Callable[[dict], Awaitable[None]]
ContextFunc = Callable[[], dict]


class SendCoordinator:
    def __init__(
        self,
        upstream: UpstreamClient,
        notify: NotifyFunc,
        *,
        publish_reply: PublishReplyFunc | None = None,
        context_provider: ContextFunc | None = None,
        reply_ids: ReplyIdGenerator | None = None,
        message_log: MessageLog | None = None,
        send_log: SendLog | None = None,
        poll_interval: float = 0.5,
        timeout: float = 30.0,
    ) -> None:
        self._upstream = upstream
        self._notify = notify
        self._publish_reply = publish_reply
        self._context_provider = context_provider
        self._reply_ids = reply_ids or ReplyIdGenerator()
        self._message_log = message_log
        self._send_log = send_log
        self._poll_interval = max(0.05, float(poll_interval))
        self._timeout = max(1.0, float(timeout))
        self._tasks: set[asyncio.Task] = set()
        # 同一应用的主动 send 与 decision response 共用一把锁，保证消息
        # 按应用提交顺序入队，避免并发请求在网关侧乱序。
        self._app_locks: dict[str, asyncio.Lock] = {}

    def _lock_for(self, app_id: str) -> asyncio.Lock:
        lock = self._app_locks.get(app_id)
        if lock is None:
            lock = asyncio.Lock()
            self._app_locks[app_id] = lock
        return lock

    async def send_for_decision(
        self,
        parts: list[dict],
        *,
        app_id: str,
        dispatch_id: str = "",
        offer_id: str = "",
    ) -> tuple[int, int]:
        """按顺序发送 response 展开后的每条消息，返回 (成功, 失败)。"""

        async with self._lock_for(app_id):
            total = len(parts)
            sent = 0
            failed = 0
            for index, part in enumerate(parts):
                text = str(part.get("text") or "")
                image = part.get("image")
                ok = await self._send(
                    text,
                    app_id=app_id,
                    dispatch_id=dispatch_id,
                    offer_id=offer_id,
                    request_id="",
                    image=image,
                    item_id=str(part.get("item_id") or ""),
                    item_app=str(part.get("item_app") or app_id),
                    part_index=index,
                    part_count=total,
                    source="decision",
                )
                if ok:
                    sent += 1
                else:
                    failed += 1
            return sent, failed

    async def send_from_app(
        self,
        text: str,
        *,
        app_id: str,
        request_id: str = "",
        dispatch_id: str = "",
        image: dict | None = None,
    ) -> None:
        async with self._lock_for(app_id):
            await self._send(
                text,
                app_id=app_id,
                dispatch_id=dispatch_id,
                offer_id="",
                request_id=request_id,
                image=image,
                item_id="",
                item_app=app_id,
                part_index=0,
                part_count=1,
                source="send",
            )

    async def close(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    async def _send(
        self,
        text: str,
        *,
        app_id: str,
        dispatch_id: str,
        offer_id: str,
        request_id: str,
        image: dict | None = None,
        item_id: str = "",
        item_app: str = "",
        part_index: int,
        part_count: int,
        source: str,
    ) -> bool:
        reply_id = self._reply_ids.next()
        sent_at = now_iso()
        try:
            result = await self._upstream.send_text(text, image=image)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            self._record_send(
                dispatch_id,
                reply_id=reply_id,
                source=source,
                app_id=app_id,
                item_id=item_id,
                item_app=item_app or app_id,
                text=text,
                image=image,
                status="failed",
                sent_at=sent_at,
                completed_at=now_iso(),
                error=error,
                part_index=part_index,
                part_count=part_count,
                request_id=request_id,
            )
            await self._notify_safe(
                app_id,
                self._payload(
                    app_id=app_id,
                    dispatch_id=dispatch_id,
                    offer_id=offer_id,
                    request_id=request_id,
                    part_index=part_index,
                    part_count=part_count,
                    status="failed",
                    ok=False,
                    final=True,
                    error=error,
                ),
            )
            return False

        task_id = str(result.get("task_id") or "")
        status = str(result.get("status") or "queued")
        # 没有 task_id 时无法再查终态，直接采用上游本次返回的状态。
        record_status = "queued" if task_id else status
        record_completed = "" if task_id else sent_at
        reply = self._build_reply(
            reply_id=reply_id,
            text=text,
            image=image,
            app_id=app_id,
            dispatch_id=dispatch_id,
            offer_id=offer_id,
            request_id=request_id,
            item_id=item_id,
            item_app=item_app or app_id,
            sent_at=sent_at,
            task_id=task_id,
            status="queued",
            completed_at="",
            part_index=part_index,
            part_count=part_count,
        )
        self._record_send(
            dispatch_id,
            reply_id=reply_id,
            source=source,
            app_id=app_id,
            item_id=item_id,
            item_app=item_app or app_id,
            text=text,
            image=image,
            status=record_status,
            task_id=task_id,
            sent_at=sent_at,
            completed_at=record_completed,
            error=None,
            part_index=part_index,
            part_count=part_count,
            request_id=request_id,
        )
        await self._notify_safe(
            app_id,
            self._payload(
                app_id=app_id,
                dispatch_id=dispatch_id,
                offer_id=offer_id,
                request_id=request_id,
                part_index=part_index,
                part_count=part_count,
                task_id=task_id,
                status=status,
                ok=True,
                final=False,
            ),
        )
        logger.info(
            json.dumps(
                {
                    "event": "reply",
                    "app_id": app_id,
                    "reply_id": reply_id,
                    "dispatch_id": dispatch_id,
                    "request_id": request_id,
                    "task_id": task_id,
                    "part_index": part_index,
                    "part_count": part_count,
                    "text": text[:200],
                    "image": bool(image),
                    "source": source,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
        if task_id:
            task = asyncio.create_task(
                self._poll(
                    task_id,
                    reply=reply,
                    app_id=app_id,
                    dispatch_id=dispatch_id,
                    offer_id=offer_id,
                    request_id=request_id,
                    part_index=part_index,
                    part_count=part_count,
                )
            )
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        return True

    async def _poll(
        self,
        task_id: str,
        *,
        reply: BotReply,
        app_id: str,
        dispatch_id: str,
        offer_id: str,
        request_id: str,
        part_index: int,
        part_count: int,
    ) -> None:
        deadline = time.monotonic() + self._timeout
        while time.monotonic() < deadline:
            await asyncio.sleep(self._poll_interval)
            try:
                task = await self._upstream.fetch_send_task(task_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("发送任务查询失败：%s", exc)
                continue
            status = str(task.get("status") or "")
            if status in ("success", "failed"):
                completed_at = now_iso()
                self._update_reply(
                    dispatch_id,
                    reply.reply_id,
                    status=status,
                    completed_at=completed_at,
                    error=task.get("error_message"),
                )
                await self._notify_safe(
                    app_id,
                    self._payload(
                        app_id=app_id,
                        dispatch_id=dispatch_id,
                        offer_id=offer_id,
                        request_id=request_id,
                        part_index=part_index,
                        part_count=part_count,
                        task_id=task_id,
                        status=status,
                        ok=status == "success",
                        final=True,
                        error=task.get("error_message"),
                        error_code=task.get("error_code"),
                    ),
                )
                if status == "success":
                    await self._publish(
                        replace(
                            reply,
                            status="success",
                            completed_at=completed_at,
                        )
                    )
                return
        self._update_reply(
            dispatch_id,
            reply.reply_id,
            status="unknown",
            completed_at=now_iso(),
            error="发送结果查询超时",
        )
        await self._notify_safe(
            app_id,
            self._payload(
                app_id=app_id,
                dispatch_id=dispatch_id,
                offer_id=offer_id,
                request_id=request_id,
                part_index=part_index,
                part_count=part_count,
                task_id=task_id,
                status="unknown",
                ok=False,
                final=True,
                error="发送结果查询超时",
            ),
        )

    def _build_reply(
        self,
        *,
        reply_id: str,
        text: str,
        image: dict | None,
        app_id: str,
        dispatch_id: str,
        offer_id: str,
        request_id: str,
        item_id: str,
        item_app: str,
        sent_at: str,
        task_id: str,
        status: str,
        completed_at: str,
        part_index: int,
        part_count: int,
    ) -> BotReply:
        context = self._context()
        return BotReply(
            reply_id=reply_id,
            chat_title=str(context.get("chat_title") or ""),
            chat_type=context.get("chat_type"),
            text=text,
            images=(self._image_meta(image),) if image else (),
            item_id=item_id,
            item_app=item_app,
            sent_at=sent_at,
            completed_at=completed_at,
            task_id=task_id,
            status=status,
            part_index=part_index,
            part_count=part_count,
            app_id=app_id,
            dispatch_id=dispatch_id,
            offer_id=offer_id,
            request_id=request_id,
        )

    def _record_send(
        self, dispatch_id: str, *, image: dict | None, **fields
    ) -> None:
        """写入发送日志；带 dispatch_id 时同时并入原消息轨迹。"""

        entry = dict(fields)
        entry["dispatch_id"] = str(dispatch_id or "")
        entry["text"] = clip(str(entry.get("text") or ""))
        entry["images"] = [self._image_meta(image)] if image else []
        if self._send_log is not None:
            context = self._context()
            self._send_log.append(
                {
                    **entry,
                    "chat": str(context.get("chat_title") or ""),
                    "chat_type": context.get("chat_type"),
                }
            )
        if self._message_log is None or not dispatch_id:
            return
        self._message_log.append_reply(dispatch_id, entry)

    def _update_reply(self, dispatch_id: str, reply_id: str, **fields) -> None:
        if self._send_log is not None:
            self._send_log.update(reply_id, **fields)
        if self._message_log is None or not dispatch_id:
            return
        self._message_log.update_reply(dispatch_id, reply_id, **fields)

    @staticmethod
    def _image_meta(image: dict) -> dict:
        size = image.get("size")
        if size is None:
            try:
                size = len(base64.b64decode(image.get("data") or ""))
            except Exception:
                size = 0
        return {
            "name": str(image.get("name") or "image"),
            "size": max(0, int(size or 0)),
        }

    def _context(self) -> dict:
        if self._context_provider is None:
            return {}
        try:
            return self._context_provider() or {}
        except Exception:
            logger.debug("读取上游上下文失败", exc_info=True)
            return {}

    async def _publish(self, reply: BotReply) -> None:
        if self._publish_reply is None:
            return
        try:
            await self._publish_reply(reply.to_payload())
        except Exception:
            logger.debug("bot_reply 广播失败", exc_info=True)

    async def _notify_safe(self, app_id: str, payload: dict) -> None:
        try:
            await self._notify(app_id, payload)
        except Exception:
            logger.debug("send_result 推送失败", exc_info=True)

    @staticmethod
    def _payload(
        *,
        app_id: str,
        dispatch_id: str,
        offer_id: str,
        request_id: str,
        part_index: int,
        part_count: int,
        task_id: str = "",
        status: str,
        ok: bool,
        final: bool,
        error: str | None = None,
        error_code: str | None = None,
    ) -> dict:
        return {
            "type": "send_result",
            "app_id": app_id,
            "dispatch_id": dispatch_id or "",
            "offer_id": offer_id or "",
            "request_id": request_id or "",
            "part_index": part_index,
            "part_count": part_count,
            "task_id": task_id,
            "status": status,
            "ok": ok,
            "final": final,
            "error": error,
            "error_code": error_code,
        }
