"""Jarvis 客户端测试：超时、重试、4xx 不重试。

用 ``aiohttp.test_utils`` 起一个真实的本地 HTTP 服务来充当 Jarvis。
比 mock ``aiohttp.ClientSession`` 更可信：超时行为、连接复用、JSON 编解码
都是真的。所有请求都走 127.0.0.1 的临时端口，不产生外部流量。
"""

from __future__ import annotations

import asyncio
import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from jarvis_qq_adapter.config import JarvisConfig
from jarvis_qq_adapter.jarvis_client import (
    ChatResult,
    HealthResult,
    JarvisClient,
    JarvisHTTPError,
    JarvisProtocolError,
    JarvisTimeoutError,
    JarvisUnavailableError,
)


# --------------------------------------------------------------------------- #
# 一个可编程的假 Jarvis
# --------------------------------------------------------------------------- #


class FakeJarvis:
    """按预设脚本响应 ``/v1/chat`` 的假服务。

    ``script`` 是动作列表，按顺序消费：
      - ``("ok", payload)``        200 + JSON
      - ``("status", code, body)`` 指定状态码
      - ``("delay", seconds)``     先睡再回 200
      - ``("badjson", raw)``       200 但 body 不是 JSON
    """

    def __init__(self, script: list[tuple]) -> None:
        self.script = list(script)
        self.requests: list[dict] = []
        self.health_calls = 0
        self.health_payload: dict = {"ok": True, "version": "0.1.0",
                                     "model": "test", "persona": "main"}

    async def chat_handler(self, request: web.Request) -> web.Response:
        body = await request.json()
        self.requests.append(body)
        if not self.script:
            return web.json_response({"reply": "默认回复"})
        action = self.script.pop(0)
        kind = action[0]
        if kind == "ok":
            return web.json_response(action[1])
        if kind == "status":
            return web.Response(status=action[1], text=action[2])
        if kind == "delay":
            await asyncio.sleep(action[1])
            return web.json_response({"reply": "迟到的回复"})
        if kind == "badjson":
            return web.Response(text=action[1], content_type="text/plain")
        raise AssertionError(f"未知脚本动作: {action}")

    async def health_handler(self, request: web.Request) -> web.Response:
        self.health_calls += 1
        return web.json_response(self.health_payload)


def _make_app(fake: FakeJarvis) -> web.Application:
    app = web.Application()
    app.router.add_post("/v1/chat", fake.chat_handler)
    app.router.add_get("/v1/health", fake.health_handler)
    return app


@pytest.fixture
async def fake_server():
    """返回 (base_url, fake)。测试结束自动关服务器。"""
    holder: dict = {}

    def build(script: list[tuple]) -> tuple[str, FakeJarvis]:
        fake = FakeJarvis(script)
        holder["fake"] = fake
        return fake  # type: ignore[return-value]

    # 先建一个默认实例；需要自定义脚本的测试自己再建
    fake = FakeJarvis([])
    server = TestServer(_make_app(fake))
    await server.start_server()
    try:
        base = str(server.make_url("")).rstrip("/")
        yield base, fake
    finally:
        await server.close()


def _config(base_url: str, **over: object) -> JarvisConfig:
    kw = {
        "base_url": base_url,
        "timeout_seconds": 5.0,
        "connect_timeout_seconds": 1.0,
        "max_retries": 2,
        "retry_backoff": (0.0, 0.0),  # 测试里不要真等
    }
    kw.update(over)
    return JarvisConfig(**kw)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# 正常路径
# --------------------------------------------------------------------------- #


async def test_chat_success(fake_server) -> None:
    base, fake = fake_server
    fake.script = [
        ("ok", {"reply": "你好呀", "executed": True, "task_id": "t-1",
                "elapsed_ms": 1234})
    ]
    async with JarvisClient(_config(base)) as client:
        result = await client.chat("qq:group:1", "在吗", "10001")

    assert isinstance(result, ChatResult)
    assert result.reply == "你好呀"
    assert result.executed is True
    assert result.task_id == "t-1"
    assert result.elapsed_ms == 1234

    # 请求体符合契约
    assert fake.requests[0] == {
        "session_id": "qq:group:1",
        "text": "在吗",
        "user_id": "10001",
        "platform": "qq",
    }


