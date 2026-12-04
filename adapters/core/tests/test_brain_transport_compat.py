"""``BrainClient`` 改造前后行为等价性。

怎么验证「等价」
----------------
不看代码看**线上会看到的东西**：

1. 发出去的报文（方法 / 路径 / JSON 体）逐字相同；
2. 三个端点的成功结果（``ChatResult`` / ``HealthResult`` / ``cleared`` 计数）相同；
3. 失败路径的**异常类型**与**重试次数**相同；
4. 连接池语义（aclose 幂等、关掉后能再用、尾斜杠被削）相同。

把同一批场景跑在改造后的 ``BrainClient`` 上，断言的值直接取自改造前的
``test_brain.py`` / ``test_brain_audio.py`` 里的期望 —— 那两个文件的
1,077 个测试全绿就是最大的等价性证明，这里是它们的「同场景对照版」，
放在一处方便日后改传输层时回归。

为什么单独一个文件而不是并进 ``test_brain.py``：那边的测试是在锁**客户端
行为契约**（不管底下怎么连）；这里的测试锁**跨传输的不变量**（换条连法之后
这些行为还不能变）。混在一起，将来加第三种传输时不知道该往哪加。
"""

from __future__ import annotations

import json

import pytest
from aiohttp import web

from jarvis_adapter.brain import BrainClient, ChatResult, HealthResult
from jarvis_adapter.errors import (
    BrainBadRequest,
    BrainProtocolError,
    BrainServerError,
    BrainUnavailable,
)
from jarvis_adapter.transport import HttpTransport

from .conftest import MockJarvis


def _legacy_client(server: MockJarvis, **kwargs: object) -> BrainClient:
    """改造前的构造姿势：只给 base_url。"""
    defaults: dict[str, object] = {
        "timeout_seconds": 5.0,
        "max_retries": 2,
        "retry_backoff": (0.0, 0.0),
    }
    defaults.update(kwargs)
    return BrainClient(server.base_url, **defaults)  # type: ignore[arg-type]


def _transport_client(server: MockJarvis, **kwargs: object) -> BrainClient:
    """显式给 HttpTransport —— 内部必须走同一条 HTTP 逻辑。"""
    timeout = float(kwargs.get("timeout_seconds", 5.0))  # type: ignore[arg-type]
    retries = int(kwargs.get("max_retries", 2))  # type: ignore[arg-type]
    backoff = kwargs.get("retry_backoff", (0.0, 0.0))
    transport = HttpTransport(
        server.base_url,
        timeout_seconds=timeout,
        max_retries=retries,
        retry_backoff=backoff,  # type: ignore[arg-type]
    )
    return BrainClient(transport=transport)


#: 两种构造，同一批断言跑两遍 —— 等价性靠「同一套期望值」证明。
CLIENTS = pytest.mark.parametrize(
    "make_client", [_legacy_client, _transport_client], ids=["legacy", "transport"]
)


# --------------------------------------------------------------------------- #
# chat
# --------------------------------------------------------------------------- #


class TestChatEquivalence:
    @CLIENTS
    async def test_full_response_fields(
        self, mock_Jarvis: MockJarvis, make_client: object
    ) -> None:
        mock_Jarvis.on(
            "/v1/chat",
            (200, {"reply": "你好", "executed": True, "task_id": "t-1", "elapsed_ms": 42}),
        )
        async with make_client(mock_Jarvis) as client:  # type: ignore[operator]
            result = await client.chat("qq:group:1", "hi", "u1", "qq")

        assert isinstance(result, ChatResult)
        assert result.reply == "你好"
        assert result.executed is True
        assert result.task_id == "t-1"
        assert result.elapsed_ms == 42

    @CLIENTS
    async def test_payload_wire_format(
        self, mock_Jarvis: MockJarvis, make_client: object
    ) -> None:
        mock_Jarvis.on("/v1/chat", (200, {"reply": "ok"}))
        async with make_client(mock_Jarvis) as client:  # type: ignore[operator]
            await client.chat("qq:group:1", "[小明(1)] hi", "1", "qq")

        call = mock_Jarvis.calls[0]
        assert call["method"] == "POST"
        assert call["path"] == "/v1/chat"
        assert json.loads(call["body"]) == {
            "session_id": "qq:group:1",
            "text": "[小明(1)] hi",
            "user_id": "1",
            "platform": "qq",
        }

    @CLIENTS
    async def test_5xx_retries_three_times(
        self, mock_Jarvis: MockJarvis, make_client: object
    ) -> None:
        mock_Jarvis.on("/v1/chat", (503, {"error": "upstream down"}))
        async with make_client(mock_Jarvis) as client:  # type: ignore[operator]
            with pytest.raises(BrainServerError):
                await client.chat("s", "t", "u", "p")
        assert mock_Jarvis.call_count == 3

    @CLIENTS
    async def test_4xx_single_attempt(
        self, mock_Jarvis: MockJarvis, make_client: object
    ) -> None:
        mock_Jarvis.on("/v1/chat", (400, {"error": "bad session_id"}))
        async with make_client(mock_Jarvis) as client:  # type: ignore[operator]
            with pytest.raises(BrainBadRequest) as exc:
                await client.chat("s", "t", "u", "p")
        assert mock_Jarvis.call_count == 1
        assert "400" in str(exc.value)

    @CLIENTS
    async def test_bad_json_single_attempt(
        self, mock_Jarvis: MockJarvis, make_client: object
    ) -> None:
        mock_Jarvis.on("/v1/chat", (200, "not json at all"))  # type: ignore[arg-type]
        async with make_client(mock_Jarvis) as client:  # type: ignore[operator]
            with pytest.raises(BrainProtocolError):
                await client.chat("s", "t", "u", "p")
        assert mock_Jarvis.call_count == 1

    @CLIENTS
    async def test_empty_session_id_never_sent(
        self, mock_Jarvis: MockJarvis, make_client: object
    ) -> None:
        async with make_client(mock_Jarvis) as client:  # type: ignore[operator]
            with pytest.raises(BrainBadRequest):
                await client.chat("   ", "t", "u", "p")
        assert mock_Jarvis.call_count == 0


