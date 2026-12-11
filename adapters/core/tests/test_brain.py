"""``brain.py``：HTTP 客户端、超时、重试策略。

用真的本地 aiohttp server（``conftest.MockJarvis``）而不是 patch aiohttp 的
内部方法。理由：patch 掉 ``ClientSession.post`` 之后，「超时参数到底
传给谁了」「重试时是不是真的又发了一次请求」这两件事都测不到。
"""

from __future__ import annotations


import pytest
from aiohttp import web

from jarvis_adapter.brain import BrainClient, ChatResult, HealthResult
from jarvis_adapter.errors import (
    BrainBadRequest,
    BrainProtocolError,
    BrainServerError,
    BrainUnavailable,
)

from .conftest import MockJarvis


def _client(server: MockJarvis, **kwargs: object) -> BrainClient:
    defaults: dict[str, object] = {
        "timeout_seconds": 5.0,
        "max_retries": 2,
        "retry_backoff": (0.0, 0.0),  # 测试里不真等
    }
    defaults.update(kwargs)
    return BrainClient(server.base_url, **defaults)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# 成功路径
# --------------------------------------------------------------------------- #


class TestChatSuccess:
    async def test_parses_full_response(self, mock_Jarvis: MockJarvis) -> None:
        mock_Jarvis.on(
            "/v1/chat",
            (200, {"reply": "你好", "executed": True, "task_id": "t-1", "elapsed_ms": 42}),
        )
        async with _client(mock_Jarvis) as client:
            result = await client.chat("qq:group:1", "hi", "u1", "qq")

        assert isinstance(result, ChatResult)
        assert result.reply == "你好"
        assert result.executed is True
        assert result.task_id == "t-1"
        assert result.elapsed_ms == 42

    async def test_parses_minimal_response(self, mock_Jarvis: MockJarvis) -> None:
        """只有 reply 也要能跑：executed/task_id/elapsed_ms 有默认值。"""
        mock_Jarvis.on("/v1/chat", (200, {"reply": "ok"}))
        async with _client(mock_Jarvis) as client:
            result = await client.chat("s", "t", "u", "p")
        assert result.reply == "ok"
        assert result.executed is False
        assert result.task_id is None
        assert result.elapsed_ms == 0

    async def test_sends_expected_payload(self, mock_Jarvis: MockJarvis) -> None:
        mock_Jarvis.on("/v1/chat", (200, {"reply": "ok"}))
        async with _client(mock_Jarvis) as client:
            await client.chat("qq:group:1", "[小明(1)] hi", "1", "qq")

        assert mock_Jarvis.call_count == 1
        call = mock_Jarvis.calls[0]
        assert call["method"] == "POST"
        assert call["path"] == "/v1/chat"
        import json

        body = json.loads(call["body"])
        assert body == {
            "session_id": "qq:group:1",
            "text": "[小明(1)] hi",
            "user_id": "1",
            "platform": "qq",
        }

    async def test_group_id_sent_when_given(self, mock_Jarvis: MockJarvis) -> None:
        """群聊时 `group_id` 要真的进请求体。

        # 为什么这条必须存在

        「按群白黑名单」类插件（`group-llm-guard` / `session-gate` /
        `feature-toggle`）的判定完全依赖这个字段。它断了不会报错 ——
        只会让那些插件永远走「不知道是哪个群」的降级分支，
        表现为「配置了白名单但不生效」。
        """
        mock_Jarvis.on("/v1/chat", (200, {"reply": "ok"}))
        async with _client(mock_Jarvis) as client:
            await client.chat("qq:group:123", "hi", "1", "qq", group_id="123")

        import json

        body = json.loads(mock_Jarvis.calls[0]["body"])
        assert body["group_id"] == "123"
        # 其余字段不受影响
        assert body["session_id"] == "qq:group:123"
        assert body["platform"] == "qq"

    async def test_group_id_omitted_when_empty(self, mock_Jarvis: MockJarvis) -> None:
        """私聊时**不带**这个键，而不是带一个空串。

        # 为什么要区分「不传」和「传空」

        内核那边是 `#[serde(default)] group_id: String`，空串与缺失
        都会解成同一个值。但**协议语义**不同：缺失 = 「没有群信息」，
        空串 = 「有一个 id 为空的群」。前者让插件走「不知道」分支，
        后者会让 `group_id.is_empty()` 这类判定误以为是「在群里但没有号」。

        省掉这个键还有一个实际好处：私聊占多数，payload 少一个字段。
        """
        mock_Jarvis.on("/v1/chat", (200, {"reply": "ok"}))
        async with _client(mock_Jarvis) as client:
            await client.chat("qq:u1", "hi", "1", "qq")

        import json

        body = json.loads(mock_Jarvis.calls[0]["body"])
        assert "group_id" not in body, f"私聊不该带 group_id: {body}"

    async def test_reply_non_str_coerced(self, mock_Jarvis: MockJarvis) -> None:
        """有的实现会把 reply 塞成数字，宽容转成字符串。"""
        mock_Jarvis.on("/v1/chat", (200, {"reply": 12345}))
        async with _client(mock_Jarvis) as client:
            result = await client.chat("s", "t", "u", "p")
        assert result.reply == "12345"


