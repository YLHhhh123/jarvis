"""``session.py``：session_id 与喂给大脑的文本。"""

from __future__ import annotations

from jarvis_adapter.session import format_for_brain, make_session_id

from .conftest import make_incoming


class TestMakeSessionId:
    def test_private_uses_user_id(self) -> None:
        msg = make_incoming(platform="telegram", user_id="12345", is_group=False)
        assert make_session_id(msg) == "telegram:private:12345"

    def test_group_uses_channel_id(self) -> None:
        msg = make_incoming(
            platform="telegram", channel_id="-1001234567890", user_id="42", is_group=True
        )
        assert make_session_id(msg) == "telegram:group:-1001234567890"

    def test_group_does_not_leak_speaker(self) -> None:
        """群聊 id 里不能带发言者，否则群成员就看到「各自独立的 bot」。"""
        msg = make_incoming(channel_id="g1", user_id="alice", is_group=True)
        assert "alice" not in make_session_id(msg)

    def test_different_groups_do_not_collide(self) -> None:
        a = make_session_id(make_incoming(platform="qq", channel_id="g1", is_group=True))
        b = make_session_id(make_incoming(platform="qq", channel_id="g2", is_group=True))
        assert a != b

    def test_different_platforms_do_not_collide(self) -> None:
        """同一个群 id 在两个平台上必须分开——否则记忆串台。"""
        a = make_session_id(make_incoming(platform="qq", channel_id="v", is_group=True))
        b = make_session_id(make_incoming(platform="discord", channel_id="v", is_group=True))
        assert a != b

    def test_same_user_private_vs_group_isolated(self) -> None:
        priv = make_session_id(make_incoming(platform="p", user_id="7", channel_id="7"))
        grp = make_session_id(
            make_incoming(platform="p", channel_id="7", user_id="7", is_group=True)
        )
        assert priv != grp

    def test_stable_across_calls(self) -> None:
        msg = make_incoming(channel_id="c", user_id="u", is_group=True)
        assert make_session_id(msg) == make_session_id(msg)

    def test_three_segments(self) -> None:
        """私聊用 user_id，所以第三段是发言者而不是 channel_id。"""
        sid = make_session_id(
            make_incoming(platform="webhook", channel_id="room", user_id="u9")
        )
        assert sid.split(":") == ["webhook", "private", "u9"]

    def test_three_segments_group(self) -> None:
        sid = make_session_id(
            make_incoming(
                platform="webhook", channel_id="room", user_id="u9", is_group=True
            )
        )
        assert sid.split(":") == ["webhook", "group", "room"]

    def test_url_safe_for_delete_route(self) -> None:
        """Jarvis 侧 ``DELETE /v1/session/{id}``，id 不能带斜杠/空格。"""
        sid = make_session_id(
            make_incoming(platform="qq", channel_id="-100200", is_group=True)
        )
        for ch in "/ ?#%":
            assert ch not in sid


class TestFormatForBrain:
    def test_group_includes_name_and_id(self) -> None:
        msg = make_incoming(
            is_group=True, user_id="10086", user_name="小明", text="我明天请假"
        )
        assert format_for_brain(msg) == "[小明(10086)] 我明天请假"

    def test_group_falls_back_to_id_when_no_name(self) -> None:
        msg = make_incoming(is_group=True, user_id="10086", text="hi")
        assert format_for_brain(msg) == "[10086(10086)] hi"

    def test_private_has_no_prefix(self) -> None:
        msg = make_incoming(is_group=False, user_id="1", user_name="小明", text="hi")
        assert format_for_brain(msg) == "hi"

    def test_group_keeps_body_verbatim(self) -> None:
        """正文不做 strip：缩进和空行可能是代码块的一部分。"""
        body = "  代码：\n    x = 1\n"
        msg = make_incoming(is_group=True, user_id="u", text=body)
        assert format_for_brain(msg).endswith(body)

    def test_group_blank_user_name(self) -> None:
        msg = make_incoming(is_group=True, user_id="42", user_name="   ", text="t")
        assert format_for_brain(msg) == "[42(42)] t"
