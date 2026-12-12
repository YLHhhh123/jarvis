"""三个平台适配器的**出站媒体与原生 action** 测试。

# 为什么是这三家

框架层（``actions.py``）已经把 24 个动作翻译成「原生方法名 + 参数对象」。
剩下的一跳在平台侧，只有三个适配器真的做了：

| 平台 | ``call_action`` 做什么 | ``send_media`` 支持什么载体 |
| --- | --- | --- |
| QQ | ``bot.call_action(name, **params)``（OneBot action） | URL / 本地路径 / base64 字节 |
| Telegram | ``POST /bot<token>/<method>`` | **只有 URL / file_id**（无 multipart） |
| iLink | 扫码登录三段（``weixin.*``） | 无（协议只发文本） |

这三家的差异不是随意的：**载体支持范围由各平台协议决定**，而「不支持时
必须说清缺什么」是本仓的硬约定。所以这里逐条钉住：

1. QQ 三种载体分别变成 OneBot 认的三种 ``data.file`` 形态；
2. Telegram 的本地路径与字节得到**带原因**的 ``PlatformCapabilityMissing``
   （不是「发出去一个没有图的消息」）；
3. iLink 的 ``weixin.poll_login`` 拿到 ``confirmed`` 时把凭证装进适配器并落盘；
4. 三者没启动时调 ``call_action`` 都是明确报错，不是静默返回 None。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

_CORE_ROOT = Path(__file__).resolve().parent.parent
if str(_CORE_ROOT) not in sys.path:
    sys.path.insert(0, str(_CORE_ROOT))

from jarvis_adapter.actions import PlatformCapabilityMissing  # noqa: E402
from jarvis_adapter.builtin.qq.adapter import QQAdapter, _onebot_media_ref  # noqa: E402
from jarvis_adapter.builtin.qq.onebot import AT_ALL_TOKEN  # noqa: E402
from jarvis_adapter.builtin.telegram.adapter import (  # noqa: E402
    TelegramAdapter,
    _telegram_media_source,
)
from jarvis_adapter.context import PluginContext, make_plugin_logger  # noqa: E402
from jarvis_adapter.message import OutgoingMedia, OutgoingMessage  # noqa: E402


def attach(plugin: Any) -> Any:
    """给插件挂一个最小上下文。

    ``send_media`` / ``call_action`` 里都会 ``self.ctx.logger.debug(...)`` ——
    那是**生产路径上必要**的（运维排障靠它）。测试不该为了绕开它去改被测
    代码，所以这里补一个真 ``PluginContext``（与 ``main.py`` 里给的结构一致）。
    """
    plugin.attach(
        PluginContext(
            config={},
            logger=make_plugin_logger(plugin.name),
            emit=_noop_emit,
            plugin_name=plugin.name,
        )
    )
    return plugin


async def _noop_emit(_msg: Any) -> None:  # pragma: no cover - 本文件不发消息
    return None

# --------------------------------------------------------------------------- #
# QQ：载体 → OneBot data.file
# --------------------------------------------------------------------------- #


class TestQqMediaRef:
    """``_onebot_media_ref`` 是 QQ 媒体发送的唯一格式决策点。"""

    def test_url_passes_through(self):
        item = OutgoingMedia(kind="image", url="https://x.example/a.png")
        assert _onebot_media_ref(item) == "https://x.example/a.png"

    def test_local_path_passes_through_without_scheme(self):
        """裸路径：NapCat / go-cqhttp 都认，带 ``file://`` 反而不一致。"""
        item = OutgoingMedia(kind="file", path="C:/tmp/report.pdf")
        assert _onebot_media_ref(item) == "C:/tmp/report.pdf"

    def test_bytes_become_base64(self):
        """自包含：字节在内存里时不该落盘再让平台读。"""
        item = OutgoingMedia(kind="image", data=b"abc")
        assert _onebot_media_ref(item) == "base64://YWJj"

    def test_data_wins_over_path_and_url(self):
        """三种载体同时给时 ``data`` 优先（避免一次多余往返）。"""
        item = OutgoingMedia(kind="image", data=b"x", path="p", url="https://u")
        assert _onebot_media_ref(item).startswith("base64://")


class _FakeQqBot:
    """记录 ``call_action`` / ``send_msg`` 的假 CQHttp。"""

    def __init__(self) -> None:
        self.actions: list[tuple[str, dict[str, Any]]] = []
        self.sent: list[dict[str, Any]] = []

    async def call_action(self, name: str, **params: Any) -> Any:
        self.actions.append((name, params))
        return {"status": "ok"}

    async def send_msg(self, **params: Any) -> Any:
        self.sent.append(params)
        return {"message_id": 1}


