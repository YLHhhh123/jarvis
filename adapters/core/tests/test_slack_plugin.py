"""Slack 插件（``jarvis_adapter/builtin/slack/``）测试。

三层，与 telegram 的测试同构：

1. **``convert``**：纯函数。事件信封、消息类型、bot 过滤、@ 判断、去重键。
2. **``api``**：起一个**真的** aiohttp 假 Slack server（本地随机端口），
   真跑 HTTP 往返。验证 ``ok:false`` 抛错、429 读 ``Retry-After`` **响应头**、
   网络错误重试。
3. **``SlackAdapter``**：假 API 桩，验证启动、签名校验、去重、ACK、stop 幂等。

# 为什么 api 层要用真 server

patch 掉 ``ClientSession.post`` 会掩盖「token 放在 header 还是 query」
「``Retry-After`` 到底读没读」这类错误 —— 而那些正是这一层唯一要保证的事。

特别是 429：Slack 把等待时间放在**响应头**，而 Telegram 放在 JSON body。
用 patch 测不出这个差别，真 server 能。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from typing import Any

import pytest
from aiohttp import web

from jarvis_adapter.context import PluginContext, make_plugin_logger
from jarvis_adapter.message import IncomingMessage, OutgoingMessage

from jarvis_adapter.builtin.slack import convert as cv
from jarvis_adapter.builtin.slack.adapter import (
    MODE_HTTP,
    MODE_SOCKET,
    SIGNATURE_TOLERANCE_SECONDS,
    SlackAdapter,
)
from jarvis_adapter.builtin.slack.api import (
    SlackAPI,
    SlackAPIError,
    SlackNetworkError,
)


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #


def make_ctx(config: dict[str, Any] | None = None) -> PluginContext:
    """造一个可用的 PluginContext，emit 收到的消息进列表。"""
    emitted: list[IncomingMessage] = []

    async def emit(msg: IncomingMessage) -> None:
        emitted.append(msg)

    ctx = PluginContext(
        config=dict(config or {}),
        logger=make_plugin_logger("slack"),
        emit=emit,
        plugin_name="slack",
    )
    # 把列表挂上去供断言；PluginContext 没有这个字段，用 extra。
    ctx.extra["emitted"] = emitted
    return ctx


def slack_event(
    text: str = "hello",
    *,
    user: str = "U123",
    channel: str = "C456",
    ts: str = "1700000000.000100",
    bot_id: str = "",
    subtype: str | None = None,
    event_id: str = "Ev1",
    files: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """造一个 ``event_callback`` 信封。"""
    event: dict[str, Any] = {
        "type": "message",
        "user": user,
        "channel": channel,
        "text": text,
        "ts": ts,
    }
    if bot_id:
        event["bot_id"] = bot_id
    if subtype:
        event["subtype"] = subtype
    if files:
        event["files"] = files
    return {
        "type": "event_callback",
        "event_id": event_id,
        "event": event,
    }


class FakeClock:
    """记录 sleep 请求、不真的等待。"""

    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


class FakeSlackAPI:
    """SlackAPI 的桩。按脚本回应。"""

    def __init__(self, *, me: dict[str, Any] | None = None) -> None:
        self.me = me or {"ok": True, "user_id": "UBOT", "bot_id": "BBOT", "team": "T1"}
        self.sent: list[tuple[str, str, str]] = []
        self.closed = False
        self.auth_calls = 0

    async def auth_test(self) -> dict[str, Any]:
        self.auth_calls += 1
        return dict(self.me)

    async def send_message(
        self, channel: str, text: str, *, thread_ts: str = ""
    ) -> dict[str, Any]:
        self.sent.append((channel, text, thread_ts))
        return {"ok": True, "ts": "1700000001.000200"}

    async def open_connection(self) -> str:
        return "wss://example.invalid/link"

    async def close(self) -> None:
        self.closed = True


# --------------------------------------------------------------------------- #
# 一、convert：纯函数
# --------------------------------------------------------------------------- #


class TestConvert:
    def test_plain_message(self) -> None:
        msg = cv.event_to_message(slack_event("你好"), bot_user_id="UBOT")
        assert msg is not None
        assert msg.text == "你好"
        assert msg.user_id == "U123"

    def test_bot_message_ignored(self) -> None:
        """别的 bot 发的不收 —— 防两个 bot 互相回复。"""
        msg = cv.event_to_message(
            slack_event("hi", bot_id="B999"), bot_user_id="UBOT"
        )
        assert msg is None

    def test_subtype_system_message_ignored(self) -> None:
        """``channel_join`` 这类系统消息不是人在说话。"""
        msg = cv.event_to_message(
            slack_event("joined", subtype="channel_join"), bot_user_id="UBOT"
        )
        assert msg is None

    def test_dedupe_key_prefers_channel_and_ts(self) -> None:
        """同一频道同一条消息的重投必须算出同一个键。

        Slack 重投时 ``event_id`` 会变（部分情况），但 ``ts`` 不变。
        所以优先 ``频道:ts`` 才挡得住。
        """
        a = cv.dedupe_key(slack_event(ts="1.1", event_id="E1"))
        b = cv.dedupe_key(slack_event(ts="1.1", event_id="E2"))
        assert a == b
        assert a != ""

    def test_dedupe_key_differs_across_channels(self) -> None:
        a = cv.dedupe_key(slack_event(ts="1.1", channel="C1"))
        b = cv.dedupe_key(slack_event(ts="1.1", channel="C2"))
        assert a != b

    def test_parse_channel_id_with_thread(self) -> None:
        channel, thread = cv.parse_channel_id("C456:1700000000.000100")
        assert channel == "C456"
        assert thread == "1700000000.000100"

    def test_parse_channel_id_without_thread(self) -> None:
        channel, thread = cv.parse_channel_id("C456")
        assert channel == "C456"
        assert thread == ""

    def test_file_attachment_becomes_media(self) -> None:
        msg = cv.event_to_message(
            slack_event(
                "看图",
                files=[
                    {
                        "id": "F1",
                        "name": "a.png",
                        "mimetype": "image/png",
                        "url_private": "https://files.slack.com/a.png",
                        "size": 1024,
                    }
                ],
            ),
            bot_user_id="UBOT",
        )
        assert msg is not None
        assert msg.attachments, "图片应变成附件"
        assert msg.attachments[0].kind == "image"


# --------------------------------------------------------------------------- #
# 二、api：真 HTTP server
# --------------------------------------------------------------------------- #


class FakeSlackServer:
    """本地假 Slack Web API。"""

    def __init__(self) -> None:
        self.routes: dict[str, Any] = {}
        self.requests: list[tuple[str, dict[str, Any], dict[str, str]]] = []
        self._runner: Any = None
        self.base_url = ""

    async def __aenter__(self) -> "FakeSlackServer":
        app = web.Application()
        app.router.add_post("/{method}", self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.base_url = f"http://127.0.0.1:{port}"
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self._runner.cleanup()

    async def _handle(self, request: web.Request) -> web.Response:
        method = request.match_info["method"]
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        self.requests.append((method, body, dict(request.headers)))

        spec = self.routes.get(method, {"ok": True})
        if isinstance(spec, tuple):
            status, payload = spec
            headers = {}
            if status == 429:
                # Slack 把等待时间放**响应头**，这是与 Telegram 最大的差别
                headers["Retry-After"] = str(payload.pop("_retry_after", 1))
            return web.json_response(payload, status=status, headers=headers)
        return web.json_response(spec)


@pytest.fixture
async def fake_slack() -> Any:
    async with FakeSlackServer() as server:
        yield server


class TestAPI:
    async def test_auth_test_ok(self, fake_slack: FakeSlackServer) -> None:
        fake_slack.routes["auth.test"] = {
            "ok": True,
            "user_id": "UBOT",
            "bot_id": "BBOT",
        }
        api = SlackAPI("xoxb-test", base_url=fake_slack.base_url)
        try:
            body = await api.auth_test()
            assert body["user_id"] == "UBOT"
        finally:
            await api.close()

    async def test_token_in_header_not_query(
        self, fake_slack: FakeSlackServer
    ) -> None:
        """token 必须走 Authorization 头。

        放 query string 会出现在代理日志、浏览器历史、错误堆栈里。
        """
        api = SlackAPI("xoxb-secret", base_url=fake_slack.base_url)
        try:
            await api.auth_test()
            _, _, headers = fake_slack.requests[0]
            auth = headers.get("Authorization") or headers.get("authorization") or ""
            assert "xoxb-secret" in auth
        finally:
            await api.close()

    async def test_ok_false_raises(self, fake_slack: FakeSlackServer) -> None:
        """HTTP 200 但 ``ok:false`` 必须抛错。

        只看状态码会把 channel_not_found 当成成功 —— 回复静默丢失。
        """
        fake_slack.routes["chat.postMessage"] = (
            200,
            {"ok": False, "error": "channel_not_found"},
        )
        api = SlackAPI("xoxb-test", base_url=fake_slack.base_url, max_retries=0)
        try:
            with pytest.raises(SlackAPIError) as ei:
                await api.send_message("C1", "hi")
            assert "channel_not_found" in str(ei.value)
        finally:
            await api.close()

    async def test_429_reads_retry_after_header(
        self, fake_slack: FakeSlackServer
    ) -> None:
        """429 的等待时间在响应头里，必须读到。"""
        clock = FakeClock()
        fake_slack.routes["chat.postMessage"] = (
            429,
            {"ok": False, "error": "ratelimited", "_retry_after": 2},
        )
        api = SlackAPI(
            "xoxb-test",
            base_url=fake_slack.base_url,
            max_retries=1,
            sleep=clock,
        )
        try:
            with pytest.raises(SlackAPIError):
                await api.send_message("C1", "hi")
            assert clock.calls, "应该等过 Retry-After"
            assert clock.calls[0] == 2.0, f"应等 2 秒，实际 {clock.calls}"
        finally:
            await api.close()

    async def test_network_error_raises_after_retries(
        self, fake_slack: FakeSlackServer
    ) -> None:
        clock = FakeClock()
        api = SlackAPI(
            "xoxb-test",
            base_url="http://127.0.0.1:1",  # 必然连不上
            max_retries=2,
            sleep=clock,
        )
        try:
            with pytest.raises(SlackNetworkError):
                await api.auth_test()
            assert len(clock.calls) >= 2, "应该退避重试过"
        finally:
            await api.close()

    async def test_send_message_includes_thread(
        self, fake_slack: FakeSlackServer
    ) -> None:
        api = SlackAPI("xoxb-test", base_url=fake_slack.base_url)
        try:
            await api.send_message("C1", "hi", thread_ts="1.2")
            _, body, _ = fake_slack.requests[0]
            assert body["thread_ts"] == "1.2"
        finally:
            await api.close()

    async def test_send_message_omits_empty_thread(
        self, fake_slack: FakeSlackServer
    ) -> None:
        """没有线程时不该带空 ``thread_ts`` —— Slack 会报 invalid_arguments。"""
        api = SlackAPI("xoxb-test", base_url=fake_slack.base_url)
        try:
            await api.send_message("C1", "hi")
            _, body, _ = fake_slack.requests[0]
            assert "thread_ts" not in body
        finally:
            await api.close()


# --------------------------------------------------------------------------- #
# 三、adapter
# --------------------------------------------------------------------------- #


def make_adapter(config: dict[str, Any]) -> tuple[SlackAdapter, FakeSlackAPI]:
    """造一个已注入桩 API 的适配器。"""
    adapter = SlackAdapter()
    fake = FakeSlackAPI()
    adapter._make_api = lambda *a, **kw: fake  # type: ignore[method-assign]
    adapter._ctx = make_ctx(config)  # type: ignore[attr-defined]
    return adapter, fake


class TestAdapter:
    async def test_start_requires_bot_token(self) -> None:
        adapter = SlackAdapter()
        adapter._ctx = make_ctx({})  # type: ignore[attr-defined]
        with pytest.raises(RuntimeError, match="bot_token"):
            await adapter.start()

    async def test_start_socket_requires_app_token(self) -> None:
        """socket 模式没有 app_token 必须启动失败。

        不失败的表现是「连不上但没有任何提示」，很难往凭据上联想。
        """
        adapter, _ = make_adapter({"bot_token": "xoxb-x", "mode": MODE_SOCKET})
        with pytest.raises(RuntimeError, match="app_token"):
            await adapter.start()

    async def test_start_http_requires_signing_secret(self) -> None:
        """http 模式没有 signing_secret 必须启动失败。

        不失败等于允许任何人 POST 假消息进来。
        """
        adapter, _ = make_adapter({"bot_token": "xoxb-x", "mode": MODE_HTTP})
        with pytest.raises(RuntimeError, match="signing_secret"):
            await adapter.start()

    async def test_start_rejects_unknown_mode(self) -> None:
        adapter, _ = make_adapter({"bot_token": "xoxb-x", "mode": "carrier-pigeon"})
        with pytest.raises(RuntimeError, match="不支持"):
            await adapter.start()

    async def test_start_confirm_identity(self) -> None:
        adapter, fake = make_adapter(
            {"bot_token": "xoxb-x", "mode": MODE_SOCKET, "app_token": "xapp-x"}
        )
        try:
            await adapter.start()
            assert fake.auth_calls == 1
            assert adapter._bot_user_id == "UBOT"
            assert adapter._bot_id == "BBOT"
        finally:
            await adapter.stop()

    async def test_stop_is_idempotent(self) -> None:
        adapter, fake = make_adapter(
            {"bot_token": "xoxb-x", "mode": MODE_SOCKET, "app_token": "xapp-x"}
        )
        await adapter.start()
        await adapter.stop()
        await adapter.stop()  # 第二次不该炸
        assert fake.closed

    async def test_send_uses_channel_id(self) -> None:
        adapter, fake = make_adapter(
            {"bot_token": "xoxb-x", "mode": MODE_SOCKET, "app_token": "xapp-x"}
        )
        try:
            await adapter.start()
            await adapter.send(OutgoingMessage(channel_id="C1", text="回复"))
            assert fake.sent == [("C1", "回复", "")]
        finally:
            await adapter.stop()

    async def test_send_splits_thread_from_channel(self) -> None:
        adapter, fake = make_adapter(
            {"bot_token": "xoxb-x", "mode": MODE_SOCKET, "app_token": "xapp-x"}
        )
        try:
            await adapter.start()
            await adapter.send(
                OutgoingMessage(channel_id="C1:1.5", text="回复")
            )
            assert fake.sent == [("C1", "回复", "1.5")]
        finally:
            await adapter.stop()

    async def test_send_falls_back_to_reply_to_id(self) -> None:
        adapter, fake = make_adapter(
            {"bot_token": "xoxb-x", "mode": MODE_SOCKET, "app_token": "xapp-x"}
        )
        try:
            await adapter.start()
            await adapter.send(
                OutgoingMessage(channel_id="C1", text="回复", reply_to_id="9.9")
            )
            assert fake.sent == [("C1", "回复", "9.9")]
        finally:
            await adapter.stop()

    async def test_send_skips_empty_text(self) -> None:
        """空回复静默跳过 —— 模型偶尔返回空串，不该让整轮失败。"""
        adapter, fake = make_adapter(
            {"bot_token": "xoxb-x", "mode": MODE_SOCKET, "app_token": "xapp-x"}
        )
        try:
            await adapter.start()
            await adapter.send(OutgoingMessage(channel_id="C1", text="   "))
            assert fake.sent == []
        finally:
            await adapter.stop()

    async def test_send_before_start_raises(self) -> None:
        adapter = SlackAdapter()
        adapter._ctx = make_ctx({})  # type: ignore[attr-defined]
        with pytest.raises(Exception):
            await adapter.send(OutgoingMessage(channel_id="C1", text="x"))

    async def test_dispatch_emits_message(self) -> None:
        adapter, _ = make_adapter(
            {"bot_token": "xoxb-x", "mode": MODE_SOCKET, "app_token": "xapp-x"}
        )
        try:
            await adapter.start()
            await adapter._dispatch_payload(slack_event("你好"))
            emitted = adapter.ctx.extra["emitted"]
            assert len(emitted) == 1
            assert emitted[0].text == "你好"
        finally:
            await adapter.stop()

    async def test_dispatch_dedupes_same_event(self) -> None:
        """同一条消息投两次只处理一次。

        没有去重时 Slack 的重投会让用户看到重复回复，且记忆写进多份。
        """
        adapter, _ = make_adapter(
            {"bot_token": "xoxb-x", "mode": MODE_SOCKET, "app_token": "xapp-x"}
        )
        try:
            await adapter.start()
            payload = slack_event("只应一次", ts="7.7")
            await adapter._dispatch_payload(payload)
            await adapter._dispatch_payload(payload)
            emitted = adapter.ctx.extra["emitted"]
            assert len(emitted) == 1, f"应只处理一次，实际 {len(emitted)}"
        finally:
            await adapter.stop()


# --------------------------------------------------------------------------- #
# 四、签名校验
# --------------------------------------------------------------------------- #


class TestSignature:
    def _sign(self, secret: str, ts: str, body: bytes) -> str:
        base = b"v0:" + ts.encode() + b":" + body
        return "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()

    def test_valid_signature_passes(self) -> None:
        adapter = SlackAdapter()
        secret = "s3cr3t"
        ts = str(int(time.time()))
        body = b'{"type":"event_callback"}'
        sig = self._sign(secret, ts, body)
        assert adapter._verify_signature(secret, ts, body, sig) is True

    def test_wrong_signature_rejected(self) -> None:
        adapter = SlackAdapter()
        ts = str(int(time.time()))
        body = b"{}"
        assert adapter._verify_signature("s3cr3t", ts, body, "v0=deadbeef") is False

    def test_stale_timestamp_rejected(self) -> None:
        """时间戳过期的合法签名必须拒绝 —— 否则可重放一年前的请求。"""
        adapter = SlackAdapter()
        secret = "s3cr3t"
        old_ts = str(int(time.time()) - SIGNATURE_TOLERANCE_SECONDS - 60)
        body = b"{}"
        sig = self._sign(secret, old_ts, body)
        assert adapter._verify_signature(secret, old_ts, body, sig) is False

    def test_future_timestamp_rejected(self) -> None:
        adapter = SlackAdapter()
        secret = "s3cr3t"
        future_ts = str(int(time.time()) + SIGNATURE_TOLERANCE_SECONDS + 60)
        body = b"{}"
        sig = self._sign(secret, future_ts, body)
        assert adapter._verify_signature(secret, future_ts, body, sig) is False

    def test_empty_inputs_rejected(self) -> None:
        adapter = SlackAdapter()
        assert adapter._verify_signature("", "1", b"", "v0=x") is False
        assert adapter._verify_signature("s", "", b"", "v0=x") is False
        assert adapter._verify_signature("s", "1", b"", "") is False

    def test_non_numeric_timestamp_rejected(self) -> None:
        adapter = SlackAdapter()
        assert adapter._verify_signature("s", "abc", b"", "v0=x") is False
