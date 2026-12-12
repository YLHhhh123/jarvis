"""平台动作分发器（``jarvis_adapter.actions``）的契约测试。

关注四件事：

1. **通用动作从 ``send`` 派生** —— 9 个平台不用各写一份 ``send_text``。
2. **不支持的动作抛 ``PlatformCapabilityMissing``** —— 不能静默成功。
3. **参数校验在框架层** —— 每个平台各写一遍 ``if not chat_id`` 必然漂移。
4. **``extra`` 扩展点** —— 平台只写自己独有的动作。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

_CORE_ROOT = Path(__file__).resolve().parent.parent
if str(_CORE_ROOT) not in sys.path:
    sys.path.insert(0, str(_CORE_ROOT))

from jarvis_adapter.actions import (  # noqa: E402
    SUPPORTED_FRAMEWORK_ACTIONS,
    PlatformActionError,
    PlatformActionHandler,
    PlatformCapabilityMissing,
    describe_supported_actions,
    parse_session_id,
)
from jarvis_adapter.message import OutgoingMessage  # noqa: E402
from jarvis_adapter.plugin import AdapterPlugin  # noqa: E402


class FakePlatform(AdapterPlugin):
    """最小平台：只记录 ``send`` 收到了什么。"""

    name = "fakeplat"
    version = "1.0.0"

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[OutgoingMessage] = []
        self.send_error: Exception | None = None

    async def start(self) -> None:  # pragma: no cover - 本文件不需要
        pass

    async def stop(self) -> None:  # pragma: no cover
        pass

    async def send(self, msg: OutgoingMessage) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(msg)


# --------------------------------------------------------------------------- #
# session_id 解析
# --------------------------------------------------------------------------- #


class TestParseSessionId:
    def test_group(self):
        assert parse_session_id("qq:group:123") == ("qq", "group", "123")

    def test_private(self):
        assert parse_session_id("telegram:private:9") == ("telegram", "private", "9")

    def test_missing_segment_is_error(self):
        with pytest.raises(PlatformActionError) as ctx:
            parse_session_id("qq:group")
        assert "platform" in str(ctx.value)

    def test_empty_segment_is_error(self):
        with pytest.raises(PlatformActionError):
            parse_session_id("qq::123")

    def test_bad_scope_is_error(self):
        with pytest.raises(PlatformActionError) as ctx:
            parse_session_id("qq:channel:123")
        assert "scope" in str(ctx.value)


# --------------------------------------------------------------------------- #
# message.send_text
# --------------------------------------------------------------------------- #


class TestSendText:
    async def test_calls_plugin_send(self):
        plugin = FakePlatform()
        handler = PlatformActionHandler(plugin)

        out = await handler.call(
            "message.send_text", {"chat_id": "123", "text": "你好"}
        )

        assert out["sent"] is True
        assert out["chat_id"] == "123"
        assert out["chars"] == 2
        assert len(plugin.sent) == 1
        assert plugin.sent[0].channel_id == "123"
        assert plugin.sent[0].text == "你好"

    async def test_session_id_group_marks_is_group(self):
        plugin = FakePlatform()
        handler = PlatformActionHandler(plugin)

        await handler.call(
            "message.send_text",
            {"chat_id": "123", "text": "hi", "session_id": "qq:group:123"},
        )
        assert plugin.sent[0].is_group is True

    async def test_session_id_private_marks_not_group(self):
        plugin = FakePlatform()
        handler = PlatformActionHandler(plugin)

        await handler.call(
            "message.send_text",
            {"chat_id": "9", "text": "hi", "session_id": "qq:private:9"},
        )
        assert plugin.sent[0].is_group is False

    async def test_default_is_private_when_no_session_id(self):
        """没有 session_id 时默认私聊 —— 猜错的代价比猜成群发小。"""
        plugin = FakePlatform()
        handler = PlatformActionHandler(plugin)
        await handler.call("message.send_text", {"chat_id": "9", "text": "hi"})
        assert plugin.sent[0].is_group is False

    async def test_empty_chat_id_is_error(self):
        handler = PlatformActionHandler(FakePlatform())
        with pytest.raises(PlatformActionError) as ctx:
            await handler.call("message.send_text", {"chat_id": "", "text": "hi"})
        assert "chat_id" in str(ctx.value)

    async def test_non_string_text_is_error(self):
        handler = PlatformActionHandler(FakePlatform())
        with pytest.raises(PlatformActionError) as ctx:
            await handler.call("message.send_text", {"chat_id": "1", "text": 5})
        assert "text" in str(ctx.value)

    async def test_empty_text_is_allowed(self):
        """空串文本合法：``OutgoingMessage`` 允许它（由上游决定要不要发）。"""
        plugin = FakePlatform()
        handler = PlatformActionHandler(plugin)
        out = await handler.call("message.send_text", {"chat_id": "1", "text": ""})
        assert out["chars"] == 0
        assert plugin.sent[0].text == ""

    async def test_platform_send_error_is_wrapped(self):
        plugin = FakePlatform()
        plugin.send_error = RuntimeError("连接断了")
        handler = PlatformActionHandler(plugin)

        with pytest.raises(PlatformActionError) as ctx:
            await handler.call("message.send_text", {"chat_id": "1", "text": "hi"})
        assert "连接断了" in ctx.value.reason


# --------------------------------------------------------------------------- #
# session.context
# --------------------------------------------------------------------------- #


class TestSessionContext:
    async def test_group_context(self):
        handler = PlatformActionHandler(FakePlatform())
        ctx = await handler.call("session.context", {"session_id": "qq:group:123"})

        assert ctx["platform"] == "qq"
        assert ctx["scope"] == "group"
        assert ctx["chat_id"] == "123"
        assert ctx["group_id"] == "123"
        assert ctx["user_id"] == ""
        assert ctx["is_group"] is True

    async def test_private_context(self):
        handler = PlatformActionHandler(FakePlatform())
        ctx = await handler.call("session.context", {"session_id": "tg:private:9"})

        assert ctx["platform"] == "tg"
        assert ctx["group_id"] == ""
        assert ctx["user_id"] == "9"
        assert ctx["is_group"] is False

    async def test_optional_fields_default_to_empty(self):
        handler = PlatformActionHandler(FakePlatform())
        ctx = await handler.call("session.context", {"session_id": "qq:group:1"})
        assert ctx["sender_id"] == ""
        assert ctx["message_id"] == ""
        assert ctx["role"] == ""
        assert ctx["is_admin"] is False, "未知角色不能默认成管理员"

    async def test_admin_role_sets_flag(self):
        handler = PlatformActionHandler(FakePlatform())
        ctx = await handler.call(
            "session.context", {"session_id": "qq:group:1", "role": "admin"}
        )
        assert ctx["is_admin"] is True

    async def test_missing_session_id_is_error(self):
        handler = PlatformActionHandler(FakePlatform())
        with pytest.raises(PlatformActionError):
            await handler.call("session.context", {})


# --------------------------------------------------------------------------- #
# 不支持的动作 / 扩展点
# --------------------------------------------------------------------------- #


class TestUnsupportedAndExtra:
    async def test_unknown_action_raises_capability_missing(self):
        handler = PlatformActionHandler(FakePlatform())
        with pytest.raises(PlatformCapabilityMissing) as ctx:
            await handler.call("qq.send_like", {"user_id": 1})
        assert ctx.value.action == "qq.send_like"
        assert "fakeplat" in str(ctx.value)
        # 报错要能指向「谁能做」—— 列出本平台实际支持的动作
        assert "message.send_text" in str(ctx.value)

    def test_supports_only_reports_implemented(self):
        handler = PlatformActionHandler(FakePlatform())
        assert handler.supports("message.send_text")
        assert handler.supports("session.context")
        assert not handler.supports("qq.send_like")

    async def test_extra_action_is_dispatched(self):
        seen: list[dict] = []

        async def send_at_all(params):
            seen.append(dict(params))
            return {"ok": True, "at_all": True}

        handler = PlatformActionHandler(
            FakePlatform(), extra={"qq.send_group_at_all": send_at_all}
        )
        out = await handler.call("qq.send_group_at_all", {"group_id": "1", "text": "hi"})
        assert out["at_all"] is True
        assert seen == [{"group_id": "1", "text": "hi"}]
        assert handler.supports("qq.send_group_at_all")

    async def test_extra_exception_is_wrapped(self):
        async def boom(params):
            raise ValueError("平台侧拒绝了")

        handler = PlatformActionHandler(FakePlatform(), extra={"x.y": boom})
        with pytest.raises(PlatformActionError) as ctx:
            await handler.call("x.y", {})
        assert "平台侧拒绝了" in ctx.value.reason

    async def test_extra_capability_missing_passes_through(self):
        """``extra`` 自己抛的能力缺失不该被包一层 —— 语义要保持。"""

        async def missing(params):
            raise PlatformCapabilityMissing("x.y", platform="fakeplat")

        handler = PlatformActionHandler(FakePlatform(), extra={"x.y": missing})
        with pytest.raises(PlatformCapabilityMissing):
            await handler.call("x.y", {})


# --------------------------------------------------------------------------- #
# 动作表推导
# --------------------------------------------------------------------------- #


class TestSupportedActions:
    def test_framework_actions_are_the_two_generic_ones(self):
        assert SUPPORTED_FRAMEWORK_ACTIONS == ("message.send_text", "session.context")

    def test_describe_includes_extra_without_duplicates(self):
        actions = describe_supported_actions(
            FakePlatform(), extra={"message.send_text": None, "qq.send_like": None}
        )
        assert actions.count("message.send_text") == 1, "重复项要去重"
        assert "qq.send_like" in actions

    def test_handler_supported_actions_match_describe(self):
        handler = PlatformActionHandler(FakePlatform(), extra={"a.b": None})
        assert handler.supported_actions() == describe_supported_actions(
            FakePlatform(), extra={"a.b": None}
        )
