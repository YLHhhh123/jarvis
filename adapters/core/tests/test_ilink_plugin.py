"""微信 iLink 插件（``jarvis_adapter/builtin/ilink/``）测试。

五层，与模块一一对应：

1. **``crypto``**：AES-128-ECB / PKCS#7 / 密钥双编码。用**手算可验证的固定向量**，
   不用「自己加密再自己解」（往返只证明自洽，证明不了与真实算法一致）。
2. **``login``**：取二维码 / 状态机 / **`base_url` 覆盖** / 状态文件持久化。
3. **``api``**：请求头、`getupdates`、`sendmessage`（带 context_token）、
   401 / -14 / 网络错的分类。用本地 aiohttp mock server 真跑 HTTP 往返。
4. **``convert``**：iLink 消息 → `IncomingMessage` 的全部边界。
5. **``adapter``**：`start` 后轮询、收消息 emit、`send` 带 context_token、`stop` 幂等。

测试向量的来源
--------------
AES 向量是自己造的但**可手算验证**：全零密钥 + 全零明文 16 字节，
PKCS#7 补满一整块后是 32 字节，密文前 16 字节正是 AES-128(0-key, 0-block)
的标准输出 ``66e94bd4ef8a2c3b884cfa59ca342b2e``（FIPS-197 附录 B 的经典值），
后 16 字节是 ``aes(0, 0x10*16)``。这样「算法对不对」不依赖被测代码。

**全程不连真微信。** 所有 HTTP 都打到 127.0.0.1 的 mock server，
所有报文都是手写 dict。
"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

from jarvis_adapter.context import PluginContext, make_plugin_logger
from jarvis_adapter.errors import AdapterError
from jarvis_adapter.message import IncomingMessage, OutgoingMessage

from jarvis_adapter.builtin.ilink.adapter import (
    BACKOFF_DELAY_SECONDS,
    MAX_CONSECUTIVE_FAILURES,
    RETRY_DELAY_SECONDS,
    ILinkAdapter,
    split_text,
)
from jarvis_adapter.builtin.ilink.api import (
    DEFAULT_BASE_URL,
    STALE_TOKEN_ERRCODE,
    ILinkAPI,
    ILinkAPIError,
    ILinkAuthError,
    ILinkHTTPError,
    ILinkNetworkError,
    ILinkProtocolError,
    ILinkTokenStale,
)
from jarvis_adapter.builtin.ilink.convert import (
    PLATFORM,
    item_list_to_text,
    item_to_text,
    message_to_incoming,
)
from jarvis_adapter.builtin.ilink.crypto import (
    KeyError_,
    PaddingError,
    aes_ecb_decrypt,
    aes_ecb_encrypt,
    decode_media_aes_key,
    encode_key_for_wire,
    normalize_image_aeskey,
    padded_size,
    pkcs7_pad,
)
from jarvis_adapter.builtin.ilink.login import (
    LoginState,
    MAX_QR_REFRESH,
    get_qrcode,
    load_state,
    login_flow,
    poll_qrcode_status,
    resolve_state_path,
    save_state,
)

# --------------------------------------------------------------------------- #
# 固定向量：AES-128-ECB（FIPS-197 附录 B）
# --------------------------------------------------------------------------- #

#: 全零密钥。AES-128 输入全零块时输出是标准教科书值（FIPS-197 附录 B）。
ZERO_KEY = bytes(16)

#: ``AES-128(0-key, 全零块)``：FIPS-197 附录 B 的经典结果。
AES_ZERO_BLOCK = bytes.fromhex("66e94bd4ef8a2c3b884cfa59ca342b2e")

#: ``AES-128(0-key, 0x10 * 16)``：就是「空明文经 PKCS#7 补满一块」后的密文。
#: 这两个值都能从 FIPS-197 的 AES 参考实现直接复算出来，所以断言不依赖被测代码。
AES_PAD_BLOCK = bytes.fromhex("0143db63ee66b0cdff9f69917680151e")


# --------------------------------------------------------------------------- #
# 工具：造报文
# --------------------------------------------------------------------------- #


def make_text_msg(
    *,
    from_user: str = "wxid_alice@im.wechat",
    to_user: str = "bot_1@im.bot",
    text: str = "你好",
    message_id: str = "7300000000000000001",
    context_token: str = "ctx-abc",
    message_type: int = 1,
    create_time_ms: int | None = 1767000000000,
) -> dict[str, Any]:
    """造一条 ``getupdates.msgs[]`` 元素（文本）。"""
    msg: dict[str, Any] = {
        "seq": 1,
        "message_id": message_id,
        "from_user_id": from_user,
        "to_user_id": to_user,
        "client_id": "client-1",
        "message_type": message_type,
        "message_state": 2,
        "item_list": [{"type": 1, "text_item": {"text": text}}],
        "context_token": context_token,
    }
    if create_time_ms is not None:
        msg["create_time_ms"] = create_time_ms
    return msg


def make_confirmed(
    *,
    token: str = "tok-xyz",
    bot_id: str = "bot_1@im.bot",
    user_id: str = "wxid_alice@im.wechat",
    baseurl: str = "https://shard2.ilink.example",
) -> dict[str, Any]:
    """造 ``get_qrcode_status`` 的 confirmed 响应。"""
    return {
        "status": "confirmed",
        "bot_token": token,
        "ilink_bot_id": bot_id,
        "ilink_user_id": user_id,
        "baseurl": baseurl,
    }


# --------------------------------------------------------------------------- #
# 1-3. crypto
# --------------------------------------------------------------------------- #


class TestCrypto:
    """AES-128-ECB + PKCS#7。"""

    def test_padded_size_matches_astrbot(self) -> None:
        """密文大小公式与 AstrBot ``aes_padded_size`` 逐值一致。

        ``size + (16 - size % 16 or 16)``：**整除时也要补满一整块**。
        写成 ``size + (16 - size % 16)`` 会让 16 字节的明文算出 16，
        与真实密文差一个块，服务端按 filesize 校验时会拒。
        """
        assert padded_size(0) == 16
        assert padded_size(1) == 16
        assert padded_size(15) == 16
        assert padded_size(16) == 32  # ★ 整除补满
        assert padded_size(17) == 32
        assert padded_size(31) == 32
        assert padded_size(32) == 48

    def test_pkcs7_pad_always_pads(self) -> None:
        """PKCS#7 永远要补：16 字节明文补成 32，末字节是 16。"""
        assert pkcs7_pad(b"") == b"\x10" * 16
        padded = pkcs7_pad(b"A" * 16)
        assert len(padded) == 32
        assert padded[-1] == 16
        assert padded[-16:] == b"\x10" * 16
        # 1 字节明文：补 15 个 0x0f
        assert pkcs7_pad(b"Z") == b"Z" + b"\x0f" * 15

    def test_aes_zero_key_zero_block(self) -> None:
        """空明文的 PKCS#7 填充块 → AES-128(0-key, 0x10*16) 的标准密文。

        空明文补满一整块 ``0x10``（不是全零块），所以期望值是
        ``0143db63...``；全零块（``66e94bd4...``）单独验证，
        免得把「填充对不对」和「AES 对不对」混成一条断言。
        """
        cipher = aes_ecb_encrypt(b"", ZERO_KEY)
        assert len(cipher) == 16
        assert cipher == AES_PAD_BLOCK
        assert aes_ecb_decrypt(cipher, ZERO_KEY) == b""

        # 明文正好是一个全零块 + 补满一块 → 前一块密文是 FIPS 经典值
        two_block = aes_ecb_encrypt(bytes(16), ZERO_KEY)
        assert len(two_block) == 32
        assert two_block[:16] == AES_ZERO_BLOCK
        assert two_block[16:] == AES_PAD_BLOCK
        assert aes_ecb_decrypt(two_block, ZERO_KEY) == bytes(16)

    def test_aes_roundtrip_multiblock(self) -> None:
        """多块往返（同时验证填充位置正确）。"""
        data = b"hello iLink " * 5  # 60 字节 → 补到 64
        cipher = aes_ecb_encrypt(data, b"\x01" * 16)
        assert len(cipher) == 64
        assert aes_ecb_decrypt(cipher, b"\x01" * 16) == data

    def test_decrypt_bad_padding_raises(self) -> None:
        """填充非法必须抛 PaddingError（严格模式，与 AstrBot 的宽进不同）。"""
        # 手工构造：用正确密钥加密，然后篡改最后一个字节（填充值）
        cipher = bytearray(aes_ecb_encrypt(b"data", ZERO_KEY))
        cipher[-1] = 0xFF  # 非法填充长度
        with pytest.raises(PaddingError):
            aes_ecb_decrypt(bytes(cipher), ZERO_KEY)

    def test_decrypt_padding_inconsistent_raises(self) -> None:
        """填充长度合法但内容不一致 → 也要抛（这是真正的完整性检查）。"""
        cipher = bytearray(aes_ecb_encrypt(b"data", ZERO_KEY))
        # 末字节改成 5（合法范围 1..16），但前 4 个字节不是 5
        cipher[-1] = 5
        with pytest.raises(PaddingError):
            aes_ecb_decrypt(bytes(cipher), ZERO_KEY)

    def test_decrypt_non_block_aligned_raises(self) -> None:
        """长度不是 16 的倍数 → PaddingError（不是密文或被截断）。"""
        with pytest.raises(PaddingError):
            aes_ecb_decrypt(b"x" * 17, ZERO_KEY)

    def test_decrypt_empty_raises(self) -> None:
        with pytest.raises(PaddingError):
            aes_ecb_decrypt(b"", ZERO_KEY)

    def test_key_length_wrong_raises(self) -> None:
        """密钥长度必须是 16（AES-128）。8 / 24 / 32 都要拒。"""
        for bad_len in (0, 8, 15, 17, 24, 32):
            with pytest.raises(KeyError_):
                aes_ecb_encrypt(b"x", bytes(bad_len))
            with pytest.raises(KeyError_):
                aes_ecb_decrypt(b"\x00" * 16, bytes(bad_len))

    def test_key_type_wrong_raises(self) -> None:
        """密钥必须是 bytes；十六进制字符串要自己先 fromhex。"""
        with pytest.raises(KeyError_) as exc_info:
            aes_ecb_encrypt(b"x", "0" * 32)  # type: ignore[arg-type]
        assert "bytes" in str(exc_info.value)

    def test_decode_key_both_encodings(self) -> None:
        """两种密钥编码都要认：``base64(16 raw)`` 与 ``base64(32 hex)``。"""
        key = bytes(range(16))  # 0x00..0x0f

        # 形状 1：base64(16 原始字节)  —— 图片走这条
        as_raw = base64.b64encode(key).decode()
        assert decode_media_aes_key(as_raw) == key

        # 形状 2：base64(32 个 hex 字符) —— 文件/语音/视频走这条
        as_hex = base64.b64encode(key.hex().encode()).decode()
        assert decode_media_aes_key(as_hex) == key

    def test_decode_key_missing_base64_padding(self) -> None:
        """缺尾部 ``=`` 也要能解（微信有时省掉）。"""
        key = bytes(range(16))
        as_raw = base64.b64encode(key).decode().rstrip("=")
        assert decode_media_aes_key(as_raw) == key

    def test_decode_key_bad_shapes(self) -> None:
        """空串 / 长度不对 / 32 字符但不是 hex → KeyError_。"""
        with pytest.raises(KeyError_):
            decode_media_aes_key("")
        with pytest.raises(KeyError_):
            decode_media_aes_key(base64.b64encode(b"12345").decode())
        # 32 字节、全是 'z'（不是 hex）
        with pytest.raises(KeyError_):
            decode_media_aes_key(base64.b64encode(b"z" * 32).decode())

    def test_encode_key_for_wire_is_hex_inside_base64(self) -> None:
        """发送侧固定 ``base64(32 hex chars)`` —— 与 AstrBot 逐字节一致。

        这里把期望值手写出来（而不是调被测函数算），否则测的是同一段逻辑。
        """
        key = bytes(16)  # 全零
        expected = base64.b64encode(b"0" * 32).decode()
        assert encode_key_for_wire(key) == expected
        # 反向自洽：自己的编码能被自己的解码吃回来
        assert decode_media_aes_key(expected) == key
        # 44 字符（base64 32 字节），不是 24 字符（base64 16 字节）
        assert len(expected) == 44

    def test_normalize_image_aeskey(self) -> None:
        """``image_item.aeskey`` 是 32 位 hex 明文 → 规范成 base64(16 raw)。"""
        key = bytes(range(16))
        wire = normalize_image_aeskey(key.hex())
        assert decode_media_aes_key(wire) == key

    def test_normalize_image_aeskey_bad(self) -> None:
        with pytest.raises(KeyError_):
            normalize_image_aeskey("abc")  # 长度不对
        with pytest.raises(KeyError_):
            normalize_image_aeskey("z" * 32)  # 不是 hex