# --------------------------------------------------------------------------- #
# 失败路径
# --------------------------------------------------------------------------- #


class TestChatFailures:
    async def test_timeout_raises_unavailable(self) -> None:
        """读超时 → BrainUnavailable（4xx/5xx 之外的第三种失败）。"""
        async with MockJarvis() as server:
            server.delay = 1.0

            async def slow(_request: web.Request) -> web.Response:
                return web.json_response({"reply": "too late"})

            server.on("/v1/chat", slow)
            client = BrainClient(
                server.base_url,
                timeout_seconds=0.2,
                max_retries=0,
                retry_backoff=(0.0,),
            )
            try:
                with pytest.raises(BrainUnavailable):
                    await client.chat("s", "t", "u", "p")
            finally:
                await client.aclose()

    async def test_connection_refused_raises_unavailable(self) -> None:
        """端口没开：也是 BrainUnavailable。"""
        client = BrainClient(
            "http://127.0.0.1:1", timeout_seconds=1.0, max_retries=0
        )
        try:
            with pytest.raises(BrainUnavailable):
                await client.chat("s", "t", "u", "p")
        finally:
            await client.aclose()

    async def test_4xx_no_retry(self, mock_Jarvis: MockJarvis) -> None:
        """4xx 说明请求本身写错了，重试没有意义——必须只调一次。"""
        mock_Jarvis.on("/v1/chat", (400, {"error": "bad session_id"}))
        async with _client(mock_Jarvis, max_retries=2) as client:
            with pytest.raises(BrainBadRequest) as exc:
                await client.chat("s", "t", "u", "p")

        assert mock_Jarvis.call_count == 1, f"4xx 不该重试，实际调了 {mock_Jarvis.call_count} 次"
        assert "400" in str(exc.value)

    async def test_404_no_retry(self, mock_Jarvis: MockJarvis) -> None:
        mock_Jarvis.on("/v1/chat", (404, {"error": "nope"}))
        async with _client(mock_Jarvis) as client:
            with pytest.raises(BrainBadRequest):
                await client.chat("s", "t", "u", "p")
        assert mock_Jarvis.call_count == 1

    async def test_5xx_retries_then_raises(self, mock_Jarvis: MockJarvis) -> None:
        """5xx 可重试：max_retries=2 → 总共 3 次尝试。"""
        mock_Jarvis.on("/v1/chat", (503, {"error": "upstream down"}))
        async with _client(mock_Jarvis, max_retries=2) as client:
            with pytest.raises(BrainServerError):
                await client.chat("s", "t", "u", "p")
        assert mock_Jarvis.call_count == 3, f"应为 3 次尝试，实际 {mock_Jarvis.call_count}"

    async def test_5xx_then_success(self, mock_Jarvis: MockJarvis) -> None:
        """前两次 500，第三次成功——结果要正常返回。"""
        state = {"n": 0}

        async def flaky(_request: web.Request) -> web.Response:
            state["n"] += 1
            if state["n"] < 3:
                return web.json_response({"error": "boom"}, status=500)
            return web.json_response({"reply": "finally"})

        mock_Jarvis.on("/v1/chat", flaky)
        async with _client(mock_Jarvis, max_retries=2) as client:
            result = await client.chat("s", "t", "u", "p")

        assert result.reply == "finally"
        assert mock_Jarvis.call_count == 3

    async def test_protocol_error_not_retried(self, mock_Jarvis: MockJarvis) -> None:
        """2xx 但 body 不是 JSON：结构错了，重发不会变对。"""
        mock_Jarvis.on("/v1/chat", (200, "not json at all"))  # type: ignore[arg-type]
        async with _client(mock_Jarvis, max_retries=2) as client:
            with pytest.raises(BrainProtocolError):
                await client.chat("s", "t", "u", "p")
        assert mock_Jarvis.call_count == 1

    async def test_missing_reply_field_is_protocol_error(
        self, mock_Jarvis: MockJarvis
    ) -> None:
        mock_Jarvis.on("/v1/chat", (200, {"executed": True}))
        async with _client(mock_Jarvis) as client:
            with pytest.raises(BrainProtocolError) as exc:
                await client.chat("s", "t", "u", "p")
        assert "reply" in str(exc.value)

    async def test_empty_session_id_rejected_locally(self, mock_Jarvis: MockJarvis) -> None:
        """本地就能判的错不该发出去浪费 RTT。"""
        async with _client(mock_Jarvis) as client:
            with pytest.raises(BrainBadRequest):
                await client.chat("   ", "t", "u", "p")
        assert mock_Jarvis.call_count == 0


