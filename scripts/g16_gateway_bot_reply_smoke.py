# -*- coding: utf-8 -*-
"""bot_reply 冒烟：发送成功才广播、失败不广播、hub 全量投递、SDK 能解析。"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from handwechat.gateway.client import BotReply, GatewayClient
from handwechat.gateway.hub import AppHub
from handwechat.gateway.protocol import ResponseImage, ResponseItem
from handwechat.gateway.response import ResponseState
from handwechat.gateway.sends import SendCoordinator


class FakeUpstream:
    def __init__(self) -> None:
        self.counter = 0
        self.statuses: dict[str, str] = {}

    async def send_text(self, text: str, *, image=None):
        self.counter += 1
        task_id = f"t{self.counter}"
        if text == "失败":
            self.statuses[task_id] = "failed"
        elif text == "未知":
            self.statuses[task_id] = "queued"
        else:
            self.statuses[task_id] = "success"
        return {"task_id": task_id, "status": "queued"}

    async def fetch_send_task(self, task_id: str):
        return {"status": self.statuses.get(task_id, "success")}


class FakeConnection:
    def __init__(self, *, broken: bool = False) -> None:
        self.app_id = "fake"
        self.broken = broken
        self.payloads: list[dict] = []

    async def send_json(self, payload: dict, *, timeout=None) -> None:
        if self.broken:
            raise ConnectionError("boom")
        self.payloads.append(payload)


async def main() -> None:
    state = ResponseState()
    state.apply(
        "fixer",
        True,
        (
            ResponseItem.new(text="已识别"),
            ResponseItem.new(
                images=(ResponseImage.from_bytes("a.gif", b"abc"),)
            ),
        ),
    )
    parts = state.final_parts()
    assert parts[0]["item_id"] == "r-1"
    assert parts[0]["item_app"] == "fixer"
    assert parts[1]["image"]["size"] == 3
    print("PASS response part 携带 item 与图片大小")

    upstream = FakeUpstream()
    events: list[dict] = []
    notices: list[tuple[str, dict]] = []

    async def notify(app_id: str, payload: dict) -> None:
        notices.append((app_id, payload))

    async def publish(payload: dict) -> None:
        events.append(payload)

    sender = SendCoordinator(
        upstream,
        notify,
        publish_reply=publish,
        context_provider=lambda: {
            "chat_title": "群聊A",
            "chat_type": "group",
        },
        poll_interval=0.01,
        timeout=0.2,
    )

    await sender.send_for_decision(
        [
            {
                "text": "签到成功",
                "image": None,
                "item_id": "r-2",
                "item_app": "checkin",
            },
            {
                "text": "",
                "image": {
                    "name": "a.gif",
                    "data": base64.b64encode(b"abc").decode("ascii"),
                    "size": 3,
                },
                "item_id": "r-2",
                "item_app": "checkin",
            },
        ],
        app_id="chatbot",
        dispatch_id="d1",
        offer_id="o1",
    )
    await asyncio.sleep(0.15)

    assert len(events) == 2, events
    first, second = events
    assert first["type"] == "bot_reply"
    assert first["reply_id"].endswith("-1")
    assert first["chat"] == {"title": "群聊A", "type": "group"}
    assert first["reply"]["role"] == "bot"
    assert first["reply"]["text"] == "签到成功"
    assert first["reply"]["images"] == []
    assert first["reply"]["item_id"] == "r-2"
    assert first["reply"]["item_app"] == "checkin"
    assert first["reply"]["status"] == "success"
    assert first["reply"]["part_index"] == 0
    assert first["reply"]["part_count"] == 2
    assert first["reply"]["completed_at"]
    assert first["source"] == {
        "app_id": "chatbot",
        "dispatch_id": "d1",
        "offer_id": "o1",
        "request_id": "",
    }
    assert second["reply"]["text"] == ""
    assert second["reply"]["images"] == [{"name": "a.gif", "size": 3}]
    assert second["reply"]["part_index"] == 1
    print("PASS 上游 success 后按 part 广播 bot_reply")

    await sender.send_from_app(
        "看图",
        app_id="other",
        request_id="req-1",
        image={
            "name": "b.gif",
            "data": base64.b64encode(b"hello").decode("ascii"),
        },
    )
    await asyncio.sleep(0.15)
    assert len(events) == 3, events
    third = events[2]
    assert third["reply"]["text"] == "看图"
    assert third["reply"]["images"] == [{"name": "b.gif", "size": 5}]
    assert third["reply"]["item_id"] == ""
    assert third["reply"]["item_app"] == "other"
    assert third["source"]["request_id"] == "req-1"
    print("PASS 主动 send 的 bot_reply 字段")

    await sender.send_from_app("失败", app_id="other", request_id="req-2")
    await asyncio.sleep(0.15)
    assert len(events) == 3, events
    assert any(
        payload.get("status") == "failed" and payload.get("final")
        for _, payload in notices
    ), notices
    print("PASS 上游 failed 不广播")

    await sender.send_from_app("未知", app_id="other", request_id="req-3")
    await asyncio.sleep(0.3)
    assert len(events) == 3, events
    print("PASS 上游 unknown 不广播")

    await sender.close()

    good = FakeConnection()
    broken = FakeConnection(broken=True)
    hub = object.__new__(AppHub)
    hub._connections = {"good": good, "broken": broken}
    await hub.broadcast_bot_reply({"type": "bot_reply", "reply_id": "x-1"})
    assert good.payloads == [{"type": "bot_reply", "reply_id": "x-1"}]
    assert broken.payloads == []
    print("PASS hub 广播覆盖所有连接且单连接失败隔离")

    payload = events[0]
    reply = BotReply.from_payload(payload)
    assert reply.reply_id == payload["reply_id"]
    assert reply.chat_title == "群聊A"
    assert reply.chat_type == "group"
    assert reply.text == "签到成功"
    assert reply.item_id == "r-2"
    assert reply.item_app == "checkin"
    assert reply.app_id == "chatbot"
    assert reply.dispatch_id == "d1"
    assert reply.offer_id == "o1"
    assert reply.part_index == 0
    assert reply.part_count == 2

    received: list[BotReply] = []

    async def on_bot_reply(item: BotReply) -> None:
        received.append(item)

    client = GatewayClient(app_id="test", on_bot_reply=on_bot_reply)
    await client._handle_raw(json.dumps(payload, ensure_ascii=False))
    assert len(received) == 1
    assert received[0].text == "签到成功"

    plain = GatewayClient(app_id="test")
    await plain._handle_raw(json.dumps(payload, ensure_ascii=False))
    print("PASS SDK 解析 bot_reply、未注册回调时安全忽略")

    print("全部通过")


asyncio.run(main())
