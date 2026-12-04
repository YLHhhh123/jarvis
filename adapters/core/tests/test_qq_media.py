"""QQ 插件的媒体与语音支持。

覆盖需求里的 17~19：

======  ==============================================
17      语音消息 → ``attachments`` 正确填充
18      ``supports_voice`` 为 True
19      ``send_voice`` 调对 OneBot action
======  ==============================================

另外验证几个容易错的点：占位符必须保留（向后兼容）、``file_id`` 与直链的区分、
``reply`` 段在语音消息里的位置。
"""

from __future__ import annotations

import base64
from typing import Any

import pytest

from jarvis_adapter.context import PluginContext, make_plugin_logger
from jarvis_adapter.message import IncomingMessage, OutgoingMessage

from jarvis_adapter.builtin.qq.adapter import QQAdapter
from jarvis_adapter.builtin.qq.convert import event_to_message
from jarvis_adapter.builtin.qq.onebot import (
    build_message_segments,
    build_voice_segments,
    media_attachments,
)

SELF_ID = "10001"
GROUP_ID = "20002"
USER_ID = "30003"


# --------------------------------------------------------------------------- #
# 事件构造（与 test_qq_plugin.py 保持一致的最小集）
# --------------------------------------------------------------------------- #


def seg(kind: str, **data: Any) -> dict[str, Any]:
    return {"type": kind, "data": data}


def text_seg(text: str) -> dict[str, Any]:
    return {"type": "text", "data": {"text": text}}


def group_event(
    message: list[Any],
    *,
    user_id: str = USER_ID,
    group_id: str = GROUP_ID,
    message_id: int = 4242,
) -> dict[str, Any]:
    return {
        "post_type": "message",
        "message_type": "group",
        "sub_type": "normal",
        "self_id": int(SELF_ID),
        "user_id": int(user_id),
        "group_id": int(group_id),
        "message_id": message_id,
        "message": message,
        "raw_message": "",
        "time": 1_700_000_000,
        "sender": {"user_id": int(user_id), "nickname": "昵称", "card": ""},
    }


def convert(event: dict[str, Any]) -> IncomingMessage | None:
    return event_to_message(event, self_id=SELF_ID, group_prefix="/")


# --------------------------------------------------------------------------- #
# 17. attachments 填充
# --------------------------------------------------------------------------- #


