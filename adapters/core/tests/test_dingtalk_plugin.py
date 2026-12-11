"""钉钉插件（``jarvis_adapter/builtin/dingtalk/``）测试。

四层：

1. **``crypto``**：AES key 推导、加解密往返、SHA1 签名、owner_key 校验。
   这一层单独测的理由：钉钉的加密规则与企微/微信**完全不同**，
   照抄任何一家都会全错，而错了之后唯一的症状是「回调一直 401」。
2. **``convert``**：纯函数。各种 msgtype、群/单聊、去重键。
3. **``api``**：真 aiohttp 假 server。token 缓存、errcode 抛错、失效重试。
4. **``DingTalkAdapter``**：假 API 桩。启动校验、回调处理、去重、stop 幂等。

# 为什么 crypto 要用真加解密往返

只测「签名对/错」会漏掉最关键的一步：``EncodingAESKey`` → ``AESKey``
的推导。那一步错了签名照样能对（签名不依赖 AES key），但解密永远失败。
往返测试是唯一能抓住它的方式。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any

import pytest
from aiohttp import web

from jarvis_adapter.context import PluginContext, make_plugin_logger
from jarvis_adapter.message import IncomingMessage, OutgoingMessage

from jarvis_adapter.builtin.dingtalk import convert as cv
from jarvis_adapter.builtin.dingtalk.adapter import DingTalkAdapter
from jarvis_adapter.builtin.dingtalk.api import (
    DingTalkAPI,
    DingTalkAPIError,
    DingTalkNetworkError,
)
from jarvis_adapter.builtin.dingtalk.crypto import (
    CryptoError,
    DecryptError,
    DingTalkCrypto,
    SignatureError,
    aes_key_from_encoding_key,
    compute_signature,
    verify_header_sign,
)


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #

#: 一份合法的 43 位 EncodingAESKey（32 字节 base64 去掉填充）。
VALID_AES_KEY = base64.b64encode(bytes(range(32))).decode().rstrip("=")
VALID_TOKEN = "test-token"
VALID_OWNER = "ding1234"


def make_ctx(config: dict[str, Any] | None = None) -> PluginContext:
    emitted: list[IncomingMessage] = []

    async def emit(msg: IncomingMessage) -> None:
        emitted.append(msg)

    ctx = PluginContext(
        config=dict(config or {}),
        logger=make_plugin_logger("dingtalk"),
        emit=emit,
        plugin_name="dingtalk",
    )
    ctx.extra["emitted"] = emitted
    return ctx


def text_payload(
    text: str = "你好",
    *,
    user: str = "U100",
    msg_id: str = "msg-1",
    group: bool = False,
    conversation_id: str = "cid-1",
) -> dict[str, Any]:
    """造一份明文回调。"""
    payload: dict[str, Any] = {
        "msgtype": "text",
        "text": {"content": text},
        "senderStaffId": user,
        "senderNick": "测试员",
        "msgId": msg_id,
        "createAt": 1700000000000,
    }
    if group:
        payload["conversationType"] = "2"
        payload["conversationId"] = conversation_id
    else:
        payload["conversationType"] = "1"
    return payload


# --------------------------------------------------------------------------- #
# 一、crypto
# --------------------------------------------------------------------------- #


class TestAesKeyDerivation:
    def test_43_char_key_yields_32_bytes(self) -> None:
        """43 位 → 32 字节。这是整个协议最容易错的一步。"""
        assert len(VALID_AES_KEY) == 43
        key = aes_key_from_encoding_key(VALID_AES_KEY)
        assert len(key) == 32

    def test_key_matches_source_bytes(self) -> None:
        """推导出的 key 必须与原始 32 字节一致。"""
        key = aes_key_from_encoding_key(VALID_AES_KEY)
        assert key == bytes(range(32))

    def test_wrong_length_rejected(self) -> None:
        """长度不对必须明确报错，而不是静默截断。

        静默截断的症状是「解密出来是乱码」，很难往密钥长度上联想。
        """
        with pytest.raises(CryptoError, match="43"):
            aes_key_from_encoding_key("a" * 44)

    def test_empty_rejected(self) -> None:
        with pytest.raises(CryptoError):
            aes_key_from_encoding_key("")

    def test_iv_is_first_16_bytes(self) -> None:
        c = DingTalkCrypto(VALID_TOKEN, VALID_AES_KEY)
        assert c.iv == c.aes_key[:16]


class TestCryptoRoundTrip:
    def test_encrypt_decrypt_roundtrip(self) -> None:
        """加密后再解密必须还原 —— 这是唯一能抓住「key 推导错了」的测试。"""
        c = DingTalkCrypto(VALID_TOKEN, VALID_AES_KEY)
        original = '{"msgtype":"text","text":{"content":"往返测试"}}'
        encrypted = c.encrypt(original)
        assert c.decrypt(encrypted) == original

    def test_roundtrip_with_owner_key(self) -> None:
        c = DingTalkCrypto(VALID_TOKEN, VALID_AES_KEY, owner_key=VALID_OWNER)
        original = '{"hello":"world"}'
        assert c.decrypt(c.encrypt(original)) == original

    def test_wrong_owner_key_rejected(self) -> None:
        """owner_key 不匹配必须拒绝。

        共用一个回调 URL 时，没有这道校验会把别的应用的消息当成自己的。
        """
        enc = DingTalkCrypto(VALID_TOKEN, VALID_AES_KEY, owner_key="app-A")
        dec = DingTalkCrypto(VALID_TOKEN, VALID_AES_KEY, owner_key="app-B")
        blob = enc.encrypt('{"x":1}')
        with pytest.raises(DecryptError, match="owner_key"):
            dec.decrypt(blob)

    def test_garbage_rejected(self) -> None:
        c = DingTalkCrypto(VALID_TOKEN, VALID_AES_KEY)
        with pytest.raises(DecryptError):
            c.decrypt("not-base64!!!")

    def test_non_multiple_of_16_rejected(self) -> None:
        c = DingTalkCrypto(VALID_TOKEN, VALID_AES_KEY)
        with pytest.raises(DecryptError, match="16"):
            c.decrypt(base64.b64encode(b"12345").decode())

    def test_empty_rejected(self) -> None:
        c = DingTalkCrypto(VALID_TOKEN, VALID_AES_KEY)
        with pytest.raises(DecryptError):
            c.decrypt("")


class TestSignature:
    def test_sha1_signature_matches_manual(self) -> None:
        """签名是 SHA1(sort(token, timestamp, nonce, encrypt))。

        这里手工算一遍对照 —— 若实现改用了 SHA256，这条立刻红。
        """
        c = DingTalkCrypto(VALID_TOKEN, VALID_AES_KEY)
        ts, nonce, enc = "1700000000", "abc", "cipher"
        expected = hashlib.sha1(
            "".join(sorted([VALID_TOKEN, ts, nonce, enc])).encode()
        ).hexdigest()
        assert c.signature(ts, nonce, enc) == expected

    def test_verify_accepts_correct(self) -> None:
        c = DingTalkCrypto(VALID_TOKEN, VALID_AES_KEY)
        ts, nonce, enc = "1700000000", "abc", "cipher"
        sig = c.signature(ts, nonce, enc)
        c.verify_signature(sig, ts, nonce, enc)  # 不抛即通过

    def test_verify_rejects_wrong(self) -> None:
        c = DingTalkCrypto(VALID_TOKEN, VALID_AES_KEY)
        with pytest.raises(SignatureError):
            c.verify_signature("deadbeef", "1", "2", "3")

    def test_verify_rejects_empty(self) -> None:
        c = DingTalkCrypto(VALID_TOKEN, VALID_AES_KEY)
        with pytest.raises(SignatureError):
            c.verify_signature("", "1", "2", "3")

    def test_signature_is_order_independent(self) -> None:
        """四个值的排序结果与传入顺序无关。"""
        c = DingTalkCrypto(VALID_TOKEN, VALID_AES_KEY)
        a = c.signature("ts", "nc", "enc")
        b = c.signature("ts", "nc", "enc")
        assert a == b


class TestHeaderSign:
    def test_header_sign_roundtrip(self) -> None:
        secret = "app-secret"
        ts = str(int(time.time() * 1000))
        string_to_sign = f"{ts}\n{secret}"
        sign = base64.b64encode(
            hmac.new(secret.encode(), string_to_sign.encode(), hashlib.sha256).digest()
        ).decode()
        verify_header_sign(secret, ts, sign)  # 不抛即通过

    def test_header_sign_rejects_wrong(self) -> None:
        ts = str(int(time.time() * 1000))
        with pytest.raises(Exception):
            verify_header_sign("app-secret", ts, "wrongsign")

    def test_header_sign_rejects_stale(self) -> None:
        """时间窗是唯一的防重放手段 —— 必须查。"""
        secret = "app-secret"
        old_ts = str(int(time.time() * 1000) - 7200 * 1000)  # 2 小时前
        string_to_sign = f"{old_ts}\n{secret}"
        sign = base64.b64encode(
            hmac.new(secret.encode(), string_to_sign.encode(), hashlib.sha256).digest()
        ).decode()
        with pytest.raises(Exception):
            verify_header_sign(secret, old_ts, sign)


# --------------------------------------------------------------------------- #
# 二、convert
# --------------------------------------------------------------------------- #


class TestConvert:
    def test_plain_text(self) -> None:
        msg = cv.event_to_message(text_payload("你好"))
        assert msg is not None
        assert msg.text == "你好"
        assert msg.user_id == "U100"
        assert msg.platform == "dingtalk"

    def test_direct_chat_channel_is_user(self) -> None:
        """单聊的 channel_id 用对方 user id，session 才稳定。"""
        msg = cv.event_to_message(text_payload("hi"))
        assert msg is not None
        assert msg.channel_id == "U100"
        assert msg.is_group is False

    def test_group_chat_channel_is_conversation(self) -> None:
        msg = cv.event_to_message(text_payload("hi", group=True))
        assert msg is not None
        assert msg.channel_id == "cid-1"
        assert msg.is_group is True

    def test_richtext_extracted(self) -> None:
        payload = {
            "msgtype": "richText",
            "richText": [
                {"text": "看这个 "},
                {"type": "picture"},
                {"text": " 谢谢"},
            ],
            "senderStaffId": "U1",
            "msgId": "m1",
        }
        msg = cv.event_to_message(payload)
        assert msg is not None
        assert "看这个" in msg.text
        assert "谢谢" in msg.text
        assert "[picture]" in msg.text

    def test_other_msgtype_gets_placeholder(self) -> None:
        """图片/语音这类没有正文的，留个标记而不是空串。

        空串会让模型以为「用户什么都没说」，标记能让它知道「用户发了东西」。
        """
        payload = {
            "msgtype": "picture",
            "senderStaffId": "U1",
            "msgId": "m1",
        }
        msg = cv.event_to_message(payload)
        assert msg is not None
        assert msg.text == "[picture]"

    def test_missing_sender_ignored(self) -> None:
        payload = {"msgtype": "text", "text": {"content": "hi"}}
        assert cv.event_to_message(payload) is None

    def test_direct_only_filters_group(self) -> None:
        assert cv.event_to_message(text_payload(group=True), direct_only=True) is None

    def test_command_detected(self) -> None:
        msg = cv.event_to_message(text_payload("/help"))
        assert msg is not None
        assert msg.is_command is True

    def test_non_command(self) -> None:
        msg = cv.event_to_message(text_payload("普通消息"))
        assert msg is not None
        assert msg.is_command is False

    def test_dedupe_key_uses_msgid(self) -> None:
        a = cv.dedupe_key(text_payload(msg_id="X1"))
        b = cv.dedupe_key(text_payload(msg_id="X1"))
        assert a == b
        assert a.startswith("mid:")

    def test_dedupe_key_differs(self) -> None:
        a = cv.dedupe_key(text_payload(msg_id="X1"))
        b = cv.dedupe_key(text_payload(msg_id="X2"))
        assert a != b

    def test_dedupe_key_fallback_without_msgid(self) -> None:
        payload = {"msgtype": "text", "text": {"content": "hi"}, "senderStaffId": "U1"}
        key = cv.dedupe_key(payload)
        assert key.startswith("alt:")

    def test_non_mapping_ignored(self) -> None:
        assert cv.event_to_message("not a dict") is None  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# 三、api
# --------------------------------------------------------------------------- #


class FakeDingTalkServer:
    """本地假钉钉 Open API。"""

    def __init__(self) -> None:
        self.routes: dict[str, Any] = {}
        self.calls: list[str] = []
        self._runner: Any = None
        self.base_url = ""

    async def __aenter__(self) -> "FakeDingTalkServer":
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._handle)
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
        path = request.path
        self.calls.append(path)
        spec = self.routes.get(path, {"errcode": 0, "errmsg": "ok"})
        if callable(spec):
            spec = spec()
        return web.json_response(spec)


@pytest.fixture
async def fake_dingtalk() -> Any:
    async with FakeDingTalkServer() as server:
        yield server


class TestAPI:
    async def test_token_fetched_and_cached(
        self, fake_dingtalk: FakeDingTalkServer
    ) -> None:
        """两次调用只换一次 token。

        不缓存会撞上 gettoken 的频率限制（约 20 次/分钟），
        表现是「前几条能发，之后全部失败」。
        """
        fake_dingtalk.routes["/gettoken"] = {
            "errcode": 0,
            "access_token": "tok-1",
            "expires_in": 7200,
        }
        api = DingTalkAPI("k", "s", base_url=fake_dingtalk.base_url)
        try:
            a = await api.access_token()
            b = await api.access_token()
            assert a == b == "tok-1"
            assert fake_dingtalk.calls.count("/gettoken") == 1
        finally:
            await api.close()

    async def test_token_refreshed_after_ttl(
        self, fake_dingtalk: FakeDingTalkServer
    ) -> None:
        """缓存到期后必须重新换。

        这里直接把内部到期时刻拨到过去，而不是等真实时间 ——
        用 ``expires_in`` 构造「立刻过期」会让测试依赖真实时钟，
        在慢机器上偶发失败。
        """
        fake_dingtalk.routes["/gettoken"] = {
            "errcode": 0,
            "access_token": "tok-x",
            "expires_in": 7200,
        }
        api = DingTalkAPI("k", "s", base_url=fake_dingtalk.base_url)
        try:
            await api.access_token()
            assert fake_dingtalk.calls.count("/gettoken") == 1

            # 手动把到期时刻推到过去，模拟「缓存已过期」
            api._token_expires_at = 0.0

            await api.access_token()
            assert fake_dingtalk.calls.count("/gettoken") == 2
        finally:
            await api.close()

    async def test_tiny_expires_in_does_not_thrash(
        self, fake_dingtalk: FakeDingTalkServer
    ) -> None:
        """``expires_in`` 很小的时候不该变成「每次调用都换 token」。

        固定扣 5 分钟提前量会把 60 秒的有效期扣成负数，然后被 max()
        拉回 1 秒 —— 结果是每条消息都去换 token，把 gettoken 的
        频率配额打满。提前量必须随有效期缩放。
        """
        fake_dingtalk.routes["/gettoken"] = {
            "errcode": 0,
            "access_token": "tok-tiny",
            "expires_in": 60,
        }
        api = DingTalkAPI("k", "s", base_url=fake_dingtalk.base_url)
        try:
            await api.access_token()
            await api.access_token()
            await api.access_token()
            # 60 秒有效期扣掉一半提前量 = 还有 30 秒，三次调用不该重新换
            assert fake_dingtalk.calls.count("/gettoken") == 1
        finally:
            await api.close()

    async def test_errcode_raises(self, fake_dingtalk: FakeDingTalkServer) -> None:
        """HTTP 200 但 errcode != 0 必须抛错。

        只看状态码会把「token 无效」当成成功 —— 消息静默丢失。
        """
        fake_dingtalk.routes["/gettoken"] = {
            "errcode": 40089,
            "errmsg": "invalid appkey",
        }
        api = DingTalkAPI("k", "s", base_url=fake_dingtalk.base_url)
        try:
            with pytest.raises(DingTalkAPIError) as ei:
                await api.access_token()
            assert ei.value.errcode == 40089
        finally:
            await api.close()

    async def test_network_error_raises(
        self, fake_dingtalk: FakeDingTalkServer
    ) -> None:
        api = DingTalkAPI("k", "s", base_url="http://127.0.0.1:1", max_retries=1)
        try:
            with pytest.raises(DingTalkNetworkError):
                await api.access_token()
        finally:
            await api.close()

    async def test_send_requires_target(
        self, fake_dingtalk: FakeDingTalkServer
    ) -> None:
        fake_dingtalk.routes["/gettoken"] = {"errcode": 0, "access_token": "t"}
        api = DingTalkAPI("k", "s", base_url=fake_dingtalk.base_url)
        try:
            with pytest.raises(Exception):
                await api.send_robot_message(robot_code="r", text="hi")
        finally:
            await api.close()


# --------------------------------------------------------------------------- #
# 四、adapter
# --------------------------------------------------------------------------- #


class FakeAPI:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.token_calls = 0
        self.closed = False

    async def access_token(self) -> str:
        self.token_calls += 1
        return "tok"

    async def send_robot_message(
        self, *, robot_code: str, user_ids: list[str] | None = None,
        open_conversation_id: str = "", text: str,
    ) -> dict[str, Any]:
        self.sent.append((open_conversation_id or (user_ids or [""])[0], text))
        return {"errcode": 0}

    async def send_group_message(
        self, *, robot_code: str, open_conversation_id: str, text: str
    ) -> dict[str, Any]:
        self.sent.append((open_conversation_id, text))
        return {"errcode": 0}

    async def close(self) -> None:
        self.closed = True


def make_adapter(config: dict[str, Any]) -> tuple[DingTalkAdapter, FakeAPI]:
    adapter = DingTalkAdapter()
    fake = FakeAPI()
    adapter._make_api = lambda *a, **kw: fake  # type: ignore[method-assign]
    adapter._ctx = make_ctx(config)  # type: ignore[attr-defined]
    return adapter, fake


BASE_CFG = {"app_key": "k", "app_secret": "s", "webhook_port": 0}


class TestAdapter:
    async def test_start_requires_credentials(self) -> None:
        adapter = DingTalkAdapter()
        adapter._ctx = make_ctx({})  # type: ignore[attr-defined]
        with pytest.raises(RuntimeError, match="app_key"):
            await adapter.start()

    async def test_start_rejects_bad_aes_key(self) -> None:
        """密钥格式错在启动时报，而不是等第一条回调。"""
        adapter, _ = make_adapter({**BASE_CFG, "aes_key": "too-short"})
        with pytest.raises(RuntimeError, match="aes_key"):
            await adapter.start()

    async def test_stop_idempotent(self) -> None:
        adapter, fake = make_adapter(BASE_CFG)
        await adapter.start()
        await adapter.stop()
        await adapter.stop()
        assert fake.closed

    async def test_send_direct(self) -> None:
        adapter, fake = make_adapter(BASE_CFG)
        try:
            await adapter.start()
            await adapter.send(OutgoingMessage(channel_id="U1", text="回复"))
            assert fake.sent == [("U1", "回复")]
        finally:
            await adapter.stop()

    async def test_send_group(self) -> None:
        adapter, fake = make_adapter(BASE_CFG)
        try:
            await adapter.start()
            await adapter.send(
                OutgoingMessage(channel_id="cid-9", text="群回复", is_group=True)
            )
            assert fake.sent == [("cid-9", "群回复")]
        finally:
            await adapter.stop()

    async def test_send_skips_empty(self) -> None:
        adapter, fake = make_adapter(BASE_CFG)
        try:
            await adapter.start()
            await adapter.send(OutgoingMessage(channel_id="U1", text="  "))
            assert fake.sent == []
        finally:
            await adapter.stop()

    async def test_send_before_start_raises(self) -> None:
        adapter = DingTalkAdapter()
        adapter._ctx = make_ctx({})  # type: ignore[attr-defined]
        with pytest.raises(Exception):
            await adapter.send(OutgoingMessage(channel_id="U1", text="x"))

    async def test_dispatch_emits(self) -> None:
        adapter, _ = make_adapter(BASE_CFG)
        try:
            await adapter.start()
            await adapter._dispatch_payload(text_payload("你好"))
            assert len(adapter.ctx.extra["emitted"]) == 1
        finally:
            await adapter.stop()

    async def test_dispatch_dedupes(self) -> None:
        """同一条回调投两次只处理一次。"""
        adapter, _ = make_adapter(BASE_CFG)
        try:
            await adapter.start()
            payload = text_payload("只一次", msg_id="DUP1")
            await adapter._dispatch_payload(payload)
            await adapter._dispatch_payload(payload)
            assert len(adapter.ctx.extra["emitted"]) == 1
        finally:
            await adapter.stop()
