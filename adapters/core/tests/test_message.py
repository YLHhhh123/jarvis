"""``message.py``：字段契约与构造期校验。"""

from __future__ import annotations

import pytest

from jarvis_adapter.errors import InvalidMessageError
from jarvis_adapter.message import IncomingMessage, OutgoingMessage


class TestIncomingMessage:
    def test_minimal_construct(self) -> None:
        msg = IncomingMessage(
            platform="telegram",
            channel_id="-100123",
            user_id="42",
            text="hi",
        )
        assert msg.platform == "telegram"
        assert msg.channel_id == "-100123"
        assert msg.user_id == "42"
        assert msg.text == "hi"
        # 默认值
        assert msg.is_group is False
        assert msg.mentions_me is False
        assert msg.is_command is False
        assert msg.user_name == ""
        assert msg.message_id == ""
        assert msg.reply_to_id == ""
        assert msg.raw is None
        assert msg.timestamp_ms == 0

    def test_empty_platform_rejected(self) -> None:
        with pytest.raises(InvalidMessageError) as exc:
            IncomingMessage(platform="", channel_id="c", user_id="u", text="t")
        assert "platform" in str(exc.value)

    def test_whitespace_only_platform_rejected(self) -> None:
        with pytest.raises(InvalidMessageError) as exc:
            IncomingMessage(platform="   ", channel_id="c", user_id="u", text="t")
        assert "platform" in str(exc.value)

    def test_empty_channel_rejected(self) -> None:
        with pytest.raises(InvalidMessageError) as exc:
            IncomingMessage(platform="p", channel_id="", user_id="u", text="t")
        assert "channel_id" in str(exc.value)

    def test_empty_user_rejected(self) -> None:
        with pytest.raises(InvalidMessageError) as exc:
            IncomingMessage(platform="p", channel_id="c", user_id="", text="t")
        assert "user_id" in str(exc.value)

    def test_empty_text_allowed(self) -> None:
        """纯图片/表情转文本后是空串，这是合法输入；Router 会跳过它。"""
        msg = IncomingMessage(platform="p", channel_id="c", user_id="u", text="")
        assert msg.text == ""
        assert msg.is_empty is True

    def test_whitespace_text_counts_as_empty(self) -> None:
        msg = IncomingMessage(platform="p", channel_id="c", user_id="u", text="  \n\t ")
        assert msg.is_empty is True

    def test_non_str_text_rejected(self) -> None:
        with pytest.raises(InvalidMessageError) as exc:
            IncomingMessage(
                platform="p", channel_id="c", user_id="u", text=123  # type: ignore[arg-type]
            )
        assert "text" in str(exc.value)

    def test_non_str_platform_rejected(self) -> None:
        with pytest.raises(InvalidMessageError) as exc:
            IncomingMessage(
                platform=123, channel_id="c", user_id="u", text="t"  # type: ignore[arg-type]
            )
        assert "platform" in str(exc.value)

    def test_frozen(self) -> None:
        msg = IncomingMessage(platform="p", channel_id="c", user_id="u", text="t")
        with pytest.raises(Exception):
            msg.text = "changed"  # type: ignore[misc]

    def test_slots_no_dict(self) -> None:
        msg = IncomingMessage(platform="p", channel_id="c", user_id="u", text="t")
        assert not hasattr(msg, "__dict__")

    def test_display_name_prefers_user_name(self) -> None:
        msg = IncomingMessage(
            platform="p", channel_id="c", user_id="u1", text="t", user_name="小明"
        )
        assert msg.display_name == "小明"

    def test_display_name_falls_back_to_id(self) -> None:
        msg = IncomingMessage(platform="p", channel_id="c", user_id="u1", text="t")
        assert msg.display_name == "u1"

    def test_display_name_blank_user_name_falls_back(self) -> None:
        msg = IncomingMessage(
            platform="p", channel_id="c", user_id="u1", text="t", user_name="   "
        )
        assert msg.display_name == "u1"

    def test_raw_excluded_from_repr(self) -> None:
        """raw 可能是几十 KB 的协议结构，不能进日志。"""
        msg = IncomingMessage(
            platform="p", channel_id="c", user_id="u", text="t", raw={"big": "x" * 500}
        )
        assert "big" not in repr(msg)


class TestOutgoingMessage:
    def test_construct(self) -> None:
        out = OutgoingMessage(channel_id="c1", text="hi")
        assert out.channel_id == "c1"
        assert out.text == "hi"
        assert out.is_group is False
        assert out.reply_to_id == ""

    def test_empty_channel_rejected(self) -> None:
        with pytest.raises(InvalidMessageError) as exc:
            OutgoingMessage(channel_id="", text="hi")
        assert "channel_id" in str(exc.value)

    def test_empty_text_allowed(self) -> None:
        """空文本不在这里拦：分段函数的输出不会是空串，但构造本身不该炸。"""
        out = OutgoingMessage(channel_id="c", text="")
        assert out.text == ""

    def test_non_str_text_rejected(self) -> None:
        with pytest.raises(InvalidMessageError) as exc:
            OutgoingMessage(channel_id="c", text=None)  # type: ignore[arg-type]
        assert "text" in str(exc.value)

    def test_frozen(self) -> None:
        out = OutgoingMessage(channel_id="c", text="t")
        with pytest.raises(Exception):
            out.text = "x"  # type: ignore[misc]