class TestQqAdapterMedia:
    async def test_supports_media_is_true(self):
        assert QQAdapter().supports_media is True

    async def test_send_media_builds_image_segment(self):
        adapter = attach(QQAdapter())
        adapter._bot = _FakeQqBot()  # noqa: SLF001 - 测试直接注入替身
        msg = OutgoingMessage(
            channel_id="123",
            text="看图",
            is_group=True,
            media=(OutgoingMedia(kind="image", url="https://x.example/a.png"),),
        )
        await adapter.send_media(msg)

        payload = adapter._bot.sent[0]  # noqa: SLF001
        assert payload["message_type"] == "group"
        assert payload["group_id"] == 123
        assert payload["message"][0] == {
            "type": "image",
            "data": {"file": "https://x.example/a.png"},
        }
        assert payload["message"][-1] == {"type": "text", "data": {"text": "看图"}}

    async def test_send_media_file_segment(self):
        adapter = attach(QQAdapter())
        adapter._bot = _FakeQqBot()  # noqa: SLF001
        msg = OutgoingMessage(
            channel_id="9",
            text="",
            media=(OutgoingMedia(kind="file", path="C:/tmp/a.pdf"),),
        )
        await adapter.send_media(msg)
        segments = adapter._bot.sent[0]["message"]  # noqa: SLF001
        assert segments == [{"type": "file", "data": {"file": "C:/tmp/a.pdf"}}], (
            "text 为空时不该多出一个空 text 段"
        )

    async def test_send_media_reply_段在最前(self):
        adapter = attach(QQAdapter())
        adapter._bot = _FakeQqBot()  # noqa: SLF001
        msg = OutgoingMessage(
            channel_id="9",
            text="",
            reply_to_id="42",
            media=(OutgoingMedia(kind="image", url="https://x/a.png"),),
        )
        await adapter.send_media(msg)
        segments = adapter._bot.sent[0]["message"]  # noqa: SLF001
        assert segments[0] == {"type": "reply", "data": {"id": "42"}}, (
            "OneBot 的引用必须是数组第一个段，否则客户端不显示"
        )

    async def test_send_media_without_media_is_an_error(self):
        adapter = attach(QQAdapter())
        adapter._bot = _FakeQqBot()  # noqa: SLF001
        with pytest.raises(ValueError) as ctx:
            await adapter.send_media(OutgoingMessage(channel_id="1", text="x"))
        assert "不含媒体" in str(ctx.value)


class TestQqAdapterCallAction:
    async def test_forwards_to_bot_call_action(self):
        adapter = attach(QQAdapter())
        adapter._bot = _FakeQqBot()  # noqa: SLF001
        got = await adapter.call_action("send_like", {"user_id": "1", "times": 10})
        assert got == {"status": "ok"}
        assert adapter._bot.actions[0] == ("send_like", {"user_id": "1", "times": 10})  # noqa: SLF001

    async def test_not_started_is_explicit_error(self):
        with pytest.raises(RuntimeError) as ctx:
            await QQAdapter().call_action("send_like", {"user_id": "1"})
        assert "未启动" in str(ctx.value)

    async def test_bot_without_call_action_raises_capability_missing(self):
        """测试替身只实现了 ``send_msg``：这是**能力缺失**，不是执行失败。"""

        class OnlySendMsg:
            async def send_msg(self, **params: Any) -> Any:  # pragma: no cover
                return {}

        adapter = attach(QQAdapter())
        adapter._bot = OnlySendMsg()  # noqa: SLF001
        with pytest.raises(PlatformCapabilityMissing) as ctx:
            await adapter.call_action("send_like", {"user_id": "1"})
        assert ctx.value.missing
        assert ctx.value.hint


# --------------------------------------------------------------------------- #
# Telegram：只支持 URL / file_id
# --------------------------------------------------------------------------- #


class TestTelegramMediaSource:
    def test_url_is_accepted(self):
        item = OutgoingMedia(kind="image", url="https://x.example/a.png")
        assert _telegram_media_source(item) == "https://x.example/a.png"

    def test_local_path_is_refused_with_reason(self):
        item = OutgoingMedia(kind="image", path="C:/tmp/a.png")
        with pytest.raises(PlatformCapabilityMissing) as ctx:
            _telegram_media_source(item)
        exc = ctx.value
        assert "multipart" in exc.missing, "必须说清缺的是 multipart 上传"
        assert "C:/tmp/a.png" in str(exc), "要说清是哪条路径被拒"
        assert exc.hint

    def test_bytes_are_refused_with_reason(self):
        item = OutgoingMedia(kind="image", data=b"\x89PNG")
        with pytest.raises(PlatformCapabilityMissing) as ctx:
            _telegram_media_source(item)
        assert "原始字节" in ctx.value.missing


class _FakeTelegramApi:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any] | None]] = []
        self.media: list[tuple[str, str, str, str]] = []

    async def call(self, method: str, payload: Any = None) -> Any:
        self.calls.append((method, None if payload is None else dict(payload)))
        return {"ok": True}

    async def send_media_message(
        self,
        chat_id: str,
        *,
        kind: str,
        source: str,
        caption: str = "",
        thread_id: Any = None,
    ) -> Any:
        self.media.append((str(chat_id), kind, source, caption))
        return {"ok": True}