async def test_chat_minimal_response_uses_defaults(fake_server) -> None:
    base, fake = fake_server
    fake.script = [("ok", {"reply": "only reply"})]
    async with JarvisClient(_config(base)) as client:
        result = await client.chat("s", "t", "u")
    assert result.reply == "only reply"
    assert result.executed is False
    assert result.task_id is None
    assert result.elapsed_ms is None


async def test_chat_non_string_reply_is_coerced(fake_server) -> None:
    base, fake = fake_server
    fake.script = [("ok", {"reply": 123})]
    async with JarvisClient(_config(base)) as client:
        result = await client.chat("s", "t", "u")
    assert result.reply == "123"


async def test_health_ok(fake_server) -> None:
    base, fake = fake_server
    async with JarvisClient(_config(base)) as client:
        health = await client.health()
    assert isinstance(health, HealthResult)
    assert health.ok is True
    assert health.version == "0.1.0"
    assert "ok=True" in health.describe()
    assert fake.health_calls == 1


# --------------------------------------------------------------------------- #
# 重试：5xx 会重试
# --------------------------------------------------------------------------- #


async def test_5xx_is_retried_then_succeeds(fake_server) -> None:
    base, fake = fake_server
    fake.script = [
        ("status", 503, "unavailable"),
        ("ok", {"reply": "第二次成功"}),
    ]
    async with JarvisClient(_config(base, max_retries=2)) as client:
        result = await client.chat("s", "t", "u")

    assert result.reply == "第二次成功"
    assert len(fake.requests) == 2


async def test_5xx_exhausts_retries_and_raises(fake_server) -> None:
    base, fake = fake_server
    fake.script = [
        ("status", 500, "boom-1"),
        ("status", 500, "boom-2"),
        ("status", 500, "boom-3"),
    ]
    async with JarvisClient(_config(base, max_retries=2)) as client:
        with pytest.raises(JarvisHTTPError) as ei:
            await client.chat("s", "t", "u")

    assert ei.value.status == 500
    # max_retries=2 → 总共 3 次尝试
    assert len(fake.requests) == 3


async def test_max_retries_zero_means_single_attempt(fake_server) -> None:
    base, fake = fake_server
    fake.script = [("status", 500, "boom")]
    async with JarvisClient(_config(base, max_retries=0)) as client:
        with pytest.raises(JarvisHTTPError):
            await client.chat("s", "t", "u")
    assert len(fake.requests) == 1


# --------------------------------------------------------------------------- #
# 4xx 绝不重试
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("code", [400, 401, 403, 404, 422])
async def test_4xx_is_not_retried(fake_server, code: int) -> None:
    base, fake = fake_server
    fake.script = [("status", code, "client error")]
    async with JarvisClient(_config(base, max_retries=2)) as client:
        with pytest.raises(JarvisHTTPError) as ei:
            await client.chat("s", "t", "u")

    assert ei.value.status == code
    assert ei.value.retriable is False
    # 关键断言：只发了一次
    assert len(fake.requests) == 1


async def test_4xx_error_is_not_retriable_flag() -> None:
    err = JarvisHTTPError(400, "x", retriable=False)
    assert err.retriable is False
    assert "400" in str(err)


# --------------------------------------------------------------------------- #
# 超时
# --------------------------------------------------------------------------- #


async def test_read_timeout_raises_timeout_error(fake_server) -> None:
    base, fake = fake_server
    fake.script = [("delay", 1.0)]
    cfg = _config(base, timeout_seconds=0.15, max_retries=0)
    async with JarvisClient(cfg) as client:
        with pytest.raises(JarvisTimeoutError):
            await client.chat("s", "t", "u")