class TestVoiceAttachment:
    def test_record_becomes_audio_attachment(self) -> None:
        event = group_event(
            [
                seg(
                    "record",
                    file="ABCDEF.amr",
                    file_id="ABCDEF.amr",
                    url="http://example.com/silk.amr",
                    file_size=1234,
                    duration=3500,
                )
            ]
        )
        msg = convert(event)
        assert msg is not None
        assert len(msg.attachments) == 1

        att = msg.attachments[0]
        assert att.kind == "audio"
        assert att.url == "http://example.com/silk.amr"
        assert att.key == "ABCDEF.amr"
        assert att.filename == "ABCDEF.amr"
        assert att.content_type == "audio/silk"
        assert att.size == 1234
        assert att.duration_ms == 3500

    def test_placeholder_still_present(self) -> None:
        """向后兼容的关键：``text`` 里必须还有 ``[语音]``。"""
        msg = convert(group_event([seg("record", file="x.amr")]))
        assert msg is not None
        assert msg.text == "[语音]"

    def test_has_voice_is_true(self) -> None:
        msg = convert(group_event([seg("record", file="x.amr")]))
        assert msg is not None
        assert msg.has_voice is True

    def test_text_message_has_no_voice(self) -> None:
        msg = convert(group_event([text_seg("你好")]))
        assert msg is not None
        assert msg.has_voice is False
        assert msg.attachments == ()

    def test_voice_with_text_keeps_order(self) -> None:
        msg = convert(
            group_event([text_seg("听这个"), seg("record", file="a.amr")])
        )
        assert msg is not None
        assert msg.text == "听这个[语音]"
        assert len(msg.attachments) == 1

    def test_two_records_two_attachments(self) -> None:
        msg = convert(
            group_event(
                [seg("record", file="a.amr"), seg("record", file="b.amr")]
            )
        )
        assert msg is not None
        assert len(msg.attachments) == 2
        assert msg.attachments[0].key == "a.amr"
        assert msg.attachments[1].key == "b.amr"

    def test_url_only_record(self) -> None:
        """只有 url 没有 file：应该填 url，key 为空。"""
        msg = convert(group_event([seg("record", url="http://x/y.wav")]))
        assert msg is not None
        att = msg.attachments[0]
        assert att.url == "http://x/y.wav"
        assert att.key == ""

    def test_file_as_direct_url(self) -> None:
        """``file`` 本身就是 http 直链（部分实现对图片这么做）。"""
        msg = convert(
            group_event([seg("image", file="http://x/a.jpg")])
        )
        assert msg is not None
        att = msg.attachments[0]
        assert att.url == "http://x/a.jpg"
        assert att.key == ""
        assert att.filename == "a.jpg"
        assert att.content_type == "image/jpeg"

    def test_record_without_any_field(self) -> None:
        """畸形的 record 段：仍产出附件（至少表达「这是语音」），不崩。"""
        msg = convert(group_event([seg("record")]))
        assert msg is not None
        assert len(msg.attachments) == 1
        assert msg.attachments[0].kind == "audio"
        assert msg.attachments[0].is_fetchable is False

    def test_size_alternate_key(self) -> None:
        """go-cqhttp 用 ``size``，NapCat 用 ``file_size``。"""
        msg = convert(group_event([seg("record", file="x.amr", size=999)]))
        assert msg is not None
        assert msg.attachments[0].size == 999

    def test_missing_size_is_zero(self) -> None:
        msg = convert(group_event([seg("record", file="x.amr")]))
        assert msg is not None
        assert msg.attachments[0].size == 0

    def test_unknown_segment_no_attachment(self) -> None:
        msg = convert(group_event([seg("dice", result=3)]))
        assert msg is not None
        assert msg.attachments == ()

    def test_image_attachment(self) -> None:
        msg = convert(group_event([seg("image", file="pic.png", url="http://x/p.png")]))
        assert msg is not None
        att = msg.attachments[0]
        assert att.kind == "image"
        assert att.content_type == "image/png"

    def test_video_and_file_kinds(self) -> None:
        msg = convert(
            group_event(
                [seg("video", file="v.mp4"), seg("file", file="doc.pdf")]
            )
        )
        assert msg is not None
        kinds = [a.kind for a in msg.attachments]
        assert kinds == ["video", "file"]

    def test_attachments_in_private(self) -> None:
        event = group_event([seg("record", file="x.amr")])
        event["message_type"] = "private"
        event.pop("group_id")
        msg = convert(event)
        assert msg is not None
        assert msg.has_voice is True

    def test_attachments_is_tuple(self) -> None:
        msg = convert(group_event([seg("record", file="x.amr")]))
        assert msg is not None
        assert isinstance(msg.attachments, tuple)


class TestMediaAttachmentsFunction:
    """``media_attachments`` 的纯函数行为。"""

    def test_empty(self) -> None:
        assert media_attachments([]) == ()

    def test_dirty_segments_skipped(self) -> None:
        """非 dict / 缺 type 的段不能让它崩。"""
        out = media_attachments(["脏", None, {"data": {}}])
        assert out == ()

    def test_preserves_order(self) -> None:
        out = media_attachments(
            [seg("image", file="1.jpg"), seg("record", file="2.amr")]
        )
        assert [a.kind for a in out] == ["image", "audio"]


# --------------------------------------------------------------------------- #
# 18. supports_voice
# --------------------------------------------------------------------------- #


