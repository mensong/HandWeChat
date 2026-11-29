# -*- coding: utf-8 -*-
"""管理接口冒烟：网关转发上游 OCR 监听启停。"""

from __future__ import annotations

import asyncio
import json
import socket
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import uvicorn

from handwechat.gateway.api import create_app
from handwechat.gateway.config import GatewayConfig

ADMIN_TOKEN = "admin-secret"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class FakeUpstream:
    """只实现健康检查与监听启停的假上游，用来观察网关转发了什么。"""

    def __init__(self) -> None:
        self.running = False
        self.chat_title = ""
        self.fail_start: tuple[int, dict] | None = None
        self.calls: list[str] = []
        self._closed = False
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.port = int(self.server.server_address[1])
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.server.shutdown()
        self.server.server_close()

    def health(self) -> dict:
        return {
            "status": "ok",
            "online": True,
            "listener_running": self.running,
            "attached": True,
            "chat_title": self.chat_title,
            "chat_type": "group" if self.chat_title else None,
        }

    def _handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/api/v1/health":
                    fake._send(self, 200, fake.health())
                    return
                fake._send(
                    self, 404, {"code": "NOT_FOUND", "message": "not found"}
                )

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                if self.path == "/api/v1/listener/start":
                    fake.calls.append("start")
                    if fake.fail_start is not None:
                        status, body = fake.fail_start
                        fake._send(self, status, body)
                        return
                    fake.running = True
                    fake.chat_title = "work群"
                    fake._send(self, 200, {"status": "running"})
                    return
                if self.path == "/api/v1/listener/stop":
                    fake.calls.append("stop")
                    fake.running = False
                    fake.chat_title = ""
                    fake._send(self, 200, {"status": "stopped"})
                    return
                fake._send(
                    self, 404, {"code": "NOT_FOUND", "message": "not found"}
                )

            def log_message(self, *args) -> None:
                pass

        return Handler

    @staticmethod
    def _send(handler: BaseHTTPRequestHandler, status: int, body: dict) -> None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)


def request_json(
    method: str,
    url: str,
    body: dict | None = None,
    token: str | None = None,
) -> tuple[int, dict]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method)
    if body is not None:
        request.add_header("Content-Type", "application/json")
    if token is not None:
        request.add_header("X-Admin-Token", token)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(
                response.read().decode("utf-8") or "{}"
            )
    except urllib.error.HTTPError as exc:
        payload = exc.read().decode("utf-8")
        return exc.code, json.loads(payload) if payload else {}


async def call(
    method: str,
    port: int,
    path: str,
    body: dict | None = None,
    token: str | None = ADMIN_TOKEN,
) -> tuple[int, dict]:
    return await asyncio.to_thread(
        request_json,
        method,
        f"http://127.0.0.1:{port}{path}",
        body,
        token,
    )


async def wait_started(server: uvicorn.Server) -> None:
    for _ in range(200):
        if server.started:
            return
        await asyncio.sleep(0.05)
    raise RuntimeError("网关未能启动")


def close_gateway_logging() -> None:
    import logging

    logger = logging.getLogger("handwechat.gateway")
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()


async def start_gateway(
    config_path: Path, tmp: str, upstream_url: str
) -> tuple[uvicorn.Server, asyncio.Task, int]:
    port = free_port()
    config = GatewayConfig.load(config_path)
    config.listen_port = port
    config.upstream_http_url = upstream_url
    config.upstream_ws_url = upstream_url.replace("http://", "ws://") + "/api/v1/ws/messages"
    config.config_reload_seconds = 0.5
    config.health_poll_seconds = 60
    config.reconnect_seconds = 60
    config.log_dir = tmp

    app = create_app(config=config, config_path=config_path)
    server = uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=port, log_level="critical"
        )
    )
    task = asyncio.create_task(server.serve())
    await wait_started(server)
    return server, task, port


async def stop_gateway(server: uvicorn.Server, task: asyncio.Task) -> None:
    server.should_exit = True
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def scenario_listener(tmp: str) -> None:
    config_path = Path(tmp) / "gateway_config.json"
    config_path.write_text(
        json.dumps({"admin_token": ADMIN_TOKEN, "apps": []}, ensure_ascii=False),
        encoding="utf-8",
    )
    fake = FakeUpstream()
    server, task, port = await start_gateway(config_path, tmp, fake.base_url)
    try:
        code, _ = await call(
            "POST", port, "/api/v1/gateway/listener/start", token=None
        )
        assert code == 401, code
        code, _ = await call(
            "POST", port, "/api/v1/gateway/listener/stop", token="bad"
        )
        assert code == 401, code
        assert fake.calls == [], fake.calls

        code, payload = await call(
            "POST", port, "/api/v1/gateway/listener/start"
        )
        assert code == 200, (code, payload)
        assert payload["status"] == "running", payload
        assert payload["context"]["listener_running"] is True, payload
        assert payload["context"]["chat_title"] == "work群", payload
        assert fake.calls == ["start"], fake.calls

        _, status = await call("GET", port, "/api/v1/gateway/status", token=None)
        assert status["context"]["listener_running"] is True, status
        assert status["context"]["chat_title"] == "work群", status

        code, payload = await call(
            "POST", port, "/api/v1/gateway/listener/start"
        )
        assert code == 200 and payload["status"] == "running", (code, payload)

        code, payload = await call(
            "POST", port, "/api/v1/gateway/listener/stop"
        )
        assert code == 200, (code, payload)
        assert payload["status"] == "stopped", payload
        assert payload["context"]["listener_running"] is False, payload
        assert fake.calls == ["start", "start", "stop"], fake.calls

        fake.fail_start = (
            409,
            {
                "code": "OCR_CHAT_UNBOUND",
                "message": "未能识别当前会话名，请确认微信窗口可见",
            },
        )
        code, payload = await call(
            "POST", port, "/api/v1/gateway/listener/start"
        )
        assert code == 409, (code, payload)
        assert payload["detail"] == "未能识别当前会话名，请确认微信窗口可见", payload

        fake.fail_start = None
        fake.close()
        code, payload = await call(
            "POST", port, "/api/v1/gateway/listener/start"
        )
        assert code == 502, (code, payload)
        assert "上游 API 不可达" in payload["detail"], payload
    finally:
        fake.close()
        close_gateway_logging()
        await stop_gateway(server, task)
    print("PASS 监听启停转发、状态刷新、上游错误透传与上游不可达")


async def main() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        await scenario_listener(tmp)
        print("全部通过")


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(main(), timeout=120))
