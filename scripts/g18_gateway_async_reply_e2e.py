# -*- coding: utf-8 -*-
"""异步回复端到端：真实网关 + 真实 SDK，send 早于 consume 也要回填轨迹。"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import uvicorn
from fastapi import FastAPI, WebSocket

from handwechat.gateway.api import create_app
from handwechat.gateway.client import Decision, GatewayClient
from handwechat.gateway.config import GatewayAppConfig, GatewayConfig


class FakeUpstream:
    def __init__(self) -> None:
        self.queue: asyncio.Queue[dict] = asyncio.Queue()
        self.sent: list[dict] = []
        self.app = self._build()

    def _build(self) -> FastAPI:
        app = FastAPI()

        @app.websocket("/api/v1/ws/messages")
        async def ws(websocket: WebSocket) -> None:
            await websocket.accept()
            await websocket.send_json({"type": "ready", "buffer_size": 0})
            try:
                while True:
                    await websocket.send_json(await self.queue.get())
            except Exception:
                return

        @app.get("/api/v1/health")
        async def health() -> dict:
            return {
                "status": "ok",
                "online": True,
                "listener_running": True,
                "attached": True,
                "chat_title": "测试群",
                "chat_type": "group",
            }

        @app.post("/api/v1/send")
        async def send(body: dict) -> dict:
            self.sent.append(body)
            return {"task_id": "demo-task", "status": "queued"}

        @app.get("/api/v1/send/{task_id}")
        async def task(task_id: str) -> dict:
            return {"task_id": task_id, "status": "success"}

        return app


def free_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def wait_started(server: uvicorn.Server) -> None:
    for _ in range(200):
        if server.started:
            return
        await asyncio.sleep(0.05)
    raise RuntimeError("服务未能启动")


def get_json(url: str, token: str, timeout: float = 3.0) -> dict:
    request = urllib.request.Request(url, headers={"X-Admin-Token": token})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


async def main() -> None:
    upstream_port = free_port()
    gateway_port = free_port()
    upstream = FakeUpstream()
    upstream_server = uvicorn.Server(
        uvicorn.Config(
            upstream.app, host="127.0.0.1", port=upstream_port, log_level="critical"
        )
    )
    asyncio.create_task(upstream_server.serve(), name="upstream")
    await wait_started(upstream_server)

    config = GatewayConfig(
        upstream_ws_url=f"ws://127.0.0.1:{upstream_port}/api/v1/ws/messages",
        upstream_http_url=f"http://127.0.0.1:{upstream_port}",
        listen_port=gateway_port,
        admin_token="admin-token",
        reconnect_seconds=0.2,
        health_poll_seconds=0.2,
        send_result_poll_seconds=0.05,
        send_result_timeout_seconds=1.0,
        log_dir=tempfile.mkdtemp(prefix="gateway-e2e-"),
        apps=[GatewayAppConfig(id="disbo", token="app-token", rules=[])],
    )
    gateway_app = create_app(config=config)
    gateway_server = uvicorn.Server(
        uvicorn.Config(
            gateway_app, host="127.0.0.1", port=gateway_port, log_level="critical"
        )
    )
    asyncio.create_task(gateway_server.serve(), name="gateway")
    await wait_started(gateway_server)

    client_box: dict = {}

    async def on_offer(offer):
        # 先主动 send，再返回 consume：此时网关还没有写入轨迹。
        await client_box["client"].send(
            "🎲 开始", request_id="r-1", dispatch_id=offer.dispatch_id
        )
        return Decision.consume()

    client = GatewayClient(
        app_id="disbo",
        token="app-token",
        url=f"ws://127.0.0.1:{gateway_port}/api/v1/gateway/ws/app",
        rules=[],
        on_offer=on_offer,
        reconnect_seconds=0.2,
        ping_interval=None,
    )
    client_box["client"] = client
    client_task = asyncio.create_task(client.run(), name="client")

    for _ in range(100):
        if client.connected:
            break
        await asyncio.sleep(0.05)
    assert client.connected, "应用未连上网关"

    await upstream.queue.put(
        {
            "type": "messages",
            "items": [
                {
                    "id": "m-1",
                    "cursor": 1,
                    "sender": "是你的益达",
                    "content": "猜大小",
                    "received_at": "2026-12-03T14:36:12+08:00",
                    "is_latest": True,
                    "confidence": 1.0,
                }
            ],
        }
    )

    base = f"http://127.0.0.1:{gateway_port}/api/v1/gateway/messages"
    record = None
    for _ in range(100):
        data = await asyncio.to_thread(get_json, base, "admin-token")
        items = data.get("messages") or []
        if items:
            record_id = items[0]["id"]
            detail = await asyncio.to_thread(
                get_json, base + "/" + record_id, "admin-token"
            )
            record = detail["message"]
            if record.get("replies"):
                break
        await asyncio.sleep(0.05)

    assert record is not None, "网关没有记录消息轨迹"
    assert record["consumed_by"] == "disbo", record
    assert record["reply"] == {"parts": 0, "text": ""}, record["reply"]
    replies = record.get("replies") or []
    assert len(replies) == 1, replies
    entry = replies[0]
    assert entry["source"] == "send", entry
    assert entry["text"] == "🎲 开始", entry
    assert entry["request_id"] == "r-1", entry
    for _ in range(100):
        if entry.get("status") == "success" and entry.get("completed_at"):
            break
        await asyncio.sleep(0.05)
        detail = await asyncio.to_thread(
            get_json, base + "/" + record["id"], "admin-token"
        )
        entry = (detail["message"].get("replies") or [])[0]
    assert entry["status"] == "success", entry
    assert entry["sent_at"] and entry["completed_at"], entry
    assert upstream.sent and upstream.sent[0]["text"] == "🎲 开始", upstream.sent
    print("PASS 真实网关 + SDK：send 早于 consume 时回复回填到轨迹并更新为 success")

    await client.stop()
    client_task.cancel()
    await asyncio.gather(client_task, return_exceptions=True)
    gateway_server.should_exit = True
    upstream_server.should_exit = True
    await asyncio.sleep(0.2)


if __name__ == "__main__":
    asyncio.run(main())