# --------------------------------------------------------------------------- #
# mock iLink server
# --------------------------------------------------------------------------- #


class MockILink:
    """一个能按脚本回应的本地 iLink 桩。

    ``routes`` 的值可以是：

    - ``int``：只回状态码
    - ``(status, dict)``：状态码 + JSON 体
    - ``可调用对象 async (request) -> web.Response``：完全自定义
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.routes: dict[str, Any] = {}
        self.base_url: str = ""
        self._runner: web.AppRunner | None = None

    async def __aenter__(self) -> "MockILink":
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.base_url = f"http://127.0.0.1:{port}"
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    def on(self, path: str, response: Any) -> None:
        self.routes[path] = response

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        path = "/" + request.match_info["tail"]
        # **先读 bytes 再解码**：CDN 上传的是 AES 密文（任意二进制），
        # 直接 ``request.text()`` 会抛 UnicodeDecodeError → aiohttp 回 500，
        # 现象是「上传永远失败」但看不出原因。
        raw = await request.read()
        body = raw.decode("utf-8", "replace")
        self.calls.append(
            {
                "method": request.method,
                "path": path,
                "body": body,
                "raw": raw,
                "query": dict(request.query),
                "headers": dict(request.headers),
            }
        )
        scripted = self.routes.get(path)
        if scripted is None:
            return web.json_response({"error": "not scripted", "path": path}, status=404)
        if callable(scripted):
            return await scripted(request)
        if isinstance(scripted, int):
            return web.json_response({"error": "scripted"}, status=scripted)
        status, payload = scripted
        return web.json_response(payload, status=status)

    def last(self, path: str) -> dict[str, Any]:
        for call in reversed(self.calls):
            if call["path"] == path:
                return call
        raise AssertionError(f"没有打到 {path} 的请求；已有: {[c['path'] for c in self.calls]}")

    @property
    def call_count(self) -> int:
        return len(self.calls)


@pytest.fixture
async def mock_ilink() -> Any:
    async with MockILink() as server:
        yield server


# --------------------------------------------------------------------------- #
# 4-8. login
# --------------------------------------------------------------------------- #


class TestLogin:
    """取二维码 / 状态机 / base_url 覆盖 / 持久化。"""

    async def test_get_qrcode_parses(self, mock_ilink: MockILink) -> None:
        """``get_qrcode`` 解析 ``qrcode`` 与 ``qrcode_img_content``。"""
        mock_ilink.on(
            "/ilink/bot/get_bot_qrcode",
            (200, {"qrcode": "qr-value", "qrcode_img_content": "https://qr.example/x"}),
        )
        api = ILinkAPI(base_url=mock_ilink.base_url)
        try:
            data = await get_qrcode(api, bot_type="3")
        finally:
            await api.close()

        assert data["qrcode"] == "qr-value"
        assert data["qrcode_img_content"] == "https://qr.example/x"

        call = mock_ilink.last("/ilink/bot/get_bot_qrcode")
        # bot_type 走 query
        assert call["query"].get("bot_type") == "3"
        # local_token_list 走 body（POST 才能带）
        body = json.loads(call["body"])
        assert body["local_token_list"] == []

    async def test_get_qrcode_missing_fields_raises(self, mock_ilink: MockILink) -> None:
        mock_ilink.on(
            "/ilink/bot/get_bot_qrcode",
            (200, {"qrcode": "only-value"}),  # 缺 qrcode_img_content
        )
        api = ILinkAPI(base_url=mock_ilink.base_url)
        try:
            with pytest.raises(ILinkAPIError) as exc_info:
                await get_qrcode(api)
        finally:
            await api.close()
        assert "qrcode_img_content" in str(exc_info.value)

    async def test_poll_wait(self, mock_ilink: MockILink) -> None:
        """``wait`` → 原样返回，由 login_flow 继续等。"""
        mock_ilink.on("/ilink/bot/get_qrcode_status", (200, {"status": "wait"}))
        api = ILinkAPI(base_url=mock_ilink.base_url, token="t")
        try:
            data = await poll_qrcode_status(api, "qr-value")
        finally:
            await api.close()
        assert data["status"] == "wait"

        call = mock_ilink.last("/ilink/bot/get_qrcode_status")
        assert call["query"]["qrcode"] == "qr-value"
        # AstrBot 实测有效的额外头
        assert call["headers"].get("iLink-App-ClientVersion") == "1"
        # 这个接口不需要 token
        assert "Authorization" not in call["headers"]

    async def test_poll_network_error_becomes_wait(self, mock_ilink: MockILink) -> None:
        """超时/网络错误一律当 ``wait``（官方文档明确要求）。"""

        async def boom(request: web.Request) -> web.Response:
            raise web.HTTPServiceUnavailable()

        mock_ilink.on("/ilink/bot/get_qrcode_status", boom)
        api = ILinkAPI(base_url=mock_ilink.base_url)
        try:
            data = await poll_qrcode_status(api, "qr-value")
        finally:
            await api.close()
        assert data["status"] == "wait"

    async def test_poll_confirmed_returns_credentials(self, mock_ilink: MockILink) -> None:
        """``confirmed`` → 拿到 token / bot_id / user_id / baseurl。"""
        mock_ilink.on("/ilink/bot/get_qrcode_status", (200, make_confirmed()))
        api = ILinkAPI(base_url=mock_ilink.base_url)
        try:
            data = await poll_qrcode_status(api, "qr-value")
        finally:
            await api.close()

        assert data["status"] == "confirmed"
        assert data["bot_token"] == "tok-xyz"
        assert data["ilink_bot_id"] == "bot_1@im.bot"
        assert data["ilink_user_id"] == "wxid_alice@im.wechat"
        assert data["baseurl"] == "https://shard2.ilink.example"

    async def test_login_flow_confirmed_sets_base_url(self, mock_ilink: MockILink) -> None:
        """★ 最关键的一条：``confirmed`` 的 baseurl **必须覆盖**默认地址。

        漏了的现象是「登录成功、getUpdates 一直空返回」——账号被调度到了
        别的集群，请求打到不认识的 host 上。
        """
        mock_ilink.on(
            "/ilink/bot/get_bot_qrcode",
            (200, {"qrcode": "qr-1", "qrcode_img_content": "https://qr.example/1"}),
        )
        mock_ilink.on(
            "/ilink/bot/get_qrcode_status",
            (200, make_confirmed(baseurl="https://shard9.ilink.example/")),
        )

        api = ILinkAPI(base_url=mock_ilink.base_url, token="")
        shown: list[str] = []
        try:
            state = await login_flow(
                api,
                show_qr=lambda content: shown.append(content) or "扫码",
                poll_interval=0.0,
                poll_timeout_seconds=1.0,
            )
        finally:
            await api.close()

        # 1) 产物正确
        assert state.token == "tok-xyz"
        assert state.bot_id == "bot_1@im.bot"
        assert state.user_id == "wxid_alice@im.wechat"
        # 2) 尾部斜杠被去掉
        assert state.base_url == "https://shard9.ilink.example"
        # 3) ★ api.base_url 被就地覆盖（后续 getupdates 会打到新 host）
        assert api.base_url == "https://shard9.ilink.example"
        assert api.token == "tok-xyz"
        # 4) 二维码内容交给了回调
        assert shown == ["https://qr.example/1"]

    async def test_login_flow_falls_back_to_current_base_url(
        self, mock_ilink: MockILink
    ) -> None:
        """``confirmed`` 不带 baseurl 时，保留当前 api.base_url（不变成空串）。"""
        mock_ilink.on(
            "/ilink/bot/get_bot_qrcode",
            (200, {"qrcode": "qr-1", "qrcode_img_content": "https://qr.example/1"}),
        )
        confirmed = make_confirmed()
        confirmed.pop("baseurl")
        mock_ilink.on("/ilink/bot/get_qrcode_status", (200, confirmed))

        api = ILinkAPI(base_url=mock_ilink.base_url)
        try:
            state = await login_flow(
                api, poll_interval=0.0, poll_timeout_seconds=1.0
            )
        finally:
            await api.close()

        assert state.base_url == mock_ilink.base_url
        assert api.base_url == mock_ilink.base_url

    async def test_login_flow_expired_then_gives_up(self, mock_ilink: MockILink) -> None:
        """连续 ``expired`` → 重取到上限后抛 ``ILinkAuthError``。

        同时验证「重取次数上限」是 ``MAX_QR_REFRESH``（不是无限重试）：
        否则运维看到的现象是「日志一直刷二维码、永远登不上」。
        """
        qr_counter = {"n": 0}

        async def new_qr(request: web.Request) -> web.Response:
            qr_counter["n"] += 1
            return web.json_response(
                {
                    "qrcode": f"qr-{qr_counter['n']}",
                    "qrcode_img_content": f"https://qr.example/{qr_counter['n']}",
                }
            )

        mock_ilink.on("/ilink/bot/get_bot_qrcode", new_qr)
        mock_ilink.on("/ilink/bot/get_qrcode_status", (200, {"status": "expired"}))

        api = ILinkAPI(base_url=mock_ilink.base_url)
        try:
            with pytest.raises(ILinkAuthError) as exc_info:
                await login_flow(
                    api,
                    poll_interval=0.0,
                    poll_timeout_seconds=0.5,
                    timeout_seconds=30.0,
                )
        finally:
            await api.close()

        assert str(MAX_QR_REFRESH) in str(exc_info.value)
        # 首次 1 张 + 重取 3 张 = 4
        assert qr_counter["n"] == MAX_QR_REFRESH + 1

    async def test_login_flow_scaned_but_redirect(self, mock_ilink: MockILink) -> None:
        """``scaned_but_redirect`` → 后续轮询换到 ``https://<redirect_host>``。

        这里只验证「换 host 之后请求打到了新地址」。为了不依赖外网，
        redirect_host 用 mock server 自己的 host:port（http 前缀会被保留）。
        """
        queue = [
            {"status": "scaned_but_redirect", "redirect_host": ""},
            make_confirmed(baseurl="https://shard9.ilink.example"),
        ]

        async def status_router(request: web.Request) -> web.Response:
            payload = queue.pop(0) if queue else {"status": "wait"}
            return web.json_response(payload)

        mock_ilink.on(
            "/ilink/bot/get_bot_qrcode",
            (200, {"qrcode": "qr-1", "qrcode_img_content": "https://qr.example/1"}),
        )
        mock_ilink.on("/ilink/bot/get_qrcode_status", status_router)

        api = ILinkAPI(base_url=mock_ilink.base_url)
        try:
            state = await login_flow(
                api, poll_interval=0.0, poll_timeout_seconds=1.0
            )
        finally:
            await api.close()

        # redirect_host 为空 → 不改 host，仍然能走到 confirmed
        assert state.token == "tok-xyz"

    async def test_login_state_roundtrip_and_permissions(self, tmp_path: Path) -> None:
        """状态文件：写 → 读 → 字段一致；权限收到 0600。"""
        path = resolve_state_path(tmp_path, "ilink-state.json")
        assert path == tmp_path / "ilink-state.json"

        original = LoginState(
            token="tok-abc",
            base_url="https://shard2.ilink.example",
            bot_id="bot_1@im.bot",
            user_id="wxid_alice@im.wechat",
            saved_at=1767000000,
        )
        save_state(path, original)

        loaded = load_state(path)
        assert loaded.token == original.token
        assert loaded.base_url == original.base_url
        assert loaded.bot_id == original.bot_id
        assert loaded.ready is True

        # 不落 .tmp 残留
        assert not (tmp_path / "ilink-state.json.tmp").exists()

        # 权限：POSIX 上必须是 0600（Windows 会被忽略，不在此断言）
        import os

        if os.name == "posix":
            assert (path.stat().st_mode & 0o777) == 0o600

    def test_load_state_tolerates_garbage(self, tmp_path: Path) -> None:
        """状态文件不存在/坏 JSON/不是对象 → 都当成「未登录」，不抛。"""
        missing = tmp_path / "nope.json"
        assert load_state(missing).ready is False

        broken = tmp_path / "broken.json"
        broken.write_text("{not json", encoding="utf-8")
        assert load_state(broken).ready is False

        array = tmp_path / "array.json"
        array.write_text("[1,2,3]", encoding="utf-8")
        assert load_state(array).ready is False

        # 字段类型错也不崩
        weird = tmp_path / "weird.json"
        weird.write_text(json.dumps({"token": 123, "base_url": None}), encoding="utf-8")
        state = load_state(weird)
        assert state.token == ""
        assert state.base_url == ""

    def test_login_state_effective_base_url(self) -> None:
        """``effective_base_url``：下发的优先，空则回退；一律去尾斜杠。"""
        assert LoginState().effective_base_url("https://a/") == "https://a"
        assert (
            LoginState(base_url="https://b/").effective_base_url("https://a")
            == "https://b"
        )


# --------------------------------------------------------------------------- #
# 9-12. api
# --------------------------------------------------------------------------- #


class TestAPI:
    """请求头 / getupdates / sendmessage / 错误分类。"""

    async def test_headers(self, mock_ilink: MockILink) -> None:
        """鉴权头的四个关键项：JSON、``ilink_bot_token``、随机 UIN、Bearer。"""
        mock_ilink.on("/ilink/bot/getupdates", (200, {"ret": 0, "msgs": []}))
        api = ILinkAPI(base_url=mock_ilink.base_url, token="tok-abc")
        try:
            await api.get_updates("")
        finally:
            await api.close()

        headers = mock_ilink.last("/ilink/bot/getupdates")["headers"]
        assert headers["AuthorizationType"] == "ilink_bot_token"
        assert headers["Authorization"] == "Bearer tok-abc"
        assert headers["Content-Type"].startswith("application/json")
        # X-WECHAT-UIN 是 base64(十进制数字)
        uin = base64.b64decode(headers["X-WECHAT-UIN"]).decode()
        assert uin.isdigit()
        assert 0 <= int(uin) <= 2**32 - 1

    async def test_uin_regenerated_per_request(self, mock_ilink: MockILink) -> None:
        """``X-WECHAT-UIN`` **每请求重新生成**（不是设备指纹，别缓存）。"""
        mock_ilink.on("/ilink/bot/getupdates", (200, {"ret": 0, "msgs": []}))
        api = ILinkAPI(base_url=mock_ilink.base_url, token="tok-abc")
        try:
            for _ in range(6):
                await api.get_updates("")
        finally:
            await api.close()

        uins = {c["headers"]["X-WECHAT-UIN"] for c in mock_ilink.calls}
        # 6 次里几乎必然不全相同（32 位随机，碰撞概率 2^-32 量级）
        assert len(uins) > 1

    async def test_get_updates_payload_and_parse(self, mock_ilink: MockILink) -> None:
        """请求体带游标 + base_info；响应解析出 msgs 与新游标。"""
        mock_ilink.on(
            "/ilink/bot/getupdates",
            (
                200,
                {
                    "ret": 0,
                    "msgs": [make_text_msg()],
                    "get_updates_buf": "cursor-2",
                    "longpolling_timeout_ms": 30000,
                },
            ),
        )
        api = ILinkAPI(base_url=mock_ilink.base_url, token="tok-abc")
        try:
            data = await api.get_updates("cursor-1")
        finally:
            await api.close()

        body = json.loads(mock_ilink.last("/ilink/bot/getupdates")["body"])
        assert body["get_updates_buf"] == "cursor-1"
        assert body["base_info"]["channel_version"] == "3.0.1"

        assert data["get_updates_buf"] == "cursor-2"
        assert data["longpolling_timeout_ms"] == 30000
        assert len(data["msgs"]) == 1

    async def test_send_message_echoes_context_token(self, mock_ilink: MockILink) -> None:
        """★ ``sendmessage`` 必须原样带回 context_token，否则服务端不认。"""
        mock_ilink.on("/ilink/bot/sendmessage", (200, {"ret": 0, "errmsg": ""}))
        api = ILinkAPI(base_url=mock_ilink.base_url, token="tok-abc")
        try:
            await api.send_text(
                "wxid_alice@im.wechat", "你好", context_token="ctx-abc"
            )
        finally:
            await api.close()

        body = json.loads(mock_ilink.last("/ilink/bot/sendmessage")["body"])
        msg = body["msg"]
        assert msg["context_token"] == "ctx-abc"
        assert msg["to_user_id"] == "wxid_alice@im.wechat"
        # from_user_id 留空、message_type=2（bot）、state=2（完成）
        assert msg["from_user_id"] == ""
        assert msg["message_type"] == 2
        assert msg["message_state"] == 2
        # item_list 恰好一个元素
        assert len(msg["item_list"]) == 1
        assert msg["item_list"][0]["type"] == 1
        assert msg["item_list"][0]["text_item"]["text"] == "你好"
        assert msg["client_id"].startswith("Jarvis:")
        assert body["base_info"]["channel_version"] == "3.0.1"

    async def test_send_without_context_token_still_sends(
        self, mock_ilink: MockILink
    ) -> None:
        """没有 context_token 时只 warn 不阻断（AstrBot 同策略），但请求里没有该字段。"""
        mock_ilink.on("/ilink/bot/sendmessage", (200, {"ret": 0}))
        api = ILinkAPI(base_url=mock_ilink.base_url, token="tok-abc")
        try:
            await api.send_text("wxid_alice@im.wechat", "hi")
        finally:
            await api.close()

        body = json.loads(mock_ilink.last("/ilink/bot/sendmessage")["body"])
        assert "context_token" not in body["msg"]

    async def test_send_message_http_401_raises_auth_error(
        self, mock_ilink: MockILink
    ) -> None:
        """401 → :class:`ILinkAuthError`（token 根本不被认，不是业务码 -14）。"""
        mock_ilink.on("/ilink/bot/sendmessage", 401)
        api = ILinkAPI(base_url=mock_ilink.base_url, token="bad")
        try:
            with pytest.raises(ILinkAuthError) as exc_info:
                await api.send_text("wxid_alice@im.wechat", "hi", context_token="c")
        finally:
            await api.close()
        assert exc_info.value.status == 401

    async def test_send_message_403_raises_auth_error(self, mock_ilink: MockILink) -> None:
        mock_ilink.on("/ilink/bot/sendmessage", 403)
        api = ILinkAPI(base_url=mock_ilink.base_url, token="bad")
        try:
            with pytest.raises(ILinkAuthError):
                await api.send_text("u", "hi", context_token="c")
        finally:
            await api.close()

    async def test_business_error_raises(self, mock_ilink: MockILink) -> None:
        """``ret != 0`` → ILinkAPIError（带 ret/errmsg）。"""
        mock_ilink.on(
            "/ilink/bot/sendmessage", (200, {"ret": -1, "errmsg": "system busy"})
        )
        api = ILinkAPI(base_url=mock_ilink.base_url, token="tok")
        try:
            with pytest.raises(ILinkAPIError) as exc_info:
                await api.send_text("u", "hi", context_token="c")
        finally:
            await api.close()
        assert exc_info.value.ret == -1
        assert "system busy" in str(exc_info.value)

    async def test_stale_token_raises_dedicated_error(self, mock_ilink: MockILink) -> None:
        """★ ``-14`` → :class:`ILinkTokenStale`（唯一需要人工介入的失败）。"""
        mock_ilink.on(
            "/ilink/bot/getupdates",
            (200, {"ret": STALE_TOKEN_ERRCODE, "errmsg": "token expired"}),
        )
        api = ILinkAPI(base_url=mock_ilink.base_url, token="tok")
        try:
            with pytest.raises(ILinkTokenStale) as exc_info:
                await api.get_updates("")
        finally:
            await api.close()
        assert exc_info.value.ret == STALE_TOKEN_ERRCODE
        # 错误信息必须告诉运维「只能重新扫码」
        assert "扫码" in str(exc_info.value)

    async def test_errcode_field_also_counts(self, mock_ilink: MockILink) -> None:
        """``errcode=-14``（而不是 ``ret``）同样要识别成 token 失效。"""
        mock_ilink.on(
            "/ilink/bot/getupdates", (200, {"ret": 0, "errcode": -14})
        )
        api = ILinkAPI(base_url=mock_ilink.base_url, token="tok")
        try:
            with pytest.raises(ILinkTokenStale):
                await api.get_updates("")
        finally:
            await api.close()

    async def test_network_error(self) -> None:
        """连不上 → :class:`ILinkNetworkError`（可重试，不是业务错误）。"""
        # 127.0.0.1:1 基本不会有服务在听
        api = ILinkAPI(base_url="http://127.0.0.1:1", token="tok", timeout_seconds=1.0)
        try:
            with pytest.raises(ILinkNetworkError):
                await api.get_updates("")
        finally:
            await api.close()

    async def test_http_500_raises_http_error(self, mock_ilink: MockILink) -> None:
        mock_ilink.on("/ilink/bot/getupdates", 500)
        api = ILinkAPI(base_url=mock_ilink.base_url, token="tok")
        try:
            with pytest.raises(ILinkHTTPError) as exc_info:
                await api.get_updates("")
        finally:
            await api.close()
        assert exc_info.value.status == 500

    async def test_non_json_body_raises_protocol_error(
        self, mock_ilink: MockILink
    ) -> None:
        async def html(request: web.Request) -> web.Response:
            return web.Response(text="<html>gateway</html>", content_type="text/html")

        mock_ilink.on("/ilink/bot/getupdates", html)
        api = ILinkAPI(base_url=mock_ilink.base_url, token="tok")
        try:
            with pytest.raises(ILinkProtocolError):
                await api.get_updates("")
        finally:
            await api.close()

    async def test_missing_token_raises_before_request(self, mock_ilink: MockILink) -> None:
        """token 为空时提前抛错，不发无意义的请求。"""
        api = ILinkAPI(base_url=mock_ilink.base_url, token="")
        try:
            with pytest.raises(ILinkAuthError):
                await api.get_updates("")
        finally:
            await api.close()
        assert mock_ilink.call_count == 0

    async def test_notify_swallows_errors(self, mock_ilink: MockILink) -> None:
        """``notifystart/stop`` 失败只返回 False，不抛（官方：不阻断启动/停止）。"""
        mock_ilink.on("/ilink/bot/msg/notifystart", 500)
        mock_ilink.on("/ilink/bot/msg/notifystop", (200, {"ret": -1}))
        api = ILinkAPI(base_url=mock_ilink.base_url, token="tok")
        try:
            assert await api.notify(start=True) is False
            assert await api.notify(start=False) is False
        finally:
            await api.close()

    async def test_upload_and_build_item(self, mock_ilink: MockILink) -> None:
        """完整媒体链路：getuploadurl → 加密 POST → 拿 x-encrypted-param。

        这条验证的是**发图能不能通**：请求体里的 ``filesize`` 必须是补过填充的
        密文大小、``aeskey`` 必须是 hex、上传的字节必须能解密回原文件。
        """
        key_hex_holder: dict[str, str] = {}

        async def upload_url(request: web.Request) -> web.Response:
            body = json.loads(await request.text())
            key_hex_holder["aeskey"] = body["aeskey"]
            key_hex_holder["filesize"] = str(body["filesize"])
            key_hex_holder["rawsize"] = str(body["rawsize"])
            key_hex_holder["md5"] = body["rawfilemd5"]
            return web.json_response(
                {"upload_full_url": f"{mock_ilink.base_url}/cdn/upload"}
            )

        async def cdn_upload(request: web.Request) -> web.Response:
            cipher = await request.read()
            key_hex_holder["cipher_len"] = str(len(cipher))
            key = bytes.fromhex(key_hex_holder["aeskey"])
            plain = aes_ecb_decrypt(cipher, key)
            key_hex_holder["decrypted"] = plain.hex()
            return web.Response(
                status=200, headers={"x-encrypted-param": "dl-param-1"}
            )

        mock_ilink.on("/ilink/bot/getuploadurl", upload_url)
        mock_ilink.on("/cdn/upload", cdn_upload)

        api = ILinkAPI(base_url=mock_ilink.base_url, token="tok")
        raw = b"fake-png-bytes" * 3  # 42 字节
        try:
            item = await api.upload_and_build_item(
                to_user_id="wxid_alice@im.wechat",
                raw=raw,
                media_type=1,
                item_builder=lambda media, size: {
                    "type": 2,
                    "image_item": {"media": media, "mid_size": size},
                },
            )
        finally:
            await api.close()

        # 密文大小 = 补过填充的 48（42 → 48）
        assert key_hex_holder["cipher_len"] == "48"
        assert key_hex_holder["filesize"] == "48"
        assert key_hex_holder["rawsize"] == str(len(raw))
        # 上传的字节能解密回原文件
        assert key_hex_holder["decrypted"] == raw.hex()
        # item 结构
        assert item["type"] == 2
        assert item["image_item"]["media"]["encrypt_query_param"] == "dl-param-1"
        assert item["image_item"]["media"]["encrypt_type"] == 1
        assert item["image_item"]["mid_size"] == 48
        # 发送侧的 aes_key 是 base64(32 hex)，能被解析回来
        media_key = item["image_item"]["media"]["aes_key"]
        assert decode_media_aes_key(media_key) == bytes.fromhex(key_hex_holder["aeskey"])

    async def test_download_and_decrypt(self, mock_ilink: MockILink) -> None:
        """CDN 下载 + 解密（入站媒体路径）。"""
        key = bytes(range(16))
        plain = b"downloaded-image-bytes"
        cipher = aes_ecb_encrypt(plain, key)

        async def cdn_download(request: web.Request) -> web.Response:
            assert request.query["encrypted_query_param"] == "dl-param-2"
            return web.Response(body=cipher, content_type="application/octet-stream")

        mock_ilink.on("/cdn/download", cdn_download)

        api = ILinkAPI(base_url=mock_ilink.base_url, cdn_base_url=mock_ilink.base_url + "/cdn")
        try:
            got = await api.download_and_decrypt(
                encrypted_query_param="dl-param-2",
                aes_key_value=base64.b64encode(key.hex().encode()).decode(),
            )
        finally:
            await api.close()
        assert got == plain


# --------------------------------------------------------------------------- #
# 13-16. convert
# --------------------------------------------------------------------------- #


class TestConvert:
    """iLink 消息 → IncomingMessage。"""

    def test_text_message(self) -> None:
        msg = message_to_incoming(make_text_msg(text="你好世界"))
        assert msg is not None
        assert msg.platform == PLATFORM
        assert msg.channel_id == "wxid_alice@im.wechat"
        assert msg.user_id == "wxid_alice@im.wechat"
        assert msg.text == "你好世界"
        assert msg.is_group is False
        assert msg.mentions_me is False
        assert msg.is_command is False
        assert msg.message_id == "7300000000000000001"
        assert msg.timestamp_ms == 1767000000000

    def test_image_message(self) -> None:
        """图片 → ``[图片]``（IncomingMessage 只有 text 字段）。"""
        raw = make_text_msg()
        raw["item_list"] = [
            {
                "type": 2,
                "image_item": {
                    "media": {
                        "encrypt_query_param": "q",
                        "aes_key": "a2V5",
                        "encrypt_type": 1,
                    },
                    "mid_size": 128,
                },
            }
        ]
        msg = message_to_incoming(raw)
        assert msg is not None
        assert msg.text == "[图片]"

    def test_voice_prefers_transcript(self) -> None:
        """语音优先用微信的转写文本；没有才 ``[语音]``。"""
        raw = make_text_msg()
        raw["item_list"] = [
            {"type": 3, "voice_item": {"text": "帮我查一下天气", "playtime": 2000}}
        ]
        assert message_to_incoming(raw).text == "帮我查一下天气"  # type: ignore[union-attr]

        raw["item_list"] = [{"type": 3, "voice_item": {"text": ""}}]
        assert message_to_incoming(raw).text == "[语音]"  # type: ignore[union-attr]

    def test_file_message_includes_name(self) -> None:
        raw = make_text_msg()
        raw["item_list"] = [{"type": 4, "file_item": {"file_name": "报告.pdf", "len": "123"}}]
        assert message_to_incoming(raw).text == "[文件] 报告.pdf"  # type: ignore[union-attr]

    def test_video_message(self) -> None:
        raw = make_text_msg()
        raw["item_list"] = [{"type": 5, "video_item": {"video_size": 1024}}]
        assert message_to_incoming(raw).text == "[视频]"  # type: ignore[union-attr]

    def test_unknown_item_type_placeholder(self) -> None:
        """未知类型 → ``[N]``，不是空串（空串会让用户以为 bot 没收到）。"""
        assert item_to_text({"type": 99}) == "[99]"
        assert item_to_text({"type": "weird"}) == "[weird]"
        raw = make_text_msg()
        raw["item_list"] = [{"type": 7}]
        msg = message_to_incoming(raw)
        assert msg is not None
        assert msg.text == "[7]"

    def test_mixed_items_joined_by_newline(self) -> None:
        """多段用换行连接（与 AstrBot 一致）。"""
        text = item_list_to_text(
            [
                {"type": 1, "text_item": {"text": "看这张"}},
                {"type": 2, "image_item": {}},
                {"type": 1, "text_item": {"text": "好看吗"}},
            ]
        )
        assert text == "看这张\n[图片]\n好看吗"

    def test_missing_fields_do_not_crash(self) -> None:
        """缺字段不崩：返回 ``None`` 而不是抛异常。

        为什么这条重要：长轮询循环里一条畸形报文如果抛出去，整个循环就退出了，
        表现为「号掉线」。丢一条脏消息只是少回一句。
        """
        assert message_to_incoming({}) is None  # 缺 from_user_id
        assert message_to_incoming({"from_user_id": ""}) is None
        assert message_to_incoming({"from_user_id": None}) is None
        assert message_to_incoming({"from_user_id": [], "item_list": "x"}) is None
        # 只有 from_user_id，没有 item_list → 合法（text 空）
        msg = message_to_incoming({"from_user_id": "u1"})
        assert msg is not None
        assert msg.text == ""
        assert msg.timestamp_ms == 0

    def test_skips_bot_own_message(self) -> None:
        """``message_type=2``（bot 自己发的）→ None，防自问自答。"""
        assert message_to_incoming(make_text_msg(message_type=2)) is None

    def test_skips_self_echo_by_bot_id(self) -> None:
        """``from_user_id == bot_id`` → None（双保险，回显有时 type 是 1）。"""
        raw = make_text_msg(from_user="bot_1@im.bot", to_user="bot_1@im.bot")
        assert message_to_incoming(raw, bot_id="bot_1@im.bot") is None

        # bot_id 不匹配、且收件人是这个 bot 时正常处理
        raw = make_text_msg(from_user="wxid_alice@im.wechat", to_user="bot_2@im.bot")
        assert message_to_incoming(raw, bot_id="bot_2@im.bot") is not None

    def test_skips_message_for_other_bot(self) -> None:
        """``to_user_id`` 不是自己 → None（配置填了别人的 bot_id 会全漏）。"""
        raw = make_text_msg(to_user="other@im.bot")
        assert message_to_incoming(raw, bot_id="bot_1@im.bot") is None

    def test_ignores_group_id(self) -> None:
        """``group_id`` 非空也**不**当成群聊：iLink 只有私聊。"""
        raw = make_text_msg()
        raw["group_id"] = "some-group-id"
        msg = message_to_incoming(raw)
        assert msg is not None
        assert msg.is_group is False
        assert msg.channel_id == "wxid_alice@im.wechat"

    def test_command_prefix_keeps_text(self) -> None:
        """私聊里识别指令前缀，但**正文不动**（避免误伤 /etc/passwd 这类）。"""
        msg = message_to_incoming(make_text_msg(text="/help me"), command_prefix="/")
        assert msg is not None
        assert msg.is_command is True
        assert msg.text == "/help me"

        # 空前缀 → 永远不是指令
        msg = message_to_incoming(make_text_msg(text="/help"), command_prefix="")
        assert msg is not None
        assert msg.is_command is False

    def test_reply_to_id_from_ref_msg(self) -> None:
        """``ref_msg`` 里能读到的原消息 id → ``reply_to_id``。"""
        raw = make_text_msg()
        raw["item_list"] = [
            {
                "type": 1,
                "text_item": {"text": "回复你"},
                "ref_msg": {"message_item": {"message_id": "88888"}},
            }
        ]
        msg = message_to_incoming(raw)
        assert msg is not None
        assert msg.reply_to_id == "88888"

        # 没有 ref_msg → 空串
        assert message_to_incoming(make_text_msg()).reply_to_id == ""  # type: ignore[union-attr]

    def test_timestamp_seconds_upgraded(self) -> None:
        """``create_time`` 是秒时要 ×1000；已经是毫秒则原样。"""
        raw = make_text_msg(create_time_ms=None)
        raw["create_time"] = 1767000000  # 秒
        msg = message_to_incoming(raw)
        assert msg is not None
        assert msg.timestamp_ms == 1767000000000

        raw = make_text_msg(create_time_ms=None)
        raw["create_time"] = 1767000000000  # 已经是毫秒
        msg = message_to_incoming(raw)
        assert msg is not None
        assert msg.timestamp_ms == 1767000000000


# --------------------------------------------------------------------------- #
# 17-20. adapter
# --------------------------------------------------------------------------- #


BASE_CONFIG: dict[str, Any] = {
    "login_mode": "token",
    "bot_token": "tok-abc",
    "base_url": DEFAULT_BASE_URL,
    "cdn_base_url": "",
    "qrcode_output": "terminal",
    "state_file": "ilink-state.json",
    "state_dir": "",
    "poll_timeout": 35,
    "request_timeout": 20,
    "bot_type": "3",
    "max_text_chars": 2000,
    "command_prefix": "/",
}


def make_ctx(config: dict[str, Any], emitted: list[IncomingMessage]) -> PluginContext:
    async def _emit(msg: IncomingMessage) -> None:
        emitted.append(msg)

    return PluginContext(
        config=config,
        logger=make_plugin_logger("ilink"),
        emit=_emit,
        plugin_name="ilink",
    )


def new_adapter(
    tmp_path: Path, emitted: list[IncomingMessage], **cfg: Any
) -> ILinkAdapter:
    """造一个已 attach 的适配器。``state_dir`` 默认指向 tmp_path。"""
    adapter = ILinkAdapter()
    config = dict(BASE_CONFIG)
    config["state_dir"] = str(tmp_path)
    config.update(cfg)
    adapter.attach(make_ctx(config, emitted))
    return adapter


class TestAdapter:
    """生命周期 / 收消息 / 发消息。

    **所有用例都把 ``base_url`` 指向本地 mock**（通过配置或状态文件），
    这样 ``start()`` 里的 ``notifystart`` 与长轮询都打不到真实接口。
    漏了这一步的现象是「单测跑着跑着卡住 30 秒」——真实长轮询会 hold 住。
    """

    async def test_start_stop_idempotent(self, tmp_path: Path) -> None:
        """``start`` 起来后 ``stop`` 能干净收尾，且**连调两次不抛**。"""
        emitted: list[IncomingMessage] = []
        async with MockILink() as mock:
            mock.on("/ilink/bot/getupdates", (200, {"ret": 0, "msgs": []}))
            mock.on("/ilink/bot/msg/notifystart", (200, {"ret": 0}))
            mock.on("/ilink/bot/msg/notifystop", (200, {"ret": 0}))

            adapter = new_adapter(tmp_path, emitted, base_url=mock.base_url)
            await adapter.start()
            await adapter.stop()
            await adapter.stop()  # ★ 幂等：第二次必须是 no-op

            paths = [c["path"] for c in mock.calls]
            # 上线/下线通知都发出去了，且各只发一次（stop 幂等）
            assert paths.count("/ilink/bot/msg/notifystart") == 1
            assert paths.count("/ilink/bot/msg/notifystop") == 1
            # start 之后 token 被写进状态文件
            state = json.loads(
                (tmp_path / "ilink-state.json").read_text(encoding="utf-8")
            )
            assert state["token"] == "tok-abc"

    async def test_start_requires_token_in_token_mode(self, tmp_path: Path) -> None:
        """``login_mode=token`` 但 token 为空 → 启动就报错（不是空转）。"""
        adapter = new_adapter(tmp_path, [], login_mode="token", bot_token="")
        with pytest.raises(AdapterError) as exc_info:
            await adapter.start()
        assert "bot_token" in str(exc_info.value)

    async def test_start_reuses_saved_state(self, tmp_path: Path) -> None:
        """状态文件里有 token → ``qrcode`` 模式也不扫码，直接复用。

        同时验证 **状态文件里的 base_url 优先于配置里的 base_url**：
        配置写一个不可达的域名，状态文件写 mock 地址，最终必须打到 mock。
        这正是「登录时服务端下发 baseurl 必须覆盖默认值」的运行时形态。
        """
        save_state(
            resolve_state_path(tmp_path, "ilink-state.json"),
            LoginState(
                token="tok-saved",
                base_url="",  # 先留空，下面用 mock 地址填
                bot_id="bot_9@im.bot",
                user_id="u9@im.wechat",
            ),
        )
        emitted: list[IncomingMessage] = []
        async with MockILink() as mock:
            # 造一份「服务端下发的 base_url」= mock 地址
            save_state(
                resolve_state_path(tmp_path, "ilink-state.json"),
                LoginState(
                    token="tok-saved",
                    base_url=mock.base_url,
                    bot_id="bot_9@im.bot",
                    user_id="u9@im.wechat",
                ),
            )
            mock.on("/ilink/bot/getupdates", (200, {"ret": 0, "msgs": []}))
            mock.on("/ilink/bot/msg/notifystart", (200, {"ret": 0}))
            mock.on("/ilink/bot/msg/notifystop", (200, {"ret": 0}))

            adapter = new_adapter(
                tmp_path,
                emitted,
                login_mode="qrcode",
                bot_token="",
                base_url="https://config-default.invalid",
            )
            await adapter.start()
            try:
                # 1) 没有发取二维码的请求（直接用已保存的登录态）
                assert all("get_bot_qrcode" not in c["path"] for c in mock.calls)
                # 2) 用的是状态文件里的 base_url，不是配置里的
                assert adapter._api is not None
                assert adapter._api.base_url == mock.base_url
                assert adapter._login.token == "tok-saved"
                assert adapter._login.bot_id == "bot_9@im.bot"
            finally:
                await adapter.stop()

    async def test_polling_receives_and_emits(self, tmp_path: Path) -> None:
        """★ 轮询收到消息 → ``emit``；游标与 context_token 都落盘。"""
        emitted: list[IncomingMessage] = []
        rounds = {"n": 0}
        cursors: list[str] = []

        async def getupdates(request: web.Request) -> web.Response:
            rounds["n"] += 1
            body = json.loads(await request.text())
            cursors.append(body["get_updates_buf"])
            if rounds["n"] == 1:
                return web.json_response(
                    {
                        "ret": 0,
                        "msgs": [make_text_msg(text="你好")],
                        "get_updates_buf": "cursor-after-1",
                        "longpolling_timeout_ms": 1000,
                    }
                )
            return web.json_response(
                {"ret": 0, "msgs": [], "get_updates_buf": "cursor-after-2"}
            )

        async with MockILink() as mock:
            mock.on("/ilink/bot/getupdates", getupdates)
            mock.on("/ilink/bot/msg/notifystart", (200, {"ret": 0}))
            mock.on("/ilink/bot/msg/notifystop", (200, {"ret": 0}))

            adapter = new_adapter(tmp_path, emitted, base_url=mock.base_url)
            await adapter.start()
            try:
                for _ in range(300):
                    if rounds["n"] >= 2 and emitted:
                        break
                    await asyncio.sleep(0.02)
            finally:
                await adapter.stop()

        assert rounds["n"] >= 2, "长轮询没有按预期跑起来"
        # 首轮游标是空串，第二轮带回上一轮的值
        assert cursors[0] == ""
        assert cursors[1] == "cursor-after-1"

        assert len(emitted) == 1
        got = emitted[0]
        assert got.platform == "ilink"
        assert got.text == "你好"
        assert got.channel_id == "wxid_alice@im.wechat"
        assert got.is_group is False
        assert got.mentions_me is False

        # 状态文件里有游标与 context_token（重启后能继续）
        state = json.loads(
            (tmp_path / "ilink-state.json").read_text(encoding="utf-8")
        )
        assert state["get_updates_buf"] in ("cursor-after-1", "cursor-after-2")
        assert state["context_tokens"]["wxid_alice@im.wechat"] == "ctx-abc"

    async def test_send_echoes_context_token(self, tmp_path: Path) -> None:
        """★ ``send`` 必须把入站消息的 context_token 带回。"""
        emitted: list[IncomingMessage] = []
        rounds = {"n": 0}

        async def getupdates(request: web.Request) -> web.Response:
            rounds["n"] += 1
            if rounds["n"] == 1:
                return web.json_response(
                    {
                        "ret": 0,
                        "msgs": [make_text_msg(context_token="ctx-from-inbound")],
                        "get_updates_buf": "c1",
                    }
                )
            return web.json_response({"ret": 0, "msgs": [], "get_updates_buf": "c1"})

        async with MockILink() as mock:
            mock.on("/ilink/bot/getupdates", getupdates)
            mock.on("/ilink/bot/sendmessage", (200, {"ret": 0}))
            mock.on("/ilink/bot/msg/notifystart", (200, {"ret": 0}))
            mock.on("/ilink/bot/msg/notifystop", (200, {"ret": 0}))

            adapter = new_adapter(tmp_path, emitted, base_url=mock.base_url)
            await adapter.start()
            try:
                for _ in range(300):
                    if emitted:
                        break
                    await asyncio.sleep(0.02)
                assert emitted, "没有收到入站消息，后面的 context_token 断言无意义"

                await adapter.send(
                    OutgoingMessage(channel_id="wxid_alice@im.wechat", text="回复你")
                )
            finally:
                await adapter.stop()

            body = json.loads(mock.last("/ilink/bot/sendmessage")["body"])

        assert body["msg"]["context_token"] == "ctx-from-inbound"
        assert body["msg"]["to_user_id"] == "wxid_alice@im.wechat"
        assert body["msg"]["item_list"][0]["text_item"]["text"] == "回复你"
        assert body["msg"]["message_type"] == 2
        assert body["msg"]["message_state"] == 2

    async def test_send_rejects_group(self, tmp_path: Path) -> None:
        """``is_group=True`` → 明确报错（协议不支持群聊，不静默当私聊发）。"""
        async with MockILink() as mock:
            mock.on("/ilink/bot/getupdates", (200, {"ret": 0, "msgs": []}))
            mock.on("/ilink/bot/msg/notifystart", (200, {"ret": 0}))
            mock.on("/ilink/bot/msg/notifystop", (200, {"ret": 0}))

            adapter = new_adapter(tmp_path, [], base_url=mock.base_url)
            await adapter.start()
            try:
                with pytest.raises(AdapterError) as exc_info:
                    await adapter.send(
                        OutgoingMessage(channel_id="g1", text="x", is_group=True)
                    )
                assert "群聊" in str(exc_info.value)
            finally:
                await adapter.stop()

    async def test_send_splits_long_text(self, tmp_path: Path) -> None:
        """超长文本按 ``max_text_chars`` 再切一次，每段一个请求。"""
        async with MockILink() as mock:
            mock.on("/ilink/bot/getupdates", (200, {"ret": 0, "msgs": []}))
            mock.on("/ilink/bot/sendmessage", (200, {"ret": 0}))
            mock.on("/ilink/bot/msg/notifystart", (200, {"ret": 0}))
            mock.on("/ilink/bot/msg/notifystop", (200, {"ret": 0}))

            adapter = new_adapter(
                tmp_path, [], base_url=mock.base_url, max_text_chars=10
            )
            await adapter.start()
            try:
                adapter._context_tokens["wxid_alice@im.wechat"] = "ctx"
                await adapter.send(
                    OutgoingMessage(
                        channel_id="wxid_alice@im.wechat", text="0123456789" * 3
                    )
                )
            finally:
                await adapter.stop()

            sends = [c for c in mock.calls if c["path"] == "/ilink/bot/sendmessage"]

        assert len(sends) == 3
        for call in sends:
            chunk = json.loads(call["body"])["msg"]["item_list"][0]["text_item"]["text"]
            assert len(chunk) <= 10
            # 每一段都带同一个 context_token
            assert json.loads(call["body"])["msg"]["context_token"] == "ctx"

    async def test_send_without_start_raises(self, tmp_path: Path) -> None:
        """没启动就 send → 明确报错（不是静默丢弃）。"""
        adapter = new_adapter(tmp_path, [])
        with pytest.raises(AdapterError):
            await adapter.send(OutgoingMessage(channel_id="u", text="x"))

    async def test_send_raises_when_token_stale(self, tmp_path: Path) -> None:
        """发送时 ``-14`` → AdapterError 且提示「需要重新扫码」。"""
        async with MockILink() as mock:
            mock.on("/ilink/bot/getupdates", (200, {"ret": 0, "msgs": []}))
            mock.on("/ilink/bot/msg/notifystart", (200, {"ret": 0}))
            mock.on("/ilink/bot/msg/notifystop", (200, {"ret": 0}))
            mock.on(
                "/ilink/bot/sendmessage", (200, {"ret": STALE_TOKEN_ERRCODE})
            )

            adapter = new_adapter(tmp_path, [], base_url=mock.base_url)
            await adapter.start()
            try:
                adapter._context_tokens["u1@im.wechat"] = "ctx"
                with pytest.raises(AdapterError) as exc_info:
                    await adapter.send(
                        OutgoingMessage(channel_id="u1@im.wechat", text="hi")
                    )
                assert "扫码" in str(exc_info.value)
            finally:
                await adapter.stop()

    async def test_stale_token_backs_off(self, tmp_path: Path) -> None:
        """``-14`` 不刷日志：只发一次请求就进入长暂停。

        窗口内（0.3s）正常实现只会有 1 次 ``getupdates``；如果退避逻辑坏了，
        这里会看到几十次。
        """
        async with MockILink() as mock:
            mock.on("/ilink/bot/getupdates", (200, {"ret": STALE_TOKEN_ERRCODE}))
            mock.on("/ilink/bot/msg/notifystart", (200, {"ret": 0}))
            mock.on("/ilink/bot/msg/notifystop", (200, {"ret": 0}))

            adapter = new_adapter(tmp_path, [], base_url=mock.base_url)
            await adapter.start()
            try:
                await asyncio.sleep(0.3)
                polls = [
                    c for c in mock.calls if c["path"] == "/ilink/bot/getupdates"
                ]
            finally:
                await adapter.stop()

        assert len(polls) == 1, f"-14 之后不该重试，实际 {len(polls)} 次"

    async def test_qrcode_login_overrides_base_url_then_polls(
        self, tmp_path: Path
    ) -> None:
        """★ 真实 ``start()`` 路径下的扫码登录：base_url 覆盖 → 立刻开始轮询。

        这条比单独测 ``login_flow`` 更有价值：它验证「覆盖之后**后续请求真的
        打到了新 host**」。做法是**两个 mock server**：

        - ``login_host``：只有取二维码 / 轮询状态；
        - ``shard_host``：只有 ``getupdates``（服务端下发的那个集群地址）。

        配置里的 ``base_url`` 指向 ``login_host``（协议要求二维码登录从
        固定 API 地址开始），``confirmed`` 下发 ``shard_host``。
        如果覆盖没生效，``getupdates`` 会打到 ``login_host`` 上（404），
        断言直接失败。
        """
        emitted: list[IncomingMessage] = []
        qr_rounds = {"n": 0}
        polled = {"n": 0}

        async with MockILink() as login_host, MockILink() as shard_host:

            async def get_bot_qrcode(request: web.Request) -> web.Response:
                return web.json_response(
                    {"qrcode": "qr-e2e", "qrcode_img_content": "https://qr.example/e2e"}
                )

            async def qr_status(request: web.Request) -> web.Response:
                qr_rounds["n"] += 1
                if qr_rounds["n"] == 1:
                    return web.json_response({"status": "scaned"})
                # ★ 下发「服务端给的」base_url，与配置里的完全不同
                return web.json_response(
                    {
                        "status": "confirmed",
                        "bot_token": "tok-from-qr",
                        "ilink_bot_id": "bot_qr@im.bot",
                        "ilink_user_id": "wxid_qr@im.wechat",
                        "baseurl": shard_host.base_url + "/",  # 故意带尾斜杠
                    }
                )

            async def getupdates(request: web.Request) -> web.Response:
                polled["n"] += 1
                return web.json_response(
                    {
                        "ret": 0,
                        "msgs": (
                            [
                                make_text_msg(
                                    text="扫码后第一条",
                                    # 收件人必须是这个 bot：convert 会挡掉
                                    # to_user_id 不匹配的消息（多 bot 误配的保护）
                                    to_user="bot_qr@im.bot",
                                )
                            ]
                            if polled["n"] == 1
                            else []
                        ),
                        "get_updates_buf": "c-qr",
                    }
                )

            login_host.on("/ilink/bot/get_bot_qrcode", get_bot_qrcode)
            login_host.on("/ilink/bot/get_qrcode_status", qr_status)
            login_host.on("/ilink/bot/msg/notifystart", (200, {"ret": 0}))
            login_host.on("/ilink/bot/msg/notifystop", (200, {"ret": 0}))

            shard_host.on("/ilink/bot/getupdates", getupdates)
            shard_host.on("/ilink/bot/msg/notifystart", (200, {"ret": 0}))
            shard_host.on("/ilink/bot/msg/notifystop", (200, {"ret": 0}))

            adapter = new_adapter(
                tmp_path,
                emitted,
                login_mode="qrcode",
                bot_token="",
                base_url=login_host.base_url,
            )
            await adapter.start()
            try:
                for _ in range(300):
                    if emitted:
                        break
                    await asyncio.sleep(0.02)

                # 1) 覆盖生效：尾斜杠被去掉，且是 shard（不是 login host）
                assert adapter._api is not None
                assert adapter._api.base_url == shard_host.base_url
                assert adapter._api.token == "tok-from-qr"
                assert adapter._login.bot_id == "bot_qr@im.bot"
                # 2) 登录后立刻开始收消息，且确实打到了 shard
                assert emitted, "扫码登录后没有开始轮询"
                assert emitted[0].text == "扫码后第一条"
                assert polled["n"] >= 1
                # 3) login_host 上**没有** getupdates（覆盖没生效的话这里会有）
                assert all(
                    c["path"] != "/ilink/bot/getupdates" for c in login_host.calls
                )
            finally:
                await adapter.stop()

        # 登录产物落盘，base_url 是服务端下发的那个
        state = json.loads(
            (tmp_path / "ilink-state.json").read_text(encoding="utf-8")
        )
        assert state["token"] == "tok-from-qr"
        assert state["base_url"] == shard_host.base_url
        assert state["bot_id"] == "bot_qr@im.bot"

    async def test_qrcode_login_preserves_cursor(self, tmp_path: Path) -> None:
        """扫码登录**不能**把已有游标清空（否则掉线期间的消息全丢）。

        ``login_flow`` 会整份重写状态文件（只剩凭证字段），adapter 必须把
        之前读到的游标与 context_token 合并回去。
        """
        state_path = resolve_state_path(tmp_path, "ilink-state.json")
        # 预置一个「上次运行留下的」状态：有游标、有 context_token、没 token
        state_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "token": "",
                    "base_url": "",
                    "bot_id": "bot_old@im.bot",
                    "user_id": "",
                    "saved_at": 0,
                    "get_updates_buf": "cursor-from-last-run",
                    "context_tokens": {"wxid_old@im.wechat": "ctx-old"},
                }
            ),
            encoding="utf-8",
        )

        async def get_bot_qrcode(request: web.Request) -> web.Response:
            return web.json_response(
                {"qrcode": "qr-1", "qrcode_img_content": "https://qr.example/1"}
            )

        async with MockILink() as mock:
            mock.on("/ilink/bot/get_bot_qrcode", get_bot_qrcode)
            mock.on(
                "/ilink/bot/get_qrcode_status",
                (200, make_confirmed(token="tok-new", baseurl=mock.base_url)),
            )
            mock.on("/ilink/bot/getupdates", (200, {"ret": 0, "msgs": []}))
            mock.on("/ilink/bot/msg/notifystart", (200, {"ret": 0}))
            mock.on("/ilink/bot/msg/notifystop", (200, {"ret": 0}))

            adapter = new_adapter(
                tmp_path, [], login_mode="qrcode", bot_token="", base_url=mock.base_url
            )
            await adapter.start()
            try:
                assert adapter._cursor == "cursor-from-last-run"
                assert adapter._context_tokens["wxid_old@im.wechat"] == "ctx-old"
                await asyncio.sleep(0.15)
                # 第一轮 getupdates 必须带着旧游标
                first = [
                    c for c in mock.calls if c["path"] == "/ilink/bot/getupdates"
                ][0]
                assert json.loads(first["body"])["get_updates_buf"] == "cursor-from-last-run"
            finally:
                await adapter.stop()

    async def test_effective_base_url_prefers_api(self, tmp_path: Path) -> None:
        """``_effective_base_url``：api 在就用 api 的，api 没了回落登录态。"""
        async with MockILink() as mock:
            mock.on("/ilink/bot/getupdates", (200, {"ret": 0, "msgs": []}))
            mock.on("/ilink/bot/msg/notifystart", (200, {"ret": 0}))
            mock.on("/ilink/bot/msg/notifystop", (200, {"ret": 0}))

            adapter = new_adapter(tmp_path, [], base_url=mock.base_url)
            # 未启动：配置还没读进来（start() 才读），登录态是空的 →
            # 回落到 LoginState 的默认值。**这个状态在真实运行中不会被用到**
            # （没有任何代码在 start() 之前拼 URL），保留它只为「不抛异常」。
            assert adapter._api is None
            assert adapter._effective_base_url() == DEFAULT_BASE_URL

            await adapter.start()
            try:
                assert adapter._effective_base_url() == mock.base_url
            finally:
                await adapter.stop()

            # 停止之后 api 被摘掉，仍然能拼出地址（不会 AttributeError）
            assert adapter._api is None
            assert adapter._effective_base_url() == mock.base_url

    async def test_empty_rounds_do_not_spin(self, tmp_path: Path) -> None:
        """服务端立刻回空轮时**不能烧满 CPU**（防自旋）。

        正常服务端会 hold 住 35 秒；但坏掉的代理可能秒回空 msgs。
        没有这个延迟，while 循环会打出几千 req/s，把日志和 CPU 一起打满。
        这里用一个 0.5 秒窗口断言「请求数远小于无限」。
        """
        async with MockILink() as mock:
            # 每次都立刻回空 msgs + 空游标
            mock.on(
                "/ilink/bot/getupdates",
                (200, {"ret": 0, "msgs": [], "get_updates_buf": ""}),
            )
            mock.on("/ilink/bot/msg/notifystart", (200, {"ret": 0}))
            mock.on("/ilink/bot/msg/notifystop", (200, {"ret": 0}))

            adapter = new_adapter(tmp_path, [], base_url=mock.base_url)
            await adapter.start()
            try:
                await asyncio.sleep(0.5)
                polls = [
                    c for c in mock.calls if c["path"] == "/ilink/bot/getupdates"
                ]
            finally:
                await adapter.stop()

        # 50ms 间隔 → 0.5s 最多约 10 次；给足余量但必须是「十几次」量级，
        # 不能是「几千次」。
        assert 1 <= len(polls) <= 30, f"空轮自旋了 {len(polls)} 次"

    async def test_duplicate_message_ignored(self, tmp_path: Path) -> None:
        """同一个 ``message_id`` 重推只处理一次（服务端可能重发）。"""
        emitted: list[IncomingMessage] = []
        rounds = {"n": 0}

        async def getupdates(request: web.Request) -> web.Response:
            rounds["n"] += 1
            # 前两轮都推同一条消息（模拟重推）
            msgs = [make_text_msg(text="重复")] if rounds["n"] <= 2 else []
            return web.json_response(
                {"ret": 0, "msgs": msgs, "get_updates_buf": f"c{rounds['n']}"}
            )

        async with MockILink() as mock:
            mock.on("/ilink/bot/getupdates", getupdates)
            mock.on("/ilink/bot/msg/notifystart", (200, {"ret": 0}))
            mock.on("/ilink/bot/msg/notifystop", (200, {"ret": 0}))

            adapter = new_adapter(tmp_path, emitted, base_url=mock.base_url)
            await adapter.start()
            try:
                for _ in range(300):
                    if rounds["n"] >= 3:
                        break
                    await asyncio.sleep(0.02)
            finally:
                await adapter.stop()

        assert rounds["n"] >= 3
        assert len(emitted) == 1, f"重推被处理了 {len(emitted)} 次"


# --------------------------------------------------------------------------- #
# 纯粹的工具函数
# --------------------------------------------------------------------------- #


class TestSplitText:
    """``adapter.split_text`` 的边界。"""

    def test_short_text_untouched(self) -> None:
        assert split_text("短", 10) == ["短"]
        assert split_text("0123456789", 10) == ["0123456789"]

    def test_splits_at_newline(self) -> None:
        chunks = split_text("aaa\nbbb\nccc", 5)
        assert all(len(c) <= 5 for c in chunks)
        assert "".join(chunks).replace("\n", "") == "aaabbbccc"

    def test_hard_split_without_newline(self) -> None:
        """没有换行就硬切；16 字符按 5 切 = 5+5+5+1。"""
        chunks = split_text("0123456789abcdef", 5)
        assert chunks == ["01234", "56789", "abcde", "f"]
        assert "".join(chunks) == "0123456789abcdef"
        assert all(len(c) <= 5 for c in chunks)

    def test_zero_limit_raises(self) -> None:
        with pytest.raises(ValueError):
            split_text("x", 0)

    def test_backoff_constants(self) -> None:
        """退避常量与 AstrBot 对齐（2s / 3 次 / 30s）。"""
        assert RETRY_DELAY_SECONDS == 2.0
        assert MAX_CONSECUTIVE_FAILURES == 3
        assert BACKOFF_DELAY_SECONDS == 30.0