class TestSupportsVoice:
    def test_qq_supports_voice(self) -> None:
        adapter = _StubAdapter()
        assert adapter.supports_voice is True

    def test_base_plugin_default_false(self) -> None:
        """基类默认不支持——这条保证「没写的插件降级成文字」。"""
        from tests.conftest import RecordingPlugin

        assert RecordingPlugin().supports_voice is False


# --------------------------------------------------------------------------- #
# 19. send_voice → OneBot action
# --------------------------------------------------------------------------- #


class FakeServerApp:
    def __init__(self) -> None:
        self.runs: list[dict[str, Any]] = []
        self.exited = False

    def run_task(self, **kwargs: Any) -> Any:
        self.runs.append(kwargs)

        async def _serve() -> None:
            trigger = kwargs.get("shutdown_trigger")
            if trigger is not None:
                await trigger()
            self.exited = True

        return _serve()


class FakeBot:
    def __init__(self) -> None:
        self.handlers: dict[str, list[Any]] = {}
        self.sent: list[dict[str, Any]] = []
        self.server_app = FakeServerApp()

    def on(self, event_name: str) -> Any:
        def deco(func: Any) -> Any:
            self.handlers.setdefault(event_name, []).append(func)
            return func

        return deco

    async def send_msg(self, **params: Any) -> dict[str, Any]:
        self.sent.append(params)
        return {"message_id": 9001}


class _StubAdapter(QQAdapter):
    name = "qq"
    version = "2.0.0"

    def __init__(self) -> None:
        super().__init__()
        self.bot = FakeBot()

    def _make_bot(self, access_token: str, api_timeout: float) -> Any:
        return self.bot

    async def _wait_listening(
        self, task: Any, bind: str, port: int
    ) -> bool:
        import asyncio

        await asyncio.sleep(0)
        return not task.done()


def make_ctx(config: dict[str, Any] | None = None) -> PluginContext:
    async def _emit(msg: IncomingMessage) -> None:
        return None

    return PluginContext(
        # port=0：让内核分配空闲端口。写死 6221 会与本机 NapCat 或另一份
        # 测试进程抢端口，症状是「单独跑绿、一起跑红」。
        config=config or {"port": 0, "bind": "127.0.0.1", "access_token": "t"},
        logger=make_plugin_logger("qq"),
        emit=_emit,
        plugin_name="qq",
    )


WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 64


