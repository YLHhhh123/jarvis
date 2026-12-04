"""OneBot v11 事件与消息段解析测试。

全部离线：不连 WS、不连 Jarvis，只喂 dict。
"""

from __future__ import annotations

import pytest

from jarvis_qq_adapter.onebot import (
    describe_event,
    format_group_line,
    is_group_message,
    is_message_event,
    is_private_message,
    normalize_segments,
    segments_to_text,
    sender_display_name,
)


# --------------------------------------------------------------------------- #
# 纯文本
# --------------------------------------------------------------------------- #


def test_text_only() -> None:
    parsed = segments_to_text(
        [{"type": "text", "data": {"text": "你好"}}], self_id=1000
    )
    assert parsed.text == "你好"
    assert parsed.at_self is False
    assert parsed.replied_message_id is None


def test_text_multiple_segments_concatenated() -> None:
    parsed = segments_to_text(
        [
            {"type": "text", "data": {"text": "前半"}},
            {"type": "text", "data": {"text": "后半"}},
        ]
    )
    assert parsed.text == "前半后半"


def test_at_with_name() -> None:
    parsed = segments_to_text(
        [
            {"type": "at", "data": {"qq": "123456", "name": "张三"}},
            {"type": "text", "data": {"text": " 你看这个"}},
        ],
        self_id=999,
    )
    assert parsed.text == "@张三 你看这个"
    # 不是 at 自己
    assert parsed.at_self is False
    assert parsed.at_user_ids == ("123456",)


def test_at_without_name_falls_back_to_qq() -> None:
    parsed = segments_to_text(
        [{"type": "at", "data": {"qq": "123456"}}], self_id=999
    )
    assert parsed.text == "@123456"


def test_at_self_detected() -> None:
    parsed = segments_to_text(
        [
            {"type": "at", "data": {"qq": "424242", "name": "小助手"}},
            {"type": "text", "data": {"text": " 在吗"}},
        ],
        self_id=424242,
    )
    assert parsed.at_self is True
    assert parsed.text == "@小助手 在吗"
    # at 自己不计入 at_user_ids
    assert parsed.at_user_ids == ()


def test_at_all() -> None:
    parsed = segments_to_text(
        [
            {"type": "at", "data": {"qq": "all"}},
            {"type": "text", "data": {"text": " 开会了"}},
        ],
        self_id=424242,
    )
    assert parsed.at_all is True
    assert parsed.at_self is False
    assert parsed.text == "@全体成员 开会了"


def test_self_id_as_string_still_matches() -> None:
    """OneBot 实现可能把 self_id 给成字符串；比较必须走 str()。"""
    parsed = segments_to_text(
        [{"type": "at", "data": {"qq": 424242}}], self_id="424242"
    )
    assert parsed.at_self is True


def test_image_is_placeholder() -> None:
    parsed = segments_to_text(
        [
            {"type": "text", "data": {"text": "看图"}},
            {
                "type": "image",
                "data": {"file": "abc.jpg", "url": "https://example.com/abc.jpg"},
            },
        ]
    )
    assert parsed.text == "看图[图片]"
    # 不下载、不保留 url
    assert "http" not in parsed.text


def test_face_and_mface() -> None:
    parsed = segments_to_text(
        [
            {"type": "face", "data": {"id": "1"}},
            {"type": "mface", "data": {"summary": "[笑]"}},
        ]
    )
    assert parsed.text == "[表情][表情]"


def test_reply_segment_records_id_but_emits_no_text() -> None:
    parsed = segments_to_text(
        [
            {"type": "reply", "data": {"id": "7788"}},
            {"type": "text", "data": {"text": "同意"}},
        ],
        self_id=1,
    )
    assert parsed.replied_message_id == "7788"
    assert parsed.text == "同意"


def test_unknown_segment_becomes_bracketed_type() -> None:
    parsed = segments_to_text(
        [{"type": "weird_future_type", "data": {}}]
    )
    assert parsed.text == "[weird_future_type]"


def test_record_video_file_placeholders() -> None:
    parsed = segments_to_text(
        [
            {"type": "record", "data": {}},
            {"type": "video", "data": {}},
            {"type": "file", "data": {}},
        ]
    )
    assert parsed.text == "[语音][视频][文件]"


def test_mixed_realistic_message() -> None:
    """一条真实群里会出现的混合消息。"""
    parsed = segments_to_text(
        [
            {"type": "at", "data": {"qq": "424242", "name": "小助手"}},
            {"type": "text", "data": {"text": " "}},
            {"type": "text", "data": {"text": "这张图说的是啥"}},
            {"type": "image", "data": {"file": "x.png"}},
            {"type": "face", "data": {"id": "14"}},
        ],
        self_id=424242,
    )
    assert parsed.text == "@小助手 这张图说的是啥[图片][表情]"
    assert parsed.at_self is True
    assert parsed.segment_types == ("at", "text", "text", "image", "face")


