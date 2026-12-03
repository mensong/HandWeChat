# -*- coding: utf-8 -*-
"""消息轨迹逐条回复冒烟：decision/主动 send、状态更新与待关联回填。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from handwechat.gateway.config import GatewayAppConfig, GatewayConfig
from handwechat.gateway.dispatcher import Dispatcher, GatewayStats
from handwechat.gateway.models import IncomingMessage
from handwechat.gateway.pin import PinManager
from handwechat.gateway.protocol import Decision, ResponseImage, ResponseItem
from handwechat.gateway.registry import AppRegistry
from handwechat.gateway.sends import SendCoordinator
from handwechat.gateway.trace import MessageLog


class FakeUpstream:
    def __init__(self) -> None:
        self.counter = 0
        self.statuses: dict[str, str] = {}
        self.errors: dict[str, str] = {}

    async def send_text(self, text: str, *, image=None):
        if text == "提交失败":
            raise ConnectionError("upstream down")
        self.counter += 1
        task_id = f"t{self.counter}"
        if text == "发送失败":
            self.statuses[task_id] = "failed"
            self.errors[task_id] = "wechat error"
        elif text == "未知状态":
            self.statuses[task_id] = "queued"
        else:
            self.statuses[task_id] = "success"
        return {"task_id": task_id, "status": "queued"}

    async def fetch_send_task(self, task_id: str):
        return {
            "status": self.statuses.get(task_id, "success"),
            "error_message": self.errors.get(task_id),
        }


def message(content: str = "签到") -> IncomingMessage:
    return IncomingMessage.from_upstream(
        {
            "id": "128",
            "cursor": 128,
            "sender": "张三",
            "content": content,
            "received_at": "2026-12-03T08:00:00+08:00",
            "is_latest": True,
            "confidence": 1.0,
        }
    )


async def build(*, handler, config, log):
    registry = AppRegistry(config)
    for runtime in registry.all():
        runtime.connection = object()
    upstream = FakeUpstream()

    async def notify(_app_id: str, _payload: dict) -> None:
        return None

    sender = SendCoordinator(
        upstream,
        notify,
        context_provider=lambda: {"chat_title": "群A"},
        message_log=log,
        poll_interval=0.01,
        timeout=0.1,
    )

    async def offer(app_runtime, msg, *, pinned, pin, timeout_s, response):
        return handler(app_runtime.id, msg), "offer-1"

    async def notify_pin(_pin):
        return None

    dispatcher = Dispatcher(
        registry,
        PinManager(),
        config=config,
        offer=offer,
        send_reply=sender.send_for_decision,
        notify_pin_expired=notify_pin,
        stats=GatewayStats(),
        message_log=log,
    )
    return dispatcher, sender


async def scenario_decision_parts() -> None:
    log = MessageLog()
    config = GatewayConfig(
        apps=[GatewayAppConfig(id="checkin", priority=10, rules=[])]
    )

    def handler(_app_id, _msg):
        return Decision.consume(
            response=[
                ResponseItem.new(text="签到成功"),
                ResponseItem.new(
                    images=(ResponseImage.from_bytes("a.gif", b"abc"),)
                ),
                ResponseItem.new(text="发送失败"),
            ]
        )

    dispatcher, sender = await build(handler=handler, config=config, log=log)
    msg = message()
    await dispatcher.dispatch(msg)
    await asyncio.sleep(0.08)
    replies = log.get(msg.dispatch_id)["replies"]
    assert len(replies) == 3, replies
    assert replies[0]["source"] == "decision"
    assert replies[0]["text"] == "签到成功"
    assert replies[0]["status"] == "success", replies[0]
    assert replies[0]["sent_at"] and replies[0]["completed_at"]
    assert replies[1]["text"] == ""
    assert replies[1]["images"] == [{"name": "a.gif", "size": 3}]
    assert replies[1]["status"] == "success", replies[1]
    assert replies[2]["status"] == "failed", replies[2]
    assert replies[2]["error"] == "wechat error"
    print("PASS decision 回复逐条记录文本、图片、状态与时间")
    dispatcher.close()
    await sender.close()


async def scenario_async_send_after_record() -> None:
    log = MessageLog()
    config = GatewayConfig(
        apps=[GatewayAppConfig(id="disbo", priority=10, rules=[])]
    )

    def handler(_app_id, _msg):
        return Decision.consume()

    dispatcher, sender = await build(handler=handler, config=config, log=log)
    msg = message("大 100")
    await dispatcher.dispatch(msg)
    record = log.get(msg.dispatch_id)
    assert record["reply"] == {"parts": 0, "text": ""}, record["reply"]
    assert not record.get("replies"), record

    await sender.send_from_app(
        "已下注 100", app_id="disbo", dispatch_id=msg.dispatch_id, request_id="r-1"
    )
    await asyncio.sleep(0.08)
    replies = log.get(msg.dispatch_id)["replies"]
    assert len(replies) == 1, replies
    assert replies[0]["source"] == "send"
    assert replies[0]["text"] == "已下注 100"
    assert replies[0]["status"] == "success", replies[0]
    assert replies[0]["request_id"] == "r-1"
    print("PASS 空 consume 后的主动 send 回填到消息轨迹")
    dispatcher.close()
    await sender.close()


async def scenario_send_before_record() -> None:
    log = MessageLog()
    config = GatewayConfig(
        apps=[GatewayAppConfig(id="disbo", priority=10, rules=[])]
    )

    dispatcher, sender = await build(
        handler=lambda _app_id, _msg: Decision.consume(),
        config=config,
        log=log,
    )
    msg = message()
    # 应用在回 consume 之前就发送：此时轨迹还没写入。
    await sender.send_from_app(
        "先发送再决策", app_id="disbo", dispatch_id=msg.dispatch_id, request_id="r-2"
    )
    assert log.get(msg.dispatch_id) is None
    await dispatcher.dispatch(msg)
    await asyncio.sleep(0.08)
    replies = log.get(msg.dispatch_id)["replies"]
    assert len(replies) == 1, replies
    assert replies[0]["text"] == "先发送再决策"
    assert replies[0]["status"] == "success", replies[0]
    print("PASS consume 之前到达的主动 send 会在轨迹写入后回填")
    dispatcher.close()
    await sender.close()


async def scenario_unattached_and_failures() -> None:
    log = MessageLog()
    config = GatewayConfig(
        apps=[GatewayAppConfig(id="disbo", priority=10, rules=[])]
    )
    dispatcher, sender = await build(
        handler=lambda _app_id, _msg: Decision.consume(),
        config=config,
        log=log,
    )
    msg = message()
    await dispatcher.dispatch(msg)
    await sender.send_from_app("没有 dispatch_id", app_id="timer", request_id="r-3")
    await sender.send_from_app(
        "提交失败", app_id="disbo", dispatch_id=msg.dispatch_id, request_id="r-4"
    )
    await sender.send_from_app(
        "未知状态", app_id="disbo", dispatch_id=msg.dispatch_id, request_id="r-5"
    )
    await asyncio.sleep(1.2)
    replies = log.get(msg.dispatch_id)["replies"]
    texts = [item["text"] for item in replies]
    assert "没有 dispatch_id" not in texts, replies
    assert len(replies) == 2, replies
    failed = next(item for item in replies if item["text"] == "提交失败")
    unknown = next(item for item in replies if item["text"] == "未知状态")
    assert failed["status"] == "failed", failed
    assert "ConnectionError" in failed["error"], failed
    assert unknown["status"] == "unknown", unknown
    print("PASS 未带 dispatch_id 不进轨迹；提交失败与查询超时都有状态")
    dispatcher.close()
    await sender.close()


async def main() -> None:
    await scenario_decision_parts()
    await scenario_async_send_after_record()
    await scenario_send_before_record()
    await scenario_unattached_and_failures()
    print("ALL PASS")


if __name__ == "__main__":
    asyncio.run(main())