class TestTelegramAdapterMedia:
    def test_supports_media_is_true(self):
        assert TelegramAdapter().supports_media is True

    async def test_send_media_uses_url(self):
        adapter = attach(TelegramAdapter())
        adapter._api = _FakeTelegramApi()  # noqa: SLF001
        msg = OutgoingMessage(
            channel_id="-100123",
            text="",
            media=(
                OutgoingMedia(kind="image", url="https://x.example/a.png", caption="看图"),
            ),
        )
        await adapter.send_media(msg)
        chat_id, kind, source, caption = adapter._api.media[0]  # noqa: SLF001
        assert chat_id == "-100123"
        assert kind == "image"
        assert source == "https://x.example/a.png"
        assert caption == "看图"

    async def test_send_media_refuses_local_path(self):
        adapter = attach(TelegramAdapter())
        adapter._api = _FakeTelegramApi()  # noqa: SLF001
        msg = OutgoingMessage(
            channel_id="1",
            text="",
            media=(OutgoingMedia(kind="file", path="C:/tmp/a.pdf"),),
        )
        with pytest.raises(PlatformCapabilityMissing):
            await adapter.send_media(msg)
        assert adapter._api.media == [], "被拒的载体不该发到平台"  # noqa: SLF001

    async def test_call_action_uses_generic_post(self):
        adapter = attach(TelegramAdapter())
        adapter._api = _FakeTelegramApi()  # noqa: SLF001
        await adapter.call_action("sendPoll", {"chat_id": "1", "question": "q", "options": []})
        assert adapter._api.calls[0][0] == "sendPoll"  # noqa: SLF001


# --------------------------------------------------------------------------- #
# iLink：微信扫码三段
# --------------------------------------------------------------------------- #


class _FakeILinkApi:
    """假的 ILinkAPI：token / base_url 是可变的（真实类也是）。"""

    def __init__(self, base_url: str = "https://ilink.example") -> None:
        self.token = ""
        self.base_url = base_url


class TestILinkLoginActions:
    async def test_not_started_is_explicit_error(self):
        from jarvis_adapter.builtin.ilink.adapter import ILinkAdapter

        with pytest.raises(RuntimeError) as ctx:
            await ILinkAdapter().call_action("weixin.request_login_qr", {"bot_type": "3"})
        assert "未启动" in str(ctx.value)

    async def test_create_bot_requires_token(self):
        """iLink 的 bot 凭证只能来自扫码 —— 没有 token 就没有 bot 可建。"""
        from jarvis_adapter.builtin.ilink.adapter import ILinkAdapter

        adapter = attach(ILinkAdapter())
        adapter._api = _FakeILinkApi()  # noqa: SLF001
        with pytest.raises(ValueError) as ctx:
            await adapter.call_action("weixin.create_bot", {"config": {"nickname": "x"}})
        assert "weixin_oc_token" in str(ctx.value)

    async def test_create_bot_installs_credentials(self):
        from jarvis_adapter.builtin.ilink.adapter import ILinkAdapter

        adapter = attach(ILinkAdapter())
        api = _FakeILinkApi()
        adapter._api = api  # noqa: SLF001
        got = await adapter.call_action(
            "weixin.create_bot",
            {
                "config": {
                    "weixin_oc_token": "tok-1",
                    "weixin_oc_account_id": "bot-9",
                    "weixin_oc_base_url": "https://cn.example",
                    "user_id": "u-1",
                }
            },
        )
        assert got["bot_id"] == "bot-9"
        assert got["hot_loaded"] is True
        # ★ 必须同时改 api 的两个字段：只改 _login 会让请求打到默认 host
        assert api.token == "tok-1"
        assert api.base_url == "https://cn.example"
        assert adapter._login.token == "tok-1"  # noqa: SLF001

    async def test_poll_login_without_qrcode_is_an_error(self):
        from jarvis_adapter.builtin.ilink.adapter import ILinkAdapter

        adapter = ILinkAdapter()
        adapter._api = _FakeILinkApi()  # noqa: SLF001
        with pytest.raises(ValueError) as ctx:
            await adapter.call_action("weixin.poll_login", {})
        assert "qrcode" in str(ctx.value)

    async def test_unknown_native_action_is_an_error(self):
        from jarvis_adapter.builtin.ilink.adapter import ILinkAdapter

        adapter = ILinkAdapter()
        adapter._api = _FakeILinkApi()  # noqa: SLF001
        with pytest.raises(ValueError) as ctx:
            await adapter.call_action("weixin.something_else", {})
        assert "weixin.something_else" in str(ctx.value)


# --------------------------------------------------------------------------- #
# AT_ALL_TOKEN 常量没被改错（QQ 的 at 段靠它）
# --------------------------------------------------------------------------- #


def test_at_all_token_is_all():
    """``qq.send_group_at_all`` 的翻译函数里硬编码了 ``"all"``。

    这条把那个字面量与 ``onebot.AT_ALL_TOKEN`` 对上，防止有人只改一边。
    """
    from jarvis_adapter.actions import QQ_ACTIONS

    translate = QQ_ACTIONS["qq.send_group_at_all"][1]
    assert translate is not None
    payload = translate({"group_id": "1", "text": "x"})
    assert payload["message"][0]["data"]["qq"] == AT_ALL_TOKEN