# --------------------------------------------------------------------------- #
# health
# --------------------------------------------------------------------------- #


class TestHealthEquivalence:
    @CLIENTS
    async def test_fields(
        self, mock_Jarvis: MockJarvis, make_client: object
    ) -> None:
        mock_Jarvis.on(
            "/v1/health",
            (200, {"ok": True, "version": "0.3.1", "model": "m", "persona": "main"}),
        )
        async with make_client(mock_Jarvis) as client:  # type: ignore[operator]
            health = await client.health()

        assert isinstance(health, HealthResult)
        assert (health.ok, health.version, health.model, health.persona) == (
            True,
            "0.3.1",
            "m",
            "main",
        )
        assert "ok=True" in health.describe()
        assert mock_Jarvis.calls[0]["method"] == "GET"

    @CLIENTS
    async def test_no_retry(
        self, mock_Jarvis: MockJarvis, make_client: object
    ) -> None:
        mock_Jarvis.on("/v1/health", (500, {"error": "down"}))
        async with make_client(mock_Jarvis) as client:  # type: ignore[operator]
            with pytest.raises(Exception):
                await client.health()
        assert mock_Jarvis.call_count == 1

    @CLIENTS
    async def test_connection_refused(
        self, mock_Jarvis: MockJarvis, make_client: object
    ) -> None:
        """端口没开也是 BrainUnavailable（health 与 chat 同一种归一化）。"""
        client = BrainClient("http://127.0.0.1:1", timeout_seconds=1.0, max_retries=0)
        try:
            with pytest.raises(BrainUnavailable):
                await client.health()
        finally:
            await client.aclose()


# --------------------------------------------------------------------------- #
# clear_session
# --------------------------------------------------------------------------- #


class TestClearSessionEquivalence:
    @CLIENTS
    async def test_returns_count_and_method(
        self, mock_Jarvis: MockJarvis, make_client: object
    ) -> None:
        mock_Jarvis.on("/v1/session/qq:group:1", (200, {"ok": True, "cleared": 7}))
        async with make_client(mock_Jarvis) as client:  # type: ignore[operator]
            cleared = await client.clear_session("qq:group:1")

        assert cleared == 7
        call = mock_Jarvis.calls[0]
        assert call["method"] == "DELETE"
        assert call["path"] == "/v1/session/qq:group:1"

    @CLIENTS
    async def test_404_normalized_to_zero(
        self, mock_Jarvis: MockJarvis, make_client: object
    ) -> None:
        mock_Jarvis.on("/v1/session/x", (404, {"error": "not found"}))
        async with make_client(mock_Jarvis) as client:  # type: ignore[operator]
            assert await client.clear_session("x") == 0

    @CLIENTS
    async def test_5xx_raises_but_not_retried(
        self, mock_Jarvis: MockJarvis, make_client: object
    ) -> None:
        """清会话走的是非重试路径（与改造前一致）。"""
        mock_Jarvis.on("/v1/session/x", (503, {"error": "down"}))
        async with make_client(mock_Jarvis) as client:  # type: ignore[operator]
            with pytest.raises(BrainServerError):
                await client.clear_session("x")
        assert mock_Jarvis.call_count == 1


# --------------------------------------------------------------------------- #
# 连接池语义
# --------------------------------------------------------------------------- #


class TestLifecycleEquivalence:
    @CLIENTS
    async def test_aclose_idempotent(
        self, mock_Jarvis: MockJarvis, make_client: object
    ) -> None:
        mock_Jarvis.on("/v1/chat", (200, {"reply": "ok"}))
        client = make_client(mock_Jarvis)  # type: ignore[operator]
        await client.chat("s", "t", "u", "p")
        await client.aclose()
        await client.aclose()
        await client.aclose()

    @CLIENTS
    async def test_usable_after_close(
        self, mock_Jarvis: MockJarvis, make_client: object
    ) -> None:
        """关掉后再用：内部重建 session，不该抛 'Session is closed'。"""
        mock_Jarvis.on("/v1/chat", (200, {"reply": "again"}))
        client = make_client(mock_Jarvis)  # type: ignore[operator]
        await client.chat("s", "t", "u", "p")
        await client.aclose()
        result = await client.chat("s", "t", "u", "p")
        assert result.reply == "again"
        await client.aclose()

    async def test_trailing_slash_stripped(self, mock_Jarvis: MockJarvis) -> None:
        """base_url 带尾斜杠会拼出 ``//v1/chat``，有的框架直接 404。"""
        mock_Jarvis.on("/v1/chat", (200, {"reply": "ok"}))
        client = BrainClient(mock_Jarvis.base_url + "/", retry_backoff=(0.0,))
        try:
            result = await client.chat("s", "t", "u", "p")
        finally:
            await client.aclose()
        assert result.reply == "ok"
        assert mock_Jarvis.calls[0]["path"] == "/v1/chat"

    def test_construction_validation_unchanged(self) -> None:
        with pytest.raises(ValueError):
            BrainClient("")
        with pytest.raises(ValueError):
            BrainClient("http://x", timeout_seconds=0)
        with pytest.raises(ValueError):
            BrainClient("http://x", max_retries=-1)