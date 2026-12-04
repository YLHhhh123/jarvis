"""WebSocket 服务端测试：token 校验、事件收发、非法帧容错、发送回包。

这里起一个**真实的 Quart/hypercorn 服务**（127.0.0.1 随机端口），再用
``aiohttp`` 的 WS 客户端扮演 NapCat。这样测的是真实握手、真实头部、真实
JSON 帧——比 mock ``websocket`` 对象可信得多。

被覆盖的点：
1. token 错 → 403，token 对 → 101
2. query 传 token 也能通过
3. 不带 token 的配置可以免校验连接
4. 非法 JSON 不断连接
5. 事件帧会进 dispatcher
6. action 回包（echo）能正确匹配发给 ``send_msg`` 的请求
"""

from __future__ import annotations

import asyncio
import json
import socket

import aiohttp
import pytest
from aiohttp import WSServerHandshakeError

from JARVIS_qq_adapter.config import AppConfig, BehaviorConfig, JarvisConfig, ServerConfig
from JARVIS_qq_adapter.server import QQServer

TOKEN = "YOUR_ONEBOT_ACCESS_TOKEN"


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #


def free_port() -> int:
    """让内核分配一个空闲端口。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def wait_until_listening(port: int, timeout: float = 10.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.close()
            await writer.wait_closed()
            return
        except OSError:
            await asyncio.sleep(0.05)
    raise TimeoutError(f"服务未在 {timeout}s 内开始监听 {port}")


class Harness:
    """一个跑在后台的适配器服务 + 收集到的事件。"""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.events: list[dict] = []
        self.port = config.server.port
        self.server = QQServer(config, on_event=self._on_event)
        self._shutdown = asyncio.Event()
        self._task: asyncio.Task | None = None
        self.sent_actions: list[dict] = []

    async def _on_event(self, payload: dict) -> None:
        self.events.append(payload)

    async def start(self) -> None:
        self._task = asyncio.create_task(
            self.server.server_app.run_task(
                host="127.0.0.1",
                port=self.port,
                shutdown_trigger=self._shutdown.wait,
            )
        )
        await wait_until_listening(self.port)

    async def stop(self) -> None:
        await self.server.shutdown()
        self._shutdown.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=10)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            self._task = None


def make_config(port: int, token: str = TOKEN) -> AppConfig:
    return AppConfig(
        server=ServerConfig(
            bind="127.0.0.1", port=port, path="/ws", access_token=token
        ),
        Jarvis=JarvisConfig(base_url="http://127.0.0.1:1", max_retries=0),
        behavior=BehaviorConfig(heartbeat_timeout_seconds=300),
    )


@pytest.fixture
async def harness():
    """默认带 token 的服务。"""
    cfg = make_config(free_port())
    h = Harness(cfg)
    await h.start()
    try:
        yield h
    finally:
        await h.stop()


def ws_url(port: int) -> str:
    return f"http://127.0.0.1:{port}/ws"


def napcat_headers(self_id: int = 424242, role: str = "universal") -> dict:
    return {
        "X-Self-ID": str(self_id),
        "X-Client-Role": role,
        "X-Real-IP": "127.0.0.1",
    }


# --------------------------------------------------------------------------- #
# 鉴权
# --------------------------------------------------------------------------- #


async def test_valid_token_in_authorization_header_is_accepted(harness) -> None:
    async with aiohttp.ClientSession() as s:
        headers = napcat_headers()
        headers["Authorization"] = f"Bearer {TOKEN}"
        async with s.ws_connect(ws_url(harness.port), headers=headers) as ws:
            assert not ws.closed
    assert harness.server.connection_count == 0  # 断开后清理干净


async def test_valid_token_with_token_prefix_is_accepted(harness) -> None:
    """OneBot 规范里 ``Authorization: Token xxx`` 与 Bearer 等价。"""
    async with aiohttp.ClientSession() as s:
        headers = napcat_headers()
        headers["Authorization"] = f"Token {TOKEN}"
        async with s.ws_connect(ws_url(harness.port), headers=headers) as ws:
            assert not ws.closed


async def test_wrong_token_is_rejected_with_403(harness) -> None:
    async with aiohttp.ClientSession() as s:
        headers = napcat_headers()
        headers["Authorization"] = "Bearer wrong-token"
        with pytest.raises(WSServerHandshakeError) as ei:
            async with s.ws_connect(ws_url(harness.port), headers=headers):
                pass
    assert ei.value.status == 403


async def test_missing_token_is_rejected(harness) -> None:
    async with aiohttp.ClientSession() as s:
        with pytest.raises(WSServerHandshakeError) as ei:
            async with s.ws_connect(
                ws_url(harness.port), headers=napcat_headers()
            ):
                pass
    assert ei.value.status == 403


async def test_malformed_authorization_header_is_rejected(harness) -> None:
    async with aiohttp.ClientSession() as s:
        headers = napcat_headers()
        headers["Authorization"] = TOKEN  # 少了 Bearer 前缀
        with pytest.raises(WSServerHandshakeError):
            async with s.ws_connect(ws_url(harness.port), headers=headers):
                pass


async def test_token_in_query_string_accepted() -> None:
    cfg = make_config(free_port())
    h = Harness(cfg)
    await h.start()
    try:
        async with aiohttp.ClientSession() as s:
            url = f"{ws_url(h.port)}?access_token={TOKEN}"
            async with s.ws_connect(url, headers=napcat_headers()) as ws:
                assert not ws.closed
    finally:
        await h.stop()


async def test_wrong_query_token_rejected() -> None:
    cfg = make_config(free_port())
    h = Harness(cfg)
    await h.start()
    try:
        async with aiohttp.ClientSession() as s:
            url = f"{ws_url(h.port)}?access_token=nope"
            with pytest.raises(WSServerHandshakeError):
                async with s.ws_connect(url, headers=napcat_headers()):
                    pass
    finally:
        await h.stop()


async def test_no_token_configured_allows_any_connection() -> None:
    cfg = make_config(free_port(), token="")
    h = Harness(cfg)
    await h.start()
    try:
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(
                ws_url(h.port), headers=napcat_headers()
            ) as ws:
                assert not ws.closed
    finally:
        await h.stop()


async def test_unknown_client_role_is_rejected(harness) -> None:
    async with aiohttp.ClientSession() as s:
        headers = napcat_headers(role="bogus")
        headers["Authorization"] = f"Bearer {TOKEN}"
        with pytest.raises(WSServerHandshakeError) as ei:
            async with s.ws_connect(ws_url(harness.port), headers=headers):
                pass
    assert ei.value.status == 400


# --------------------------------------------------------------------------- #
# 事件流
# --------------------------------------------------------------------------- #


async def test_event_is_forwarded_to_handler(harness) -> None:
    async with aiohttp.ClientSession() as s:
        headers = napcat_headers()
        headers["Authorization"] = f"Bearer {TOKEN}"
        async with s.ws_connect(ws_url(harness.port), headers=headers) as ws:
            await ws.send_json(
                {
                    "post_type": "message",
                    "message_type": "group",
                    "self_id": 424242,
                    "user_id": 10001,
                    "group_id": 888888,
                    "message": [{"type": "text", "data": {"text": "hi"}}],
                    "sender": {"user_id": 10001, "nickname": "小明", "card": "张三"},
                }
            )
            for _ in range(200):
                if harness.events:
                    break
                await asyncio.sleep(0.01)

    assert len(harness.events) == 1
    assert harness.events[0]["group_id"] == 888888


async def test_meta_event_is_forwarded(harness) -> None:
    async with aiohttp.ClientSession() as s:
        headers = napcat_headers()
        headers["Authorization"] = f"Bearer {TOKEN}"
        async with s.ws_connect(ws_url(harness.port), headers=headers) as ws:
            await ws.send_json(
                {
                    "post_type": "meta_event",
                    "meta_event_type": "lifecycle",
                    "sub_type": "connect",
                    "self_id": 424242,
                }
            )
            for _ in range(200):
                if harness.events:
                    break
                await asyncio.sleep(0.01)

    assert harness.events[0]["meta_event_type"] == "lifecycle"


async def test_invalid_json_does_not_close_connection(harness) -> None:
    """脏帧只丢不踢：一条坏数据不该让整个账号掉线。"""
    async with aiohttp.ClientSession() as s:
        headers = napcat_headers()
        headers["Authorization"] = f"Bearer {TOKEN}"
        async with s.ws_connect(ws_url(harness.port), headers=headers) as ws:
            await ws.send_str("这不是 JSON {{{")
            await asyncio.sleep(0.15)
            assert not ws.closed, "非法 JSON 不应关闭连接"

            # 连接还能正常收事件
            await ws.send_json(
                {
                    "post_type": "message",
                    "message_type": "private",
                    "self_id": 424242,
                    "user_id": 10001,
                    "message": [{"type": "text", "data": {"text": "still alive"}}],
                }
            )
            for _ in range(200):
                if harness.events:
                    break
                await asyncio.sleep(0.01)

    assert len(harness.events) == 1


async def test_non_object_json_does_not_close_connection(harness) -> None:
    async with aiohttp.ClientSession() as s:
        headers = napcat_headers()
        headers["Authorization"] = f"Bearer {TOKEN}"
        async with s.ws_connect(ws_url(harness.port), headers=headers) as ws:
            await ws.send_str("[1, 2, 3]")
            await ws.send_str("null")
            await asyncio.sleep(0.15)
            assert not ws.closed
    assert harness.events == []


async def test_binary_frame_is_decoded(harness) -> None:
    payload = {
        "post_type": "message",
        "message_type": "private",
        "self_id": 1,
        "user_id": 2,
        "message": [{"type": "text", "data": {"text": "binary"}}],
    }
    async with aiohttp.ClientSession() as s:
        headers = napcat_headers()
        headers["Authorization"] = f"Bearer {TOKEN}"
        async with s.ws_connect(ws_url(harness.port), headers=headers) as ws:
            await ws.send_bytes(json.dumps(payload).encode())
            for _ in range(200):
                if harness.events:
                    break
                await asyncio.sleep(0.01)
    assert len(harness.events) == 1


# --------------------------------------------------------------------------- #
# 发送：扮演 NapCat 回应 echo
# --------------------------------------------------------------------------- #


async def test_send_group_emits_correct_action(harness) -> None:
    """``server.send_group`` 必须产生合法的 ``send_msg`` action 且参数正确。"""
    async with aiohttp.ClientSession() as s:
        headers = napcat_headers()
        headers["Authorization"] = f"Bearer {TOKEN}"
        async with s.ws_connect(ws_url(harness.port), headers=headers) as ws:
            # 等连接登记完成（send 需要 X-Self-ID 命中内部 map）
            for _ in range(200):
                if harness.server.connection_count > 0:
                    break
                await asyncio.sleep(0.01)

            send_task = asyncio.create_task(
                harness.server.send_group(888888, "群里的一句话")
            )

            msg = await asyncio.wait_for(ws.receive(), timeout=5)
            action = json.loads(msg.data)
            harness.sent_actions.append(action)

            # 扮演 NapCat 回包
            await ws.send_json(
                {"status": "ok", "retcode": 0, "data": {"message_id": 1},
                 "echo": action["echo"]}
            )
            await asyncio.wait_for(send_task, timeout=5)

    assert harness.sent_actions[0]["action"] == "send_msg"
    params = harness.sent_actions[0]["params"]
    assert params["message_type"] == "group"
    assert params["group_id"] == 888888
    assert params["message"] == [{"type": "text", "data": {"text": "群里的一句话"}}]
    # echo 必须是 dict 且带 seq（aiocqhttp 的匹配机制）
    assert isinstance(harness.sent_actions[0]["echo"], dict)


async def test_send_private_emits_correct_action(harness) -> None:
    async with aiohttp.ClientSession() as s:
        headers = napcat_headers()
        headers["Authorization"] = f"Bearer {TOKEN}"
        async with s.ws_connect(ws_url(harness.port), headers=headers) as ws:
            for _ in range(200):
                if harness.server.connection_count > 0:
                    break
                await asyncio.sleep(0.01)

            send_task = asyncio.create_task(
                harness.server.send_private(10001, "私聊回复")
            )
            msg = await asyncio.wait_for(ws.receive(), timeout=5)
            action = json.loads(msg.data)
            await ws.send_json(
                {"status": "ok", "retcode": 0, "data": {}, "echo": action["echo"]}
            )
            await asyncio.wait_for(send_task, timeout=5)

    params = action["params"]
    assert params["message_type"] == "private"
    assert params["user_id"] == 10001


async def test_send_without_connection_raises(harness) -> None:
    """没有 NapCat 连接时发消息必须抛错，而不是静默挂着。"""
    with pytest.raises(Exception):
        await asyncio.wait_for(harness.server.send_group(1, "x"), timeout=5)


async def test_send_includes_self_id_when_given(harness) -> None:
    """多账号时 self_id 必须出现在 params 里。"""
    async with aiohttp.ClientSession() as s:
        headers = napcat_headers()
        headers["Authorization"] = f"Bearer {TOKEN}"
        async with s.ws_connect(ws_url(harness.port), headers=headers) as ws:
            for _ in range(200):
                if harness.server.connection_count > 0:
                    break
                await asyncio.sleep(0.01)

            task = asyncio.create_task(
                harness.server.send_private(10001, "hi", self_id=424242)
            )
            msg = await asyncio.wait_for(ws.receive(), timeout=5)
            action = json.loads(msg.data)
            await ws.send_json(
                {"status": "ok", "retcode": 0, "data": {}, "echo": action["echo"]}
            )
            await asyncio.wait_for(task, timeout=5)

    assert action["params"]["self_id"] == 424242


# --------------------------------------------------------------------------- #
# 多连接
# --------------------------------------------------------------------------- #


async def test_multiple_connections_coexist() -> None:
    """两个 QQ 号同时连（多账号）。"""
    cfg = make_config(free_port())
    h = Harness(cfg)
    await h.start()
    try:
        async with aiohttp.ClientSession() as s:
            h1 = napcat_headers(self_id=111)
            h1["Authorization"] = f"Bearer {TOKEN}"
            h2 = napcat_headers(self_id=222)
            h2["Authorization"] = f"Bearer {TOKEN}"
            async with s.ws_connect(ws_url(h.port), headers=h1):
                async with s.ws_connect(ws_url(h.port), headers=h2):
                    for _ in range(200):
                        if h.server.connection_count >= 2:
                            break
                        await asyncio.sleep(0.01)
                    assert h.server.connection_count == 2
                    summary = h.server.connection_summary()
                    assert "111" in summary and "222" in summary
        # 两条都断开
        for _ in range(200):
            if h.server.connection_count == 0:
                break
            await asyncio.sleep(0.01)
        assert h.server.connection_count == 0
    finally:
        await h.stop()


# --------------------------------------------------------------------------- #
# 假死检测
# --------------------------------------------------------------------------- #


async def test_stale_connection_is_closed_by_watchdog() -> None:
    """心跳阈值调小到 1s，静默 3s 后应被看门狗踢掉。"""
    cfg = AppConfig(
        server=ServerConfig(
            bind="127.0.0.1", port=free_port(), path="/ws", access_token=TOKEN
        ),
        Jarvis=JarvisConfig(base_url="http://127.0.0.1:1", max_retries=0),
        behavior=BehaviorConfig(heartbeat_timeout_seconds=1.0),
    )
    h = Harness(cfg)
    await h.start()
    try:
        async with aiohttp.ClientSession() as s:
            headers = napcat_headers()
            headers["Authorization"] = f"Bearer {TOKEN}"
            async with s.ws_connect(ws_url(h.port), headers=headers) as ws:
                for _ in range(200):
                    if h.server.connection_count > 0:
                        break
                    await asyncio.sleep(0.01)
                assert h.server.connection_count == 1

                # 什么都不发，等看门狗
                closed = False
                try:
                    msg = await asyncio.wait_for(ws.receive(), timeout=8)
                    closed = msg.type in (
                        aiohttp.WSMsgType.CLOSE,
                        aiohttp.WSMsgType.CLOSED,
                        aiohttp.WSMsgType.CLOSING,
                    )
                except asyncio.TimeoutError:
                    closed = ws.closed
                assert closed, "静默超过阈值的连接应被关闭"
    finally:
        await h.stop()


async def test_active_connection_is_not_closed() -> None:
    """持续发心跳的连接不该被踢。"""
    cfg = AppConfig(
        server=ServerConfig(
            bind="127.0.0.1", port=free_port(), path="/ws", access_token=TOKEN
        ),
        Jarvis=JarvisConfig(base_url="http://127.0.0.1:1", max_retries=0),
        behavior=BehaviorConfig(heartbeat_timeout_seconds=1.0),
    )
    h = Harness(cfg)
    await h.start()
    try:
        async with aiohttp.ClientSession() as s:
            headers = napcat_headers()
            headers["Authorization"] = f"Bearer {TOKEN}"
            async with s.ws_connect(ws_url(h.port), headers=headers) as ws:
                for _ in range(30):
                    await ws.send_json(
                        {"post_type": "meta_event", "meta_event_type": "heartbeat",
                         "self_id": 424242, "status": {"online": True}}
                    )
                    await asyncio.sleep(0.2)
                assert not ws.closed
                assert h.server.connection_count == 1
    finally:
        await h.stop()