def test_empty_segments() -> None:
    parsed = segments_to_text([], self_id=1)
    assert parsed.text == ""
    assert parsed.is_empty() is True


def test_whitespace_only_is_empty() -> None:
    parsed = segments_to_text(
        [{"type": "text", "data": {"text": "   \n  "}}], self_id=1
    )
    assert parsed.is_empty() is True


def test_missing_data_key_does_not_crash() -> None:
    parsed = segments_to_text(
        [{"type": "text"}, {"type": "at"}, {"type": "image"}], self_id=1
    )
    # text 无 data → 不产出内容；at 无 qq → "@未知"；image → 占位
    assert parsed.text == "@未知[图片]"


# --------------------------------------------------------------------------- #
# normalize_segments
# --------------------------------------------------------------------------- #


def test_normalize_list() -> None:
    segs = [{"type": "text", "data": {"text": "x"}}]
    assert normalize_segments(segs) == segs


def test_normalize_none_and_empty_string() -> None:
    assert normalize_segments(None) == []
    assert normalize_segments("") == []


def test_normalize_cq_string_warns_and_treats_as_text(caplog) -> None:
    import logging

    with caplog.at_level(logging.WARNING):
        segs = normalize_segments("[CQ:at,qq=123] hi")
    assert segs == [{"type": "text", "data": {"text": "[CQ:at,qq=123] hi"}}]
    assert "messageFormat" in caplog.text


def test_normalize_plain_string_without_cq() -> None:
    segs = normalize_segments("纯文本")
    assert segs == [{"type": "text", "data": {"text": "纯文本"}}]


def test_normalize_tuple() -> None:
    assert normalize_segments(({"type": "text", "data": {"text": "a"}},))[
        0
    ]["type"] == "text"


# --------------------------------------------------------------------------- #
# 发送者名 / 群聊行格式
# --------------------------------------------------------------------------- #


def test_sender_name_prefers_card() -> None:
    sender = {"user_id": 10001, "nickname": "小明", "card": "张三"}
    assert sender_display_name(sender, 10001) == "张三"


def test_sender_name_falls_back_to_nickname() -> None:
    assert sender_display_name({"nickname": "小明", "card": ""}, 10001) == "小明"


def test_sender_name_falls_back_to_user_id() -> None:
    assert sender_display_name(None, 10001) == "10001"
    assert sender_display_name({}, 10001) == "10001"


def test_format_group_line() -> None:
    assert format_group_line("张三", 10001, "你好") == "[张三(10001)] 你好"


# --------------------------------------------------------------------------- #
# 事件分类 / 日志行
# --------------------------------------------------------------------------- #


def _group_event(**over: object) -> dict:
    base = {
        "post_type": "message",
        "message_type": "group",
        "self_id": 424242,
        "user_id": 10001,
        "group_id": 888888,
        "message": [{"type": "text", "data": {"text": "hi"}}],
        "sender": {"user_id": 10001, "nickname": "小明", "card": "张三"},
    }
    base.update(over)
    return base


def _private_event(**over: object) -> dict:
    base = {
        "post_type": "message",
        "message_type": "private",
        "self_id": 424242,
        "user_id": 10001,
        "message": [{"type": "text", "data": {"text": "hi"}}],
        "sender": {"user_id": 10001, "nickname": "小明"},
    }
    base.update(over)
    return base


def test_classifiers() -> None:
    assert is_message_event(_group_event()) is True
    assert is_group_message(_group_event()) is True
    assert is_private_message(_group_event()) is False
    assert is_private_message(_private_event()) is True
    assert is_message_event({"post_type": "notice"}) is False


def test_describe_group_event_has_no_message_body() -> None:
    line = describe_event(_group_event())
    assert "group=888888" in line
    assert "self_id=424242" in line
    # 不能把正文写进日志
    assert "hi" not in line


def test_describe_heartbeat() -> None:
    line = describe_event(
        {
            "post_type": "meta_event",
            "meta_event_type": "heartbeat",
            "self_id": 1,
            "status": {"online": True},
        }
    )
    assert "meta_event.heartbeat" in line


def test_describe_notice() -> None:
    line = describe_event(
        {
            "post_type": "notice",
            "notice_type": "notify",
            "sub_type": "poke",
            "group_id": 1,
            "user_id": 2,
        }
    )
    assert "notice.notify" in line


@pytest.mark.parametrize(
    "seg,expected",
    [
        ({"type": "json", "data": {}}, "[卡片]"),
        ({"type": "forward", "data": {}}, "[合并转发]"),
        ({"type": "poke", "data": {}}, "[戳一戳]"),
        ({"type": "location", "data": {}}, "[位置]"),
    ],
)
def test_more_placeholders(seg: dict, expected: str) -> None:
    assert segments_to_text([seg]).text == expected