class TestSendVoice:
    async def test_calls_send_msg_with_record_segment(self) -> None:
        adapter = _StubAdapter()
        adapter.attach(make_ctx())
        await adapter.start()
        try:
            await adapter.send_voice(
                OutgoingMessage(
                    channel_id=GROUP_ID, text="语音内容", is_group=True
                ),
                WAV,
            )
        finally:
            await adapter.stop()

        assert len(adapter.bot.sent) == 1
        params = adapter.bot.sent[0]
        assert params["message_type"] == "group"
        assert params["group_id"] == int(GROUP_ID)

        segments = params["message"]
        assert len(segments) == 1
        record = segments[0]
        assert record["type"] == "record"
        assert record["data"]["file"].startswith("base64://")

        # base64 必须能还原成原始字节
        encoded = record["data"]["file"][len("base64://") :]
        assert base64.b64decode(encoded) == WAV

    async def test_private_voice_uses_user_id(self) -> None:
        adapter = _StubAdapter()
        adapter.attach(make_ctx())
        await adapter.start()
        try:
            await adapter.send_voice(
                OutgoingMessage(
                    channel_id=USER_ID, text="x", is_group=False
                ),
                WAV,
            )
        finally:
            await adapter.stop()

        params = adapter.bot.sent[0]
        assert params["message_type"] == "private"
        assert params["user_id"] == int(USER_ID)
        assert "group_id" not in params

    async def test_reply_segment_first(self) -> None:
        """``reply`` 段必须在数组最前面，否则客户端不显示引用。"""
        adapter = _StubAdapter()
        adapter.attach(make_ctx())
        await adapter.start()
        try:
            await adapter.send_voice(
                OutgoingMessage(
                    channel_id=GROUP_ID,
                    text="x",
                    is_group=True,
                    reply_to_id="4321",
                ),
                WAV,
            )
        finally:
            await adapter.stop()

        segments = adapter.bot.sent[0]["message"]
        assert segments[0] == {"type": "reply", "data": {"id": "4321"}}
        assert segments[1]["type"] == "record"

    async def test_empty_audio_raises(self) -> None:
        """空字节会让 NapCat 报一个与真实原因无关的错，本地先挡。"""
        adapter = _StubAdapter()
        adapter.attach(make_ctx())
        await adapter.start()
        try:
            with pytest.raises(ValueError):
                await adapter.send_voice(
                    OutgoingMessage(channel_id=GROUP_ID, text="x", is_group=True),
                    b"",
                )
        finally:
            await adapter.stop()

    async def test_before_start_raises(self) -> None:
        adapter = _StubAdapter()
        adapter.attach(make_ctx())
        with pytest.raises(RuntimeError):
            await adapter.send_voice(
                OutgoingMessage(channel_id=GROUP_ID, text="x", is_group=True), WAV
            )

    async def test_send_failure_propagates(self) -> None:
        """失败必须抛：框架靠它决定重试 / 降级。"""

        class FailingBot(FakeBot):
            async def send_msg(self, **params: Any) -> dict[str, Any]:
                raise RuntimeError("模拟 OneBot 发送失败")

        adapter = _StubAdapter()
        adapter.attach(make_ctx())
        await adapter.start()
        adapter.bot.__class__ = FailingBot
        try:
            with pytest.raises(RuntimeError):
                await adapter.send_voice(
                    OutgoingMessage(channel_id=GROUP_ID, text="x", is_group=True),
                    WAV,
                )
        finally:
            await adapter.stop()

    async def test_self_id_carried(self) -> None:
        """多账号时必须带 self_id，与文字发送同规则。"""
        adapter = _StubAdapter()
        adapter.attach(make_ctx())
        await adapter.start()
        try:
            # 先收一条消息，让插件记住这个会话的 self_id
            await adapter.bot.handlers["message.group"][0](
                group_event([text_seg("hi")])
            )
            await adapter.send_voice(
                OutgoingMessage(channel_id=GROUP_ID, text="x", is_group=True), WAV
            )
        finally:
            await adapter.stop()

        assert adapter.bot.sent[0]["self_id"] == int(SELF_ID)


class TestBuildVoiceSegments:
    def test_without_reply(self) -> None:
        out = build_voice_segments("QUJD")
        assert out == [{"type": "record", "data": {"file": "base64://QUJD"}}]

    def test_with_reply(self) -> None:
        out = build_voice_segments("QUJD", "99")
        assert out[0] == {"type": "reply", "data": {"id": "99"}}
        assert out[1]["type"] == "record"

    def test_empty_reply_id_ignored(self) -> None:
        out = build_voice_segments("QUJD", "")
        assert len(out) == 1


class TestSendIgnoresAsVoice:
    async def test_send_still_plain_text(self) -> None:
        """``send()`` 忽略 ``as_voice``：语音只走 ``send_voice``。

        这条保证「降级成文字」只有一个出口——框架构造一个
        ``as_voice=False`` 的新消息再调 ``send``。
        """
        adapter = _StubAdapter()
        adapter.attach(make_ctx())
        await adapter.start()
        try:
            await adapter.send(
                OutgoingMessage(
                    channel_id=GROUP_ID,
                    text="文字",
                    is_group=True,
                    as_voice=True,
                )
            )
        finally:
            await adapter.stop()

        segments = adapter.bot.sent[0]["message"]
        assert segments == [{"type": "text", "data": {"text": "文字"}}]

    def test_build_message_segments_unaffected(self) -> None:
        """出站文本段构造没被语音改动影响（向后兼容）。"""
        assert build_message_segments("hi") == [text_seg("hi")]