# --------------------------------------------------------------------------- #
# health / clear_session / aclose
# --------------------------------------------------------------------------- #


class TestHealth:
    async def test_parses(self, mock_Jarvis: MockJarvis) -> None:
        mock_Jarvis.on(
            "/v1/health",
            (200, {"ok": True, "version": "0.3.1", "model": "m", "persona": "main"}),
        )
        async with _client(mock_Jarvis) as client:
            health = await client.health()

        assert isinstance(health, HealthResult)
        assert health.ok is True
        assert health.version == "0.3.1"
        assert health.model == "m"
        assert health.persona == "main"
        assert "ok=True" in health.describe()

    async def test_no_retry(self, mock_Jarvis: MockJarvis) -> None:
        """探活不重试：失败了调用方自然知道。"""
        mock_Jarvis.on("/v1/health", (500, {"error": "down"}))
        async with _client(mock_Jarvis, max_retries=2) as client:
            with pytest.raises(Exception):
                await client.health()
        assert mock_Jarvis.call_count == 1

    async def test_unavailable(self) -> None:
        client = BrainClient("http://127.0.0.1:1", timeout_seconds=1.0)
        try:
            with pytest.raises(BrainUnavailable):
                await client.health()
        finally:
            await client.aclose()


class TestClearSession:
    async def test_returns_count(self, mock_Jarvis: MockJarvis) -> None:
        mock_Jarvis.on("/v1/session/qq:group:1", (200, {"ok": True, "cleared": 7}))
        async with _client(mock_Jarvis) as client:
            cleared = await client.clear_session("qq:group:1")

        assert cleared == 7
        call = mock_Jarvis.calls[0]
        assert call["method"] == "DELETE"
        assert call["path"] == "/v1/session/qq:group:1"

    async def test_404_returns_zero(self, mock_Jarvis: MockJarvis) -> None:
        """契约：不存在的会话返回 0 而不是 404。这里也归一化成 0。"""
        mock_Jarvis.on("/v1/session/x", (404, {"error": "not found"}))
        async with _client(mock_Jarvis) as client:
            assert await client.clear_session("x") == 0

    async def test_empty_id_rejected(self, mock_Jarvis: MockJarvis) -> None:
        async with _client(mock_Jarvis) as client:
            with pytest.raises(BrainBadRequest):
                await client.clear_session("")
        assert mock_Jarvis.call_count == 0


class TestAclose:
    async def test_idempotent(self, mock_Jarvis: MockJarvis) -> None:
        """aclose 要能重复调用不报错（finally 里兜一次很常见）。"""
        mock_Jarvis.on("/v1/chat", (200, {"reply": "ok"}))
        client = _client(mock_Jarvis)
        await client.chat("s", "t", "u", "p")
        await client.aclose()
        await client.aclose()
        await client.aclose()  # 第三次也不炸

    async def test_usable_after_close(self, mock_Jarvis: MockJarvis) -> None:
        """关掉后再用：内部会重建 session，不该抛 'Session is closed'。"""
        mock_Jarvis.on("/v1/chat", (200, {"reply": "again"}))
        client = _client(mock_Jarvis)
        await client.chat("s", "t", "u", "p")
        await client.aclose()
        result = await client.chat("s", "t", "u", "p")
        assert result.reply == "again"
        await client.aclose()

    async def test_close_without_any_call(self) -> None:
        client = BrainClient("http://127.0.0.1:1")
        await client.aclose()
        await client.aclose()


class TestConstructionValidation:
    def test_reject_empty_base_url(self) -> None:
        with pytest.raises(ValueError):
            BrainClient("")

    def test_reject_bad_timeout(self) -> None:
        with pytest.raises(ValueError):
            BrainClient("http://x", timeout_seconds=0)

    def test_reject_negative_retries(self) -> None:
        with pytest.raises(ValueError):
            BrainClient("http://x", max_retries=-1)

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
