"""端到端集成测试：真实 WS 握手 + 真实 HTTP 调用 + 真实回包。

链路：

    WS 客户端（扮演 NapCat）
        → QQServer（真实 Quart/hypercorn，127.0.0.1 随机端口）
        → Dispatcher（真实并发控制）
        → JarvisClient（真实 aiohttp）
        → 假 Jarvis HTTP 服务（127.0.0.1 随机端口）

除了"模型"是假的，其余全是真的。这一层能抓到单元测试抓不到的问题：
头部格式、JSON 编解码、echo 匹配、错误传播。
"""

from __future__ import annotations

import asyncio
import json
import socket

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from JARVIS_qq_adapter.config import (
    AppConfig,
    BehaviorConfig,
    JarvisConfig,
    ServerConfig,
)
from JARVIS_qq_adapter.dispatcher import Dispatcher
from JARVIS_qq_adapter.JARVIS_client import JarvisClient
from JARVIS_qq_adapter.server import QQServer

TOKEN = "YOUR_ONEBOT_ACCESS_TOKEN"


# --------------------------------------------------------------------------- #
# 假 Jarvis
# --------------------------------------------------------------------------- #


class FakeBrain:
    """记录请求并返回固定回复的假 Jarvis。"""

    def __init__(self, reply: str = "这是 Jarvis 的回复") -> None:
        self.reply = reply
        self.requests: list[dict] = []
        self.fail_status: int | None = None

    async def chat(self, request: web.Request) -> web.Response:
        body = await request.json()
        self.requests.append(body)
        if self.fail_status is not None:
            return web.Response(status=self.fail_status, text="down")
        return web.json_response(
            {"reply": self.reply, "executed": False, "task_id": "t-1",
             "elapsed_ms": 42}
        )

    async def health(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "version": "0.1.0",
                                  "model": "fake", "persona": "main"})


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def wait_port(port: int, timeout: float = 10.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        try:
            _, w = await asyncio.open_connection("127.0.0.1", port)
            w.close()
            await w.wait_closed()
            return
        except OSError:
            await asyncio.sleep(0.05)
    raise TimeoutError(f"端口 {port} 未就绪")


# --------------------------------------------------------------------------- #
# 整合 harness
# --------------------------------------------------------------------------- #


class EndToEnd:
    def __init__(self, *, reply: str = "这是 Jarvis 的回复",
                 behavior: BehaviorConfig | None = None,
                 fail_status: int | None = None) -> None:
        self.brain = FakeBrain(reply)
        self.brain.fail_status = fail_status
        self.ws_port = free_port()
        self.behavior = behavior or BehaviorConfig()
        self.port = self.ws_port

        self._JARVIS_server: TestServer | None = None
        self._ws_task: asyncio.Task | None = None
        self._shutdown = asyncio.Event()
        self.server: QQServer | None = None
        self.dispatcher: Dispatcher | None = None
        self.Jarvis: JarvisClient | None = None
        self.actions: list[dict] = []

    async def start(self) -> None:
        app = web.Application()
        app.router.add_post("/v1/chat", self.brain.chat)
        app.router.add_get("/v1/health", self.brain.health)
        self._JARVIS_server = TestServer(app)
        await self._JARVIS_server.start_server()
        base = str(self._JARVIS_server.make_url("")).rstrip("/")

        cfg = AppConfig(
            server=ServerConfig(
                bind="127.0.0.1", port=self.ws_port, path="/ws", access_token=TOKEN
            ),
            Jarvis=JarvisConfig(
                base_url=base,
                timeout_seconds=10.0,
                connect_timeout_seconds=2.0,
                max_retries=1,
                retry_backoff=(0.0,),
            ),
            behavior=self.behavior,
        )

        self.Jarvis = JarvisClient(cfg.Jarvis)
        self.server = QQServer(cfg, on_event=self._route)
        self.dispatcher = Dispatcher(
            behavior=cfg.behavior,
            backend=self.Jarvis,
            sender=self.server,
        )

        self._ws_task = asyncio.create_task(
            self.server.server_app.run_task(
                host="127.0.0.1",
                port=self.ws_port,
                shutdown_trigger=self._shutdown.wait,
            )
        )
        await wait_port(self.ws_port)

    async def _route(self, payload: dict) -> None:
        assert self.server is not None
        assert self.dispatcher is not None
        post_type = payload.get("post_type")
        if post_type == "message":
            await self.dispatcher.handle_event(payload)
        elif post_type == "meta_event":
            self.server.log_meta(payload)

    async def stop(self) -> None:
        if self.server is not None:
            await self.server.shutdown()
        self._shutdown.set()
        if self._ws_task is not None:
            try:
                await asyncio.wait_for(self._ws_task, timeout=10)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._ws_task.cancel()
        if self.Jarvis is not None:
            await self.Jarvis.close()
        if self._JARVIS_server is not None:
            await self._JARVIS_server.close()


@pytest.fixture
async def e2e():
    h = EndToEnd()
    await h.start()
    try:
        yield h
    finally:
        await h.stop()


def headers(self_id: int = 424242) -> dict:
    return {
        "X-Self-ID": str(self_id),
        "X-Client-Role": "universal",
        "Authorization": f"Bearer {TOKEN}",
    }


async def drive(
    ws: aiohttp.ClientWebSocketResponse,
    *,
    expect_sends: int = 1,
    timeout: float = 8.0,
) -> list[dict]:
    """接收 ``expect_sends`` 个 send_msg 并回包，返回收到的 action 列表。"""
    actions: list[dict] = []
    for _ in range(expect_sends):
        msg = await asyncio.wait_for(ws.receive(), timeout=timeout)
        if msg.type is not aiohttp.WSMsgType.TEXT:
            break
        action = json.loads(msg.data)
        actions.append(action)
        await ws.send_json(
            {"status": "ok", "retcode": 0, "data": {"message_id": 1},
             "echo": action["echo"]}
        )
    return actions


async def drain(
    ws: aiohttp.ClientWebSocketResponse,
    *,
    idle: float = 0.8,
    max_msgs: int = 20,
) -> list[dict]:
    """一直收 send_msg 直到安静 ``idle`` 秒。用于段数不确定的场景。"""
    actions: list[dict] = []
    while len(actions) < max_msgs:
        try:
            msg = await asyncio.wait_for(ws.receive(), timeout=idle)
        except asyncio.TimeoutError:
            break
        if msg.type is not aiohttp.WSMsgType.TEXT:
            break
        action = json.loads(msg.data)
        actions.append(action)
        await ws.send_json(
            {"status": "ok", "retcode": 0, "data": {"message_id": 1},
             "echo": action["echo"]}
        )
    return actions


# --------------------------------------------------------------------------- #
# 用例
# --------------------------------------------------------------------------- #


async def test_private_message_full_roundtrip(e2e: EndToEnd) -> None:
    async with aiohttp.ClientSession() as s:
        async with s.ws_connect(f"http://127.0.0.1:{e2e.port}/ws",
                                headers=headers()) as ws:
            for _ in range(300):
                if e2e.server and e2e.server.connection_count > 0:
                    break
                await asyncio.sleep(0.01)

            await ws.send_json(
                {
                    "post_type": "message",
                    "message_type": "private",
                    "sub_type": "friend",
                    "self_id": 424242,
                    "user_id": 10001,
                    "message_id": 5,
                    "message": [{"type": "text", "data": {"text": "你好"}}],
                    "sender": {"user_id": 10001, "nickname": "小明"},
                }
            )
            actions = await drive(ws, expect_sends=1)

    # Jarvis 收到了正确的契约
    assert len(e2e.brain.requests) == 1
    req = e2e.brain.requests[0]
    assert req["session_id"] == "qq:private:10001"
    assert req["text"] == "你好"
    assert req["user_id"] == "10001"
    assert req["platform"] == "qq"

    # QQ 侧收到了回复
    assert len(actions) == 1
    assert actions[0]["action"] == "send_msg"
    assert actions[0]["params"]["message_type"] == "private"
    assert actions[0]["params"]["user_id"] == 10001
    assert actions[0]["params"]["message"][0]["data"]["text"] == "这是 Jarvis 的回复"


async def test_group_at_message_roundtrip(e2e: EndToEnd) -> None:
    async with aiohttp.ClientSession() as s:
        async with s.ws_connect(f"http://127.0.0.1:{e2e.port}/ws",
                                headers=headers()) as ws:
            for _ in range(300):
                if e2e.server and e2e.server.connection_count > 0:
                    break
                await asyncio.sleep(0.01)

            await ws.send_json(
                {
                    "post_type": "message",
                    "message_type": "group",
                    "sub_type": "normal",
                    "self_id": 424242,
                    "user_id": 10001,
                    "group_id": 888888,
                    "message_id": 6,
                    "message": [
                        {"type": "at",
                         "data": {"qq": "424242", "name": "小助手"}},
                        {"type": "text", "data": {"text": " 今天天气"}},
                    ],
                    "sender": {"user_id": 10001, "nickname": "小明",
                               "card": "张三"},
                }
            )
            actions = await drive(ws, expect_sends=1)

    req = e2e.brain.requests[0]
    assert req["session_id"] == "qq:group:888888"
    # 群聊必须带发言者前缀，否则 Jarvis 不知道谁在说话
    assert req["text"] == "[张三(10001)] @小助手 今天天气"

    assert actions[0]["params"]["message_type"] == "group"
    assert actions[0]["params"]["group_id"] == 888888


async def test_group_message_without_at_is_ignored(e2e: EndToEnd) -> None:
    async with aiohttp.ClientSession() as s:
        async with s.ws_connect(f"http://127.0.0.1:{e2e.port}/ws",
                                headers=headers()) as ws:
            for _ in range(300):
                if e2e.server and e2e.server.connection_count > 0:
                    break
                await asyncio.sleep(0.01)

            await ws.send_json(
                {
                    "post_type": "message",
                    "message_type": "group",
                    "self_id": 424242,
                    "user_id": 10001,
                    "group_id": 888888,
                    "message": [{"type": "text", "data": {"text": "闲聊内容"}}],
                    "sender": {"user_id": 10001, "nickname": "小明"},
                }
            )
            # 等一会儿，确认什么都没发生
            await asyncio.sleep(0.8)

    assert e2e.brain.requests == []
    assert e2e.dispatcher is not None
    assert e2e.dispatcher.stats.skipped == 1


async def test_group_prefix_message_roundtrip(e2e: EndToEnd) -> None:
    async with aiohttp.ClientSession() as s:
        async with s.ws_connect(f"http://127.0.0.1:{e2e.port}/ws",
                                headers=headers()) as ws:
            for _ in range(300):
                if e2e.server and e2e.server.connection_count > 0:
                    break
                await asyncio.sleep(0.01)

            await ws.send_json(
                {
                    "post_type": "message",
                    "message_type": "group",
                    "self_id": 424242,
                    "user_id": 10001,
                    "group_id": 888888,
                    "message": [{"type": "text", "data": {"text": "/讲个笑话"}}],
                    "sender": {"user_id": 10001, "nickname": "小明",
                               "card": "张三"},
                }
            )
            await drive(ws, expect_sends=1)

    assert e2e.brain.requests[0]["text"] == "[张三(10001)] 讲个笑话"


async def test_long_reply_is_segmented_over_ws() -> None:
    long_reply = "".join(f"第{i}句话内容比较长一些。" for i in range(120))  # >1500
    h = EndToEnd(reply=long_reply)
    await h.start()
    try:
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(f"http://127.0.0.1:{h.port}/ws",
                                    headers=headers()) as ws:
                for _ in range(300):
                    if h.server and h.server.connection_count > 0:
                        break
                    await asyncio.sleep(0.01)

                await ws.send_json(
                    {
                        "post_type": "message",
                        "message_type": "private",
                        "self_id": 424242,
                        "user_id": 10001,
                        "message": [{"type": "text", "data": {"text": "长回复"}}],
                    }
                )
                actions = await drain(ws)
    finally:
        await h.stop()

    texts = [a["params"]["message"][0]["data"]["text"] for a in actions]
    assert len(texts) >= 2
    assert all(len(t) <= 1500 for t in texts)
    # 每段都断在句号处
    for t in texts[:-1]:
        assert t.endswith("。")


async def test_backend_failure_sends_nothing() -> None:
    h = EndToEnd(fail_status=500)
    await h.start()
    try:
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(f"http://127.0.0.1:{h.port}/ws",
                                    headers=headers()) as ws:
                for _ in range(300):
                    if h.server and h.server.connection_count > 0:
                        break
                    await asyncio.sleep(0.01)

                await ws.send_json(
                    {
                        "post_type": "message",
                        "message_type": "private",
                        "self_id": 424242,
                        "user_id": 10001,
                        "message": [{"type": "text", "data": {"text": "会失败"}}],
                    }
                )
                # 等待重试（1 次）走完
                await asyncio.sleep(1.5)
                assert not ws.closed, "后端失败不应断连"

                # 连接仍然可用：再发一条正常消息（mock 仍 500，但连接要活着）
                await ws.send_json(
                    {"post_type": "meta_event", "meta_event_type": "heartbeat",
                     "self_id": 424242, "status": {"online": True}}
                )
                await asyncio.sleep(0.2)
                assert not ws.closed
    finally:
        await h.stop()

    assert h.dispatcher is not None
    assert h.dispatcher.stats.failed >= 1
    assert h.dispatcher.stats.sent_segments == 0


async def test_two_napcat_accounts_do_not_cross_talk() -> None:
    """两个账号同时连，各自发的消息必须从各自的连接回。"""
    h = EndToEnd()
    await h.start()
    try:
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(f"http://127.0.0.1:{h.port}/ws",
                                    headers=headers(111)) as ws1:
                async with s.ws_connect(f"http://127.0.0.1:{h.port}/ws",
                                        headers=headers(222)) as ws2:
                    for _ in range(300):
                        if h.server and h.server.connection_count >= 2:
                            break
                        await asyncio.sleep(0.01)

                    # 只有 ws1 发消息
                    await ws1.send_json(
                        {
                            "post_type": "message",
                            "message_type": "private",
                            "self_id": 111,
                            "user_id": 10001,
                            "message": [{"type": "text",
                                         "data": {"text": "只回 111"}}],
                        }
                    )
                    actions = await drive(ws1, expect_sends=1)

                    assert len(actions) == 1
                    # ws2 上不该有任何 send_msg
                    with pytest.raises(asyncio.TimeoutError):
                        await asyncio.wait_for(ws2.receive(), timeout=0.6)
    finally:
        await h.stop()


async def test_invalid_json_does_not_break_stream(e2e: EndToEnd) -> None:
    async with aiohttp.ClientSession() as s:
        async with s.ws_connect(f"http://127.0.0.1:{e2e.port}/ws",
                                headers=headers()) as ws:
            for _ in range(300):
                if e2e.server and e2e.server.connection_count > 0:
                    break
                await asyncio.sleep(0.01)

            await ws.send_str("{坏数据")
            await asyncio.sleep(0.2)
            assert not ws.closed

            await ws.send_json(
                {
                    "post_type": "message",
                    "message_type": "private",
                    "self_id": 424242,
                    "user_id": 10001,
                    "message": [{"type": "text", "data": {"text": "坏了之后"}}],
                }
            )
            await drive(ws, expect_sends=1)

    assert e2e.brain.requests[0]["text"] == "坏了之后"


async def test_health_probe_via_client(e2e: EndToEnd) -> None:
    """适配器启动时的探活逻辑。"""
    assert e2e.Jarvis is not None
    health = await e2e.Jarvis.health()
    assert health.ok is True
    assert health.version == "0.1.0"