async def test_timeout_is_retried(fake_server) -> None:
    """超时属于可重试错误：第一次超时、第二次成功。"""
    base, fake = fake_server
    fake.script = [("delay", 0.6), ("ok", {"reply": "终于"})]
    cfg = _config(base, timeout_seconds=0.2, max_retries=1)
    async with JarvisClient(cfg) as client:
        result = await client.chat("s", "t", "u")
    assert result.reply == "终于"
    assert len(fake.requests) == 2


async def test_connect_failure_raises_unavailable() -> None:
    """连一个必然没人监听的端口。"""
    cfg = _config("http://127.0.0.1:1", connect_timeout_seconds=0.5, max_retries=0)
    async with JarvisClient(cfg) as client:
        with pytest.raises((JarvisUnavailableError, JarvisTimeoutError)):
            await client.chat("s", "t", "u")


# --------------------------------------------------------------------------- #
# 协议错误
# --------------------------------------------------------------------------- #


async def test_non_json_body_raises_protocol_error(fake_server) -> None:
    base, fake = fake_server
    fake.script = [("badjson", "<html>oops</html>")]
    async with JarvisClient(_config(base)) as client:
        with pytest.raises(JarvisProtocolError):
            await client.chat("s", "t", "u")
    # 协议错误不重试
    assert len(fake.requests) == 1


async def test_missing_reply_field_raises_protocol_error(fake_server) -> None:
    base, fake = fake_server
    fake.script = [("ok", {"executed": True})]
    async with JarvisClient(_config(base)) as client:
        with pytest.raises(JarvisProtocolError) as ei:
            await client.chat("s", "t", "u")
    assert "reply" in str(ei.value)
    assert len(fake.requests) == 1


async def test_json_array_top_level_rejected(fake_server) -> None:
    base, fake = fake_server
    fake.script = [("badjson", json.dumps([1, 2, 3]))]
    async with JarvisClient(_config(base)) as client:
        with pytest.raises(JarvisProtocolError):
            await client.chat("s", "t", "u")


# --------------------------------------------------------------------------- #
# 配置与生命周期
# --------------------------------------------------------------------------- #


def test_config_rejects_bad_values() -> None:
    with pytest.raises(ValueError):
        JarvisConfig(timeout_seconds=0)
    with pytest.raises(ValueError):
        JarvisConfig(connect_timeout_seconds=-1)
    with pytest.raises(ValueError):
        JarvisConfig(max_retries=-1)
    with pytest.raises(ValueError):
        JarvisConfig(base_url="")


def test_backoff_sequence() -> None:
    cfg = JarvisConfig(retry_backoff=(0.5, 1.0, 2.0))
    assert cfg.backoff_for(0) == 0.5
    assert cfg.backoff_for(1) == 1.0
    assert cfg.backoff_for(2) == 2.0
    # 超出长度复用最后一个
    assert cfg.backoff_for(5) == 2.0


def test_backoff_empty_is_zero() -> None:
    assert JarvisConfig(retry_backoff=()).backoff_for(0) == 0.0


async def test_base_url_trailing_slash_stripped(fake_server) -> None:
    """配置里写 http://host/ 不能生成 http://host//v1/chat。"""
    base, fake = fake_server
    fake.script = [("ok", {"reply": "x"})]
    cfg = JarvisConfig(base_url=base + "/")
    assert cfg.base_url == base
    async with JarvisClient(cfg) as client:
        await client.chat("s", "t", "u")
    assert len(fake.requests) == 1


async def test_client_context_manager_and_close() -> None:
    cfg = _config("http://127.0.0.1:1")
    client = JarvisClient(cfg)
    await client.close()  # 未打开时 close 不报错

    async with client as c:
        assert c is client
    # 退出后 session 已关
    assert client._session is None


async def test_reuses_session_across_calls(fake_server) -> None:
    base, _ = fake_server
    async with JarvisClient(_config(base)) as client:
        s1 = client._get_session()
        s2 = client._get_session()
        assert s1 is s2
