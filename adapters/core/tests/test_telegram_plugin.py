"""Telegram 插件（``jarvis_adapter/builtin/telegram/``）测试。

三层：

1. **``convert``**：纯函数，只喂 dict。覆盖 chat.type 四种、论坛话题、
   @ 的三种形态、指令的四种形态、媒体占位符、丢弃规则、UTF-16 偏移。
2. **``api``**：起一个**真的** aiohttp 假 Bot API server（本地随机端口），
   真跑一遍 HTTP 往返。验证 ok:false 抛错、429 等够 retry_after、
   网络错误重试、chat_id 负数保留、thread_id 传参。
3. **``TelegramAdapter``**：用假 API 桩，不碰任何端口（webhook 模式除外），
   验证轮询启动、emit、offset 递增、channel_id 拆分、stop 幂等。

为什么 api 层要用真 server 而不是 patch aiohttp 的内部方法：
patch 掉 `ClientSession.post` 会掩盖「chat_id 到底序列化成什么了」
「timeout 参数有没有传下去」这类错误——而那些正是这一层唯一要保证的事。
真 server 上还能顺带验证 JSON 里负数 id 的符号没丢。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from aiohttp import web

from jarvis_adapter.context import PluginContext, make_plugin_logger
from jarvis_adapter.manager import PluginManager, read_manifest
from jarvis_adapter.message import IncomingMessage, OutgoingMessage

from jarvis_adapter.builtin.telegram.adapter import (
    MODE_POLLING,
    MODE_WEBHOOK,
    TelegramAdapter,
)
from jarvis_adapter.builtin.telegram.api import (
    TelegramAPI,
    TelegramAPIError,
    TelegramNetworkError,
)
from jarvis_adapter.builtin.telegram.convert import (
    channel_of,
    classify_command,
    id_str,
    is_forum_topic,
    media_to_text,
    parse_channel_id,
    slice_utf16,
    update_to_message,
    user_display_name,
    utf16_len,
)

BOT_ID = "70001"
BOT_USERNAME = "mybot"
USER_ID = "10001"
GROUP_ID = -1001234567890  # -100 开头 = 超级群
SMALL_GROUP_ID = -987654321  # 普通群
CHANNEL_ID = -100200300  # 频道


# --------------------------------------------------------------------------- #
# Update 构造器
# --------------------------------------------------------------------------- #


def user(
    user_id: int | str = USER_ID,
    *,
    first_name: str = "张",
    last_name: str = "三",
    username: str = "zhangsan",
    is_bot: bool = False,
) -> dict[str, Any]:
    data: dict[str, Any] = {"id": int(user_id), "is_bot": is_bot}
    if first_name:
        data["first_name"] = first_name
    if last_name:
        data["last_name"] = last_name
    if username:
        data["username"] = username
    return data


def chat(
    chat_id: int | str = GROUP_ID,
    chat_type: str = "supergroup",
    title: str = "某群",
) -> dict[str, Any]:
    data: dict[str, Any] = {"id": int(chat_id), "type": chat_type}
    if chat_type != "private":
        data["title"] = title
    return data


def msg(
    *,
    text: str | None = "你好",
    chat_obj: dict[str, Any] | None = None,
    from_obj: dict[str, Any] | None = None,
    message_id: int = 42,
    date: int = 1_700_000_000,
    **extra: Any,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "message_id": message_id,
        "from": from_obj if from_obj is not None else user(),
        "chat": chat_obj if chat_obj is not None else chat(),
        "date": date,
    }
    if text is not None:
        data["text"] = text
    data.update(extra)
    return data


def upd(message: dict[str, Any] | None, update_id: int = 123456) -> dict[str, Any]:
    data: dict[str, Any] = {"update_id": update_id}
    if message is not None:
        data["message"] = message
    return data


def convert(update: dict[str, Any], **kwargs: Any) -> IncomingMessage | None:
    opts: dict[str, Any] = {"bot_id": BOT_ID, "bot_username": BOT_USERNAME}
    opts.update(kwargs)
    return update_to_message(update, **opts)


def entity(kind: str, offset: int, length: int, **extra: Any) -> dict[str, Any]:
    data: dict[str, Any] = {"type": kind, "offset": offset, "length": length}
    data.update(extra)
    return data


# --------------------------------------------------------------------------- #
# 1. 基础：私聊 / 群 / 超级群 / 频道
# --------------------------------------------------------------------------- #


def test_private_chat() -> None:
    m = convert(
        upd(msg(text="在吗", chat_obj=chat(USER_ID, "private"), from_obj=user()))
    )
    assert m is not None
    assert m.platform == "telegram"
    assert m.is_group is False
    assert m.channel_id == str(USER_ID)  # 正数
    assert m.user_id == str(USER_ID)
    assert m.text == "在吗"


def test_group_chat_keeps_negative_id() -> None:
    m = convert(upd(msg(chat_obj=chat(SMALL_GROUP_ID, "group"))))
    assert m is not None
    assert m.is_group is True
    assert m.channel_id == str(SMALL_GROUP_ID)
    assert m.channel_id.startswith("-")


def test_supergroup_negative_100_id() -> None:
    m = convert(upd(msg(chat_obj=chat(GROUP_ID, "supergroup"))))
    assert m is not None
    assert m.is_group is True
    assert m.channel_id == str(GROUP_ID)
    assert m.channel_id.startswith("-100")


def test_channel_is_group() -> None:
    m = convert(upd(msg(chat_obj=chat(CHANNEL_ID, "channel"))))
    assert m is not None
    assert m.is_group is True
    assert m.channel_id == str(CHANNEL_ID)


def test_unknown_chat_type_treated_as_group() -> None:
    """未知 chat.type 按群处理：宁可少回，也不能把群内容写进私聊记忆。"""
    m = convert(upd(msg(chat_obj={"id": -555, "type": "future_type"})))
    assert m is not None
    assert m.is_group is True


# --------------------------------------------------------------------------- #
# 2. 论坛话题（最关键的边界）
# --------------------------------------------------------------------------- #


def test_forum_topic_channel_id_has_thread_suffix() -> None:
    m = convert(
        upd(
            msg(
                chat_obj=chat(GROUP_ID, "supergroup"),
                message_thread_id=7,
                is_topic_message=True,
            )
        )
    )
    assert m is not None
    assert m.channel_id == f"{GROUP_ID}:7"
    assert m.is_group is True


def test_non_topic_message_has_no_suffix() -> None:
    m = convert(upd(msg(chat_obj=chat(GROUP_ID, "supergroup"))))
    assert m is not None
    assert m.channel_id == str(GROUP_ID)
    assert ":" not in m.channel_id


def test_thread_id_without_topic_flag_does_not_add_suffix() -> None:
    """``message_thread_id`` 也出现在「对某条消息的回复线程」里，
    那种消息本来就该留在群会话里——不能因为它有 thread_id 就分裂会话。"""
    m = convert(
        upd(
            msg(
                chat_obj=chat(GROUP_ID, "supergroup"),
                message_thread_id=9,
                is_topic_message=False,
            )
        )
    )
    assert m is not None
    assert m.channel_id == str(GROUP_ID)


def test_topic_flag_without_thread_id_does_not_add_suffix() -> None:
    """没有 id 就拼不出稳定键，退回群 id（总比拼出 ``chat:0`` 好）。"""
    m = convert(
        upd(msg(chat_obj=chat(GROUP_ID, "supergroup"), is_topic_message=True))
    )
    assert m is not None
    assert m.channel_id == str(GROUP_ID)


def test_topic_zero_thread_id_ignored() -> None:
    m = convert(
        upd(
            msg(
                chat_obj=chat(GROUP_ID, "supergroup"),
                message_thread_id=0,
                is_topic_message=True,
            )
        )
    )
    assert m is not None
    assert m.channel_id == str(GROUP_ID)


def test_two_topics_produce_different_channel_ids() -> None:
    """同一个群的两个话题必须是两个会话——这是本次实现的核心正确性。"""
    a = convert(
        upd(msg(chat_obj=chat(GROUP_ID), message_thread_id=1, is_topic_message=True))
    )
    b = convert(
        upd(msg(chat_obj=chat(GROUP_ID), message_thread_id=2, is_topic_message=True))
    )
    assert a is not None and b is not None
    assert a.channel_id != b.channel_id
    # 但 chat 部分相同
    assert a.channel_id.split(":")[0] == b.channel_id.split(":")[0]


def test_topic_helpers_directly() -> None:
    c = chat(GROUP_ID)
    assert is_forum_topic({"is_topic_message": True, "message_thread_id": 5}) is True
    assert is_forum_topic({"is_topic_message": True}) is False
    assert is_forum_topic({"message_thread_id": 5}) is False
    assert channel_of(c, {"is_topic_message": True, "message_thread_id": 5}) == (
        f"{GROUP_ID}:5"
    )
    assert channel_of(c, {}) == str(GROUP_ID)
    assert channel_of({}, {}) == ""


def test_parse_channel_id() -> None:
    assert parse_channel_id(f"{GROUP_ID}:7") == (str(GROUP_ID), 7)
    assert parse_channel_id(str(GROUP_ID)) == (str(GROUP_ID), None)
    assert parse_channel_id(str(USER_ID)) == (str(USER_ID), None)
    # 脏数据整体当 chat_id，不猜
    assert parse_channel_id(f"{GROUP_ID}:abc") == (f"{GROUP_ID}:abc", None)
    assert parse_channel_id(f"{GROUP_ID}:0") == (f"{GROUP_ID}:0", None)
    assert parse_channel_id(f"{GROUP_ID}:-3") == (f"{GROUP_ID}:-3", None)
    assert parse_channel_id("") == ("", None)


# --------------------------------------------------------------------------- #
# 3. mentions_me
# --------------------------------------------------------------------------- #


def test_mention_entity_at_start() -> None:
    text = f"@{BOT_USERNAME} 你好"
    m = convert(
        upd(msg(text=text, entities=[entity("mention", 0, len(BOT_USERNAME) + 1)]))
    )
    assert m is not None
    assert m.mentions_me is True


def test_mention_entity_with_leading_space() -> None:
    """Telegram 客户端会在 @ 前插空格，offset=1。卡 offset==0 会漏判。"""
    text = f" @{BOT_USERNAME} 你好"
    m = convert(
        upd(msg(text=text, entities=[entity("mention", 1, len(BOT_USERNAME) + 1)]))
    )
    assert m is not None
    assert m.mentions_me is True


def test_mention_other_user_is_not_me() -> None:
    text = "@someoneelse 你好"
    m = convert(
        upd(msg(text=text, entities=[entity("mention", 0, len("someoneelse") + 1)]))
    )
    assert m is not None
    assert m.mentions_me is False


def test_text_mention_entity_matches_bot_id() -> None:
    text = "小明 你好"
    m = convert(
        upd(
            msg(
                text=text,
                entities=[
                    entity(
                        "text_mention",
                        0,
                        2,
                        user={"id": int(BOT_ID), "is_bot": True, "first_name": "Bot"},
                    )
                ],
            )
        )
    )
    assert m is not None
    assert m.mentions_me is True


def test_text_mention_entity_other_id_not_me() -> None:
    m = convert(
        upd(
            msg(
                text="小明 你好",
                entities=[
                    entity("text_mention", 0, 2, user={"id": 999, "first_name": "B"})
                ],
            )
        )
    )
    assert m is not None
    assert m.mentions_me is False


def test_reply_to_bot_counts_as_mention() -> None:
    """Telegram 最常见的交互：点「回复」，不 @。必须认。"""
    m = convert(
        upd(
            msg(
                text="这个啥意思",
                reply_to_message={
                    "message_id": 41,
                    "from": {"id": int(BOT_ID), "is_bot": True},
                },
            )
        )
    )
    assert m is not None
    assert m.mentions_me is True
    assert m.reply_to_id == "41"


def test_reply_to_human_is_not_mention() -> None:
    m = convert(
        upd(
            msg(
                text="你说啥",
                reply_to_message={"message_id": 41, "from": {"id": 555, "is_bot": False}},
            )
        )
    )
    assert m is not None
    assert m.mentions_me is False
    assert m.reply_to_id == "41"


def test_mention_inside_long_text_not_at_start() -> None:
    text = f"你好 @{BOT_USERNAME} 看一下"
    offset = utf16_len("你好 ")
    m = convert(
        upd(msg(text=text, entities=[entity("mention", offset, len(BOT_USERNAME) + 1)]))
    )
    assert m is not None
    assert m.mentions_me is True


def test_mention_with_emoji_before_it_uses_utf16_offsets() -> None:
    """emoji 占 2 个 UTF-16 码元。用 Python 偏移切片会切错。"""
    text = f"😀 @{BOT_USERNAME}"
    offset = utf16_len("😀 ")
    assert offset == 3  # 😀 (2) + space (1)
    m = convert(
        upd(msg(text=text, entities=[entity("mention", offset, len(BOT_USERNAME) + 1)]))
    )
    assert m is not None
    assert m.mentions_me is True


def test_private_chat_never_sets_mentions_me() -> None:
    """私聊不需要这个标记；算了反而让日志理由变成「被点名」。"""
    m = convert(
        upd(
            msg(
                text=f"@{BOT_USERNAME} hi",
                chat_obj=chat(USER_ID, "private"),
                entities=[entity("mention", 0, len(BOT_USERNAME) + 1)],
            )
        )
    )
    assert m is not None
    assert m.is_group is False
    assert m.mentions_me is False


# --------------------------------------------------------------------------- #
# 4. is_command
# --------------------------------------------------------------------------- #


def test_private_command() -> None:
    m = convert(
        upd(
            msg(
                text="/start",
                chat_obj=chat(USER_ID, "private"),
                entities=[entity("bot_command", 0, len("/start"))],
            )
        )
    )
    assert m is not None
    assert m.is_command is True
    assert m.text == "/start"


def test_group_command_without_bot_suffix() -> None:
    m = convert(upd(msg(text="/help", entities=[entity("bot_command", 0, 5)])))
    assert m is not None
    assert m.is_command is True
    assert m.text == "/help"


def test_group_command_with_own_bot_suffix_is_stripped() -> None:
    text = f"/help@{BOT_USERNAME} 参数"
    m = convert(
        upd(
            msg(
                text=text,
                entities=[entity("bot_command", 0, len(f"/help@{BOT_USERNAME}"))],
            )
        )
    )
    assert m is not None
    assert m.is_command is True
    assert m.text == "/help 参数"


def test_group_command_for_other_bot_is_dropped() -> None:
    text = "/help@otherbot"
    m = convert(
        upd(msg(text=text, entities=[entity("bot_command", 0, len(text))]))
    )
    # 整条消息仍然产出，但**不是给我们的指令**
    assert m is not None
    assert m.is_command is False
    assert m.text == text  # 正文原样保留（不改别人的话）


def test_command_suffix_case_insensitive() -> None:
    text = "/Help@MyBot"
    m = convert(
        upd(msg(text=text, entities=[entity("bot_command", 0, len(text))]))
    )
    assert m is not None
    assert m.is_command is True
    assert m.text == "/Help"


def test_slash_inside_text_is_not_command() -> None:
    m = convert(upd(msg(text="请看 /help 这个")))
    assert m is not None
    assert m.is_command is False
    assert m.text == "请看 /help 这个"


def test_plain_text_is_not_command() -> None:
    m = convert(upd(msg(text="你好")))
    assert m is not None
    assert m.is_command is False


def test_command_without_entities_falls_back_to_prefix() -> None:
    """某些中转/自建 server 丢 entities：退回字符串判断。"""
    m = convert(upd(msg(text="/status 今天")))
    assert m is not None
    assert m.is_command is True


def test_empty_prefix_disables_command() -> None:
    m = convert(upd(msg(text="/help")), command_prefix="")
    assert m is not None
    assert m.is_command is False
    assert m.text == "/help"


def test_classify_command_unknown_username_rejects_at_commands() -> None:
    """不知道自己是 @who 时，带 @ 的指令一律不认（不抢别的 bot 的活）。"""
    ok, text = classify_command(
        "/help@somebot",
        [entity("bot_command", 0, len("/help@somebot"))],
        bot_username="",
        is_group=True,
    )
    assert ok is False
    assert text == "/help@somebot"


def test_classify_command_dirty_suffix() -> None:
    ok, text = classify_command(
        "/cmd@",
        [entity("bot_command", 0, len("/cmd@"))],
        bot_username=BOT_USERNAME,
        is_group=True,
    )
    assert ok is True
    assert text == "/cmd"


# --------------------------------------------------------------------------- #
# 5. 媒体占位符
# --------------------------------------------------------------------------- #


def test_photo_with_caption() -> None:
    m = convert(upd(msg(text=None, photo=[{"file_id": "x", "width": 1}], caption="这是说明")))
    assert m is not None
    assert m.text == "[图片] 这是说明"


def test_document_with_file_name() -> None:
    m = convert(
        upd(msg(text=None, document={"file_id": "d", "file_name": "报告.pdf"}))
    )
    assert m is not None
    assert "报告.pdf" in m.text
    assert m.text.startswith("[文件")
    assert m.text == "[文件: 报告.pdf]"


def test_document_without_name() -> None:
    m = convert(upd(msg(text=None, document={"file_id": "d"})))
    assert m is not None
    assert m.text == "[文件]"


def test_sticker_with_emoji() -> None:
    m = convert(upd(msg(text=None, sticker={"file_id": "s", "emoji": "😂"})))
    assert m is not None
    assert m.text == "[贴纸 😂]"


def test_sticker_without_emoji() -> None:
    m = convert(upd(msg(text=None, sticker={"file_id": "s"})))
    assert m is not None
    assert m.text == "[贴纸]"


@pytest.mark.parametrize(
    ("field", "value", "expected"),
    [
        ("voice", {"file_id": "v", "duration": 3}, "[语音]"),
        ("video", {"file_id": "v", "duration": 9}, "[视频]"),
        ("video_note", {"file_id": "v"}, "[圆视频]"),
        ("animation", {"file_id": "v"}, "[GIF]"),
        ("location", {"latitude": 1.0, "longitude": 2.0}, "[位置]"),
        ("dice", {"emoji": "🎲", "value": 4}, "[骰子]"),
    ],
)
def test_simple_media_placeholders(field: str, value: Any, expected: str) -> None:
    m = convert(upd(msg(text=None, **{field: value})))
    assert m is not None
    assert m.text == expected


def test_audio_with_title() -> None:
    m = convert(
        upd(msg(text=None, audio={"file_id": "a", "title": "某首歌", "duration": 200}))
    )
    assert m is not None
    assert m.text == "[音频: 某首歌]"


def test_venue_with_title() -> None:
    m = convert(
        upd(
            msg(
                text=None,
                venue={"location": {"latitude": 1, "longitude": 2}, "title": "某店"},
            )
        )
    )
    assert m is not None
    assert m.text == "[地点: 某店]"


def test_contact_with_name() -> None:
    m = convert(
        upd(
            msg(
                text=None,
                contact={"phone_number": "13800000000", "first_name": "李", "last_name": "四"},
            )
        )
    )
    assert m is not None
    assert m.text == "[联系人: 李 四]"


def test_poll_with_question() -> None:
    m = convert(
        upd(
            msg(
                text=None,
                poll={
                    "id": "p",
                    "question": "吃啥",
                    "options": [{"text": "A"}, {"text": "B"}],
                },
            )
        )
    )
    assert m is not None
    assert m.text == "[投票: 吃啥]"


def test_unknown_media_falls_back_to_field_name() -> None:
    m = convert(upd(msg(text=None, future_media_type={"file_id": "x"})))
    assert m is not None
    assert m.text == "[future_media_type]"


def test_media_and_text_are_separate_inputs() -> None:
    """text 优先：有 text 就不再拼占位符（一条消息不会同时有两者，
    但中转服务可能塞脏数据，此时以 text 为准更接近用户所见）。"""
    m = convert(upd(msg(text="正文", photo=[{"file_id": "x"}])))
    assert m is not None
    assert m.text == "正文"


def test_media_to_text_order_is_stable() -> None:
    """同时有多个媒体字段时按固定顺序拼，保证同一输入转出同一结果。"""
    twice = {
        "photo": [{"file_id": "p"}],
        "document": {"file_id": "d", "file_name": "a.txt"},
    }
    assert media_to_text(dict(reversed(list(twice.items())))) == media_to_text(twice)


def test_service_message_produces_empty_text() -> None:
    """入群系统消息不该被渲染成 ``[new_chat_members]`` 让 bot 去回。"""
    m = convert(upd(msg(text=None, new_chat_members=[user(555)])))
    assert m is not None
    assert m.text == ""
    assert m.is_empty is True


# --------------------------------------------------------------------------- #
# 6. 丢弃规则
# --------------------------------------------------------------------------- #


def test_edited_message_is_dropped() -> None:
    assert convert({"update_id": 1, "edited_message": msg()}) is None


def test_callback_query_is_dropped() -> None:
    assert convert({"update_id": 2, "callback_query": {"id": "x"}}) is None


def test_channel_post_is_dropped() -> None:
    assert convert({"update_id": 3, "channel_post": msg()}) is None


def test_my_chat_member_is_dropped() -> None:
    assert convert({"update_id": 4, "my_chat_member": {}}) is None


def test_empty_update_is_dropped() -> None:
    assert convert({"update_id": 5}) is None


def test_bot_message_is_dropped() -> None:
    """别的 bot 发的：**防循环的关键**。"""
    assert convert(upd(msg(from_obj=user(888, is_bot=True)))) is None


def test_own_message_is_dropped() -> None:
    assert convert(upd(msg(from_obj=user(BOT_ID, is_bot=True)))) is None


def test_own_message_dropped_even_without_is_bot_flag() -> None:
    assert convert(upd(msg(from_obj=user(BOT_ID, is_bot=False)))) is None


def test_missing_chat_is_dropped() -> None:
    message = msg()
    message.pop("chat")
    assert convert(upd(message)) is None


def test_missing_sender_is_dropped() -> None:
    message = msg()
    message.pop("from")
    assert convert(upd(message)) is None


def test_non_mapping_update_is_dropped() -> None:
    assert convert("not a dict") is None  # type: ignore[arg-type]
    assert convert(None) is None  # type: ignore[arg-type]


def test_channel_post_without_from_uses_sender_chat() -> None:
    """频道匿名发帖：只有 sender_chat，没有 from。用频道 id 当说话人。"""
    message = {
        "message_id": 9,
        "sender_chat": {"id": CHANNEL_ID, "type": "channel", "title": "某频道"},
        "chat": {"id": CHANNEL_ID, "type": "channel", "title": "某频道"},
        "date": 1_700_000_000,
        "text": "频道贴",
    }
    m = convert(upd(message))
    assert m is not None
    assert m.user_id == str(CHANNEL_ID)
    assert m.is_group is True
    assert m.user_name == "某频道"


# --------------------------------------------------------------------------- #
# 7. user_name
# --------------------------------------------------------------------------- #


def test_name_joins_first_and_last() -> None:
    m = convert(upd(msg(from_obj=user(first_name="张", last_name="三", username="zs"))))
    assert m is not None
    assert m.user_name == "张 三"


def test_name_without_last() -> None:
    m = convert(upd(msg(from_obj=user(first_name="张", last_name="", username="zs"))))
    assert m is not None
    assert m.user_name == "张"


def test_name_falls_back_to_username() -> None:
    m = convert(
        upd(msg(from_obj=user(first_name="", last_name="", username="onlyuser")))
    )
    assert m is not None
    assert m.user_name == "onlyuser"


def test_name_falls_back_to_user_id() -> None:
    m = convert(upd(msg(from_obj=user(first_name="", last_name="", username=""))))
    assert m is not None
    assert m.user_name == str(USER_ID)


def test_user_display_name_whitespace() -> None:
    assert user_display_name({"first_name": "  ", "last_name": "  ", "username": ""}, "5") == "5"
    assert user_display_name({}, "5") == "5"


# --------------------------------------------------------------------------- #
# 8. 元信息与工具函数
# --------------------------------------------------------------------------- #


def test_message_id_and_timestamp() -> None:
    m = convert(upd(msg(message_id=777, date=1_700_000_000)))
    assert m is not None
    assert m.message_id == "777"
    assert m.timestamp_ms == 1_700_000_000_000


def test_reply_to_id_empty_when_not_reply() -> None:
    m = convert(upd(msg()))
    assert m is not None
    assert m.reply_to_id == ""


def test_raw_is_preserved() -> None:
    u = upd(msg())
    m = convert(u)
    assert m is not None
    assert m.raw is u


def test_id_str_keeps_negative_sign() -> None:
    assert id_str(-1001234567890) == "-1001234567890"
    assert id_str(-1001234567890.0) == "-1001234567890"
    assert id_str(" -100 ") == "-100"
    assert id_str(None) == ""
    assert id_str(True) == ""


def test_utf16_len_and_slice() -> None:
    assert utf16_len("abc") == 3
    assert utf16_len("😀") == 2
    assert utf16_len("a😀b") == 4
    assert slice_utf16("abcdef", 1, 3) == "bcd"
    assert slice_utf16("a😀b", 1, 2) == "😀"
    assert slice_utf16("abc", 0, 0) == ""
    assert slice_utf16("abc", -1, 2) == ""
    assert slice_utf16("abc", 10, 2) == ""


# --------------------------------------------------------------------------- #
# 9. api.py —— 真 HTTP 往返（本地假 Bot API server）
# --------------------------------------------------------------------------- #


class Seq:
    """按顺序消费的响应队列（验证重试用）。

    为什么不用裸 ``list``：``result`` 本身可能就是一个 list
    （``getUpdates`` 返回的就是数组），用 list 表示「响应序列」会歧义。
    包一层才分得清。
    """

    def __init__(self, *items: Any) -> None:
        self.items = list(items)

    def next(self) -> Any:
        if len(self.items) > 1:
            return self.items.pop(0)
        return self.items[0] if self.items else {"ok": True, "result": None}


class FakeBotAPI:
    """一个能按脚本回应的本地 Telegram Bot API 桩。

    ``routes[method]`` 可以是：
      - 其它任意值 → 200 + ``{"ok": true, "result": <值>}``
      - ``(status, dict)`` → 指定状态码 + 原始 body
      - 可调用对象 ``async (request, body) -> web.Response``
      - ``Seq(a, b, ...)`` → 依次消费（用于验证重试）

    记录每次调用的 method / body，供断言「参数到底传成什么样了」。
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.routes: dict[str, Any] = {}
        self._runner: web.AppRunner | None = None
        self.base_url = ""
        self.delay: float = 0.0

    async def __aenter__(self) -> "FakeBotAPI":
        app = web.Application()
        app.router.add_post("/bot{token}/{method}", self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.base_url = f"http://127.0.0.1:{port}"
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    def on(self, method: str, response: Any) -> None:
        self.routes[method] = response

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        method = request.match_info["method"]
        body = await request.json()
        self.calls.append({"method": method, "body": body, "token": request.match_info["token"]})
        if self.delay:
            await asyncio.sleep(self.delay)

        scripted = self.routes.get(method)
        if scripted is None:
            return web.json_response(
                {"ok": False, "error_code": 404, "description": f"no route {method}"},
                status=404,
            )
        if isinstance(scripted, Seq):
            scripted = scripted.next()
        if callable(scripted):
            return await scripted(request, body)
        if isinstance(scripted, tuple):
            status, payload = scripted
            return web.json_response(payload, status=status)
        return web.json_response({"ok": True, "result": scripted})

    def method_calls(self, method: str) -> list[dict[str, Any]]:
        return [c for c in self.calls if c["method"] == method]


@pytest.fixture
async def fake_bot_api() -> Any:
    async with FakeBotAPI() as server:
        yield server


class FakeClock:
    """记录 sleep 请求、不真的等待。用于验 429 的 retry_after。"""

    def __init__(self) -> None:
        self.sleeps: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        await asyncio.sleep(0)


async def test_get_me_ok(fake_bot_api: FakeBotAPI) -> None:
    fake_bot_api.on(
        "getMe",
        {"id": int(BOT_ID), "is_bot": True, "username": BOT_USERNAME, "first_name": "Bot"},
    )
    api = TelegramAPI("123:abc", base_url=fake_bot_api.base_url, min_interval=0)
    try:
        me = await api.get_me()
    finally:
        await api.close()
    assert me["id"] == int(BOT_ID)
    assert me["username"] == BOT_USERNAME
    assert me["is_bot"] is True
    assert fake_bot_api.calls[0]["token"] == "123:abc"


async def test_ok_false_raises_with_description(fake_bot_api: FakeBotAPI) -> None:
    fake_bot_api.on(
        "sendMessage", (400, {"ok": False, "error_code": 400, "description": "Bad Request: chat not found"})
    )
    api = TelegramAPI("t", base_url=fake_bot_api.base_url, min_interval=0)
    try:
        with pytest.raises(TelegramAPIError) as exc_info:
            await api.send_message(GROUP_ID, "hi")
    finally:
        await api.close()
    assert "chat not found" in str(exc_info.value)
    assert exc_info.value.error_code == 400
    assert exc_info.value.method == "sendMessage"


async def test_ok_false_with_http_200_also_raises(fake_bot_api: FakeBotAPI) -> None:
    """Telegram 有些业务错误是 200 + ok:false。不能静默当成功。"""
    fake_bot_api.on(
        "sendMessage",
        (200, {"ok": False, "error_code": 403, "description": "Forbidden: bot was blocked"}),
    )
    api = TelegramAPI("t", base_url=fake_bot_api.base_url, min_interval=0)
    try:
        with pytest.raises(TelegramAPIError, match="blocked"):
            await api.send_message(USER_ID, "hi")
    finally:
        await api.close()


async def test_429_waits_retry_after_then_succeeds(fake_bot_api: FakeBotAPI) -> None:
    """429 必须等够 retry_after 秒，而不是指数退避。"""
    fake_bot_api.on(
        "sendMessage",
        Seq(
            (429, {"ok": False, "error_code": 429, "description": "Too Many Requests",
                   "parameters": {"retry_after": 7}}),
            {"message_id": 1},
        ),
    )
    clock = FakeClock()
    api = TelegramAPI(
        "t", base_url=fake_bot_api.base_url, min_interval=0, sleep=clock.sleep
    )
    try:
        result = await api.send_message(GROUP_ID, "hi")
    finally:
        await api.close()

    assert result.get("message_id") == 1
    assert 7.0 in clock.sleeps
    assert len(fake_bot_api.method_calls("sendMessage")) == 2


async def test_429_exhausted_raises(fake_bot_api: FakeBotAPI) -> None:
    too_many = (
        429,
        {"ok": False, "error_code": 429, "description": "Too Many Requests",
         "parameters": {"retry_after": 1}},
    )
    fake_bot_api.on("sendMessage", Seq(too_many, too_many, too_many))
    clock = FakeClock()
    api = TelegramAPI(
        "t",
        base_url=fake_bot_api.base_url,
        min_interval=0,
        sleep=clock.sleep,
        max_429_retries=1,
    )
    try:
        with pytest.raises(TelegramAPIError) as exc_info:
            await api.send_message(GROUP_ID, "hi")
    finally:
        await api.close()
    assert exc_info.value.retry_after == 1


async def test_http_5xx_with_ok_false_raises_without_retry() -> None:
    """503 + ``ok:false`` 是**业务**错误，不能当成网络错误重试。

    重试一个「对面明确说不行」的请求只会白耗配额——区分这两者的意义就在这里。
    """
    from aiohttp import web as _web

    state = {"n": 0}

    async def handler(request: _web.Request) -> _web.StreamResponse:
        state["n"] += 1
        return _web.json_response(
            {"ok": False, "error_code": 503, "description": "Service Unavailable"},
            status=503,
        )

    app = _web.Application()
    app.router.add_post("/bot{token}/{method}", handler)
    runner = _web.AppRunner(app)
    await runner.setup()
    site = _web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    api = TelegramAPI("t", base_url=f"http://127.0.0.1:{port}", min_interval=0)
    try:
        with pytest.raises(TelegramAPIError) as exc_info:
            await api.get_me()
    finally:
        await api.close()
        await runner.cleanup()

    assert exc_info.value.error_code == 503
    assert state["n"] == 1  # 只打了一次


async def test_network_error_retries_with_backoff() -> None:
    """连不上 → 按 0.5 / 1.0 指数退避重试 2 次 → 抛网络错误。

    用一个已关闭的端口（1）模拟「DNS 挂了 / 服务没起」这类永不成功的连接。
    """
    clock = FakeClock()
    api = TelegramAPI(
        "t",
        base_url="http://127.0.0.1:1",
        min_interval=0,
        sleep=clock.sleep,
        network_retries=2,
    )
    try:
        with pytest.raises(TelegramNetworkError):
            await api.get_me()
    finally:
        await api.close()
    # 两次重试 → 两次退避 0.5 / 1.0
    assert clock.sleeps == [0.5, 1.0]


async def test_send_message_passes_reply_and_thread(fake_bot_api: FakeBotAPI) -> None:
    fake_bot_api.on("sendMessage", {"message_id": 111})
    api = TelegramAPI("t", base_url=fake_bot_api.base_url, min_interval=0)
    try:
        await api.send_message(GROUP_ID, "回复", reply_to=42, thread_id=7)
    finally:
        await api.close()

    body = fake_bot_api.method_calls("sendMessage")[0]["body"]
    assert body["chat_id"] == str(GROUP_ID)
    assert body["chat_id"].startswith("-100")  # 负号没丢
    assert body["reply_parameters"]["message_id"] == 42
    assert body["message_thread_id"] == 7
    assert "parse_mode" not in body


async def test_send_message_without_reply_has_no_params(fake_bot_api: FakeBotAPI) -> None:
    fake_bot_api.on("sendMessage", {"message_id": 1})
    api = TelegramAPI("t", base_url=fake_bot_api.base_url, min_interval=0)
    try:
        await api.send_message(USER_ID, "hi")
    finally:
        await api.close()
    body = fake_bot_api.method_calls("sendMessage")[0]["body"]
    assert "reply_parameters" not in body
    assert "message_thread_id" not in body
    assert body["chat_id"] == str(USER_ID)


async def test_get_updates_sends_offset_and_timeout(fake_bot_api: FakeBotAPI) -> None:
    fake_bot_api.on("getUpdates", [{"update_id": 1, "message": msg()}])
    api = TelegramAPI("t", base_url=fake_bot_api.base_url, min_interval=0)
    try:
        updates = await api.get_updates(99, timeout=30)
    finally:
        await api.close()
    assert len(updates) == 1
    body = fake_bot_api.method_calls("getUpdates")[0]["body"]
    assert body["offset"] == 99
    assert body["timeout"] == 30
    assert body["allowed_updates"] == ["message"]


async def test_get_updates_null_result_returns_empty(fake_bot_api: FakeBotAPI) -> None:
    fake_bot_api.on("getUpdates", (200, {"ok": True, "result": None}))
    api = TelegramAPI("t", base_url=fake_bot_api.base_url, min_interval=0)
    try:
        assert await api.get_updates(0, timeout=1) == []
    finally:
        await api.close()


async def test_api_rejects_empty_token() -> None:
    with pytest.raises(ValueError):
        TelegramAPI("")


async def test_base_url_trailing_slash_stripped(fake_bot_api: FakeBotAPI) -> None:
    fake_bot_api.on("getMe", {"id": 1, "is_bot": True, "username": "b"})
    api = TelegramAPI("t", base_url=fake_bot_api.base_url + "/", min_interval=0)
    try:
        await api.get_me()
    finally:
        await api.close()
    assert len(fake_bot_api.method_calls("getMe")) == 1


async def test_token_not_leaked_in_error(fake_bot_api: FakeBotAPI) -> None:
    """异常信息里不能出现 token。"""
    fake_bot_api.on("getMe", (401, {"ok": False, "error_code": 401, "description": "Unauthorized"}))
    api = TelegramAPI("SECRET-TOKEN-123", base_url=fake_bot_api.base_url, min_interval=0)
    try:
        with pytest.raises(TelegramAPIError) as exc_info:
            await api.get_me()
    finally:
        await api.close()
    assert "SECRET-TOKEN-123" not in str(exc_info.value)


# --------------------------------------------------------------------------- #
# 10. adapter.py —— 假 API 桩
# --------------------------------------------------------------------------- #

ME_PAYLOAD = {
    "id": int(BOT_ID),
    "is_bot": True,
    "username": BOT_USERNAME,
    "first_name": "MyBot",
}


class StubAPI:
    """假的 TelegramAPI：记录调用，按队列吐 update。"""

    def __init__(self) -> None:
        self.get_me_calls = 0
        self.get_updates_calls: list[tuple[int, int]] = []
        self.sent: list[dict[str, Any]] = []
        self.webhook_deleted = 0
        self.webhook_set: list[tuple[str, str]] = []
        self.closed = 0
        self.me: dict[str, Any] = dict(ME_PAYLOAD)
        self.batches: list[list[dict[str, Any]]] = []
        self.get_updates_error: Exception | None = None
        self.error_times = 0
        self.send_error: Exception | None = None
        self._gate = asyncio.Event()

    async def get_me(self) -> dict[str, Any]:
        self.get_me_calls += 1
        return dict(self.me)

    async def delete_webhook(self, *, drop_pending_updates: bool = False) -> bool:
        self.webhook_deleted += 1
        return True

    async def set_webhook(self, url: str, *, secret_token: str = "", **kw: Any) -> bool:
        self.webhook_set.append((url, secret_token))
        return True

    async def get_updates(self, offset: int = 0, *, timeout: int = 30, **kw: Any) -> list[dict[str, Any]]:
        self.get_updates_calls.append((offset, timeout))
        if self.get_updates_error is not None and self.error_times > 0:
            self.error_times -= 1
            raise self.get_updates_error
        if self.batches:
            return self.batches.pop(0)
        # 没有更多数据：模拟长轮询挂住，等 stop() 的 cancel。
        self._gate.clear()
        await self._gate.wait()
        return []

    async def send_message(
        self,
        chat_id: Any,
        text: str,
        *,
        reply_to: Any = None,
        thread_id: Any = None,
        **kw: Any,
    ) -> dict[str, Any]:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(
            {"chat_id": chat_id, "text": text, "reply_to": reply_to, "thread_id": thread_id}
        )
        return {"message_id": 1}

    async def close(self) -> None:
        self.closed += 1


class StubAdapter(TelegramAdapter):
    """用 StubAPI 替换真 API 的测试子类。"""

    # ``__init_subclass__`` 会读 cls.__dict__，所以要重新声明。
    name = "telegram"
    version = "1.0.0"

    def __init__(self) -> None:
        super().__init__()
        self.api = StubAPI()

    def _make_api(self, token: str, base_url: str, sleep: Any = None) -> Any:
        return self.api


def make_ctx(config: dict[str, Any], emitted: list[IncomingMessage]) -> PluginContext:
    async def _emit(m: IncomingMessage) -> None:
        emitted.append(m)

    return PluginContext(
        config=config,
        logger=make_plugin_logger("telegram"),
        emit=_emit,
        plugin_name="telegram",
    )


BASE_CONFIG: dict[str, Any] = {
    "bot_token": "123:abc",
    "mode": MODE_POLLING,
    "base_url": "https://api.telegram.org",
    "poll_timeout": 30,
    "command_prefix": "/",
}


async def test_start_calls_get_me_and_starts_polling() -> None:
    adapter = StubAdapter()
    emitted: list[IncomingMessage] = []
    adapter.attach(make_ctx(dict(BASE_CONFIG), emitted))
    adapter.api.batches = [[upd(msg(text="你好"))]]

    await adapter.start()
    try:
        assert adapter.api.get_me_calls == 1
        assert adapter._bot_id == BOT_ID
        assert adapter._bot_username == BOT_USERNAME
        assert adapter._poll_task is not None
        # 等一轮轮询跑完
        for _ in range(50):
            if emitted:
                break
            await asyncio.sleep(0.01)
    finally:
        await adapter.stop()

    assert len(emitted) == 1
    assert emitted[0].text == "你好"
    assert emitted[0].platform == "telegram"


async def test_start_deletes_leftover_webhook_in_polling_mode() -> None:
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    await adapter.start()
    try:
        assert adapter.api.webhook_deleted == 1
    finally:
        await adapter.stop()


async def test_offset_advances_across_updates() -> None:
    adapter = StubAdapter()
    emitted: list[IncomingMessage] = []
    adapter.attach(make_ctx(dict(BASE_CONFIG), emitted))
    adapter.api.batches = [
        [upd(msg(text="a"), update_id=10), upd(msg(text="b"), update_id=11)],
        [upd(msg(text="c"), update_id=12)],
    ]

    await adapter.start()
    try:
        for _ in range(100):
            if len(emitted) >= 3:
                break
            await asyncio.sleep(0.01)
    finally:
        await adapter.stop()

    assert [m.text for m in emitted] == ["a", "b", "c"]
    # 第一次 offset=0；处理完 10/11 后下一轮应该带 12
    offsets = [c[0] for c in adapter.api.get_updates_calls]
    assert offsets[0] == 0
    assert 12 in offsets


async def test_offset_advances_even_if_emit_raises() -> None:
    """某条 update 处理失败也要推进 offset，否则会无限重复处理。"""
    adapter = StubAdapter()
    calls: list[str] = []

    async def boom(m: IncomingMessage) -> None:
        calls.append(m.text)
        raise RuntimeError("模拟下游炸了")

    adapter.attach(
        PluginContext(
            config=dict(BASE_CONFIG),
            logger=make_plugin_logger("telegram"),
            emit=boom,
            plugin_name="telegram",
        )
    )
    adapter.api.batches = [[upd(msg(text="x"), update_id=50)]]

    await adapter.start()
    try:
        for _ in range(50):
            if calls:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
    finally:
        await adapter.stop()

    assert calls == ["x"]
    assert adapter._offset == 51


async def test_poll_loop_survives_errors() -> None:
    """轮询抛异常不能退出循环。"""
    adapter = StubAdapter()
    emitted: list[IncomingMessage] = []
    adapter.attach(make_ctx({**BASE_CONFIG, "poll_timeout": 0}, emitted))
    adapter.api.get_updates_error = TelegramAPIError("boom", method="getUpdates")
    adapter.api.error_times = 2
    adapter.api.batches = [[upd(msg(text="after-error"))]]

    await adapter.start()
    try:
        for _ in range(300):
            if emitted:
                break
            await asyncio.sleep(0.02)
        running = adapter._poll_task is not None and not adapter._poll_task.done()
    finally:
        await adapter.stop()

    # 循环没死，最终拿到了消息
    assert emitted
    assert emitted[0].text == "after-error"


async def test_start_requires_token() -> None:
    adapter = StubAdapter()
    adapter.attach(make_ctx({"bot_token": ""}, []))
    with pytest.raises(RuntimeError, match="bot_token"):
        await adapter.start()


async def test_start_rejects_non_bot_account() -> None:
    adapter = StubAdapter()
    adapter.api.me = {"id": 1, "is_bot": False, "username": "human"}
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    with pytest.raises(RuntimeError, match="不是 bot"):
        await adapter.start()


async def test_start_rejects_bad_mode() -> None:
    adapter = StubAdapter()
    adapter.attach(make_ctx({**BASE_CONFIG, "mode": "carrier_pigeon"}, []))
    with pytest.raises(RuntimeError, match="mode"):
        await adapter.start()


async def test_start_idempotent() -> None:
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    await adapter.start()
    try:
        await adapter.start()
        assert adapter.api.get_me_calls == 1
    finally:
        await adapter.stop()


async def test_send_parses_topic_channel_id() -> None:
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    await adapter.start()
    try:
        await adapter.send(
            OutgoingMessage(channel_id=f"{GROUP_ID}:7", text="话题回复", is_group=True)
        )
    finally:
        await adapter.stop()

    assert adapter.api.sent == [
        {"chat_id": str(GROUP_ID), "text": "话题回复", "reply_to": None, "thread_id": 7}
    ]


async def test_send_without_topic_has_no_thread() -> None:
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    await adapter.start()
    try:
        await adapter.send(
            OutgoingMessage(
                channel_id=str(GROUP_ID), text="普通", is_group=True, reply_to_id="88"
            )
        )
    finally:
        await adapter.stop()

    sent = adapter.api.sent[0]
    assert sent["chat_id"] == str(GROUP_ID)
    assert sent["thread_id"] is None
    assert sent["reply_to"] == "88"


async def test_send_private_positive_id() -> None:
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    await adapter.start()
    try:
        await adapter.send(OutgoingMessage(channel_id=str(USER_ID), text="私聊"))
    finally:
        await adapter.stop()
    assert adapter.api.sent[0]["chat_id"] == str(USER_ID)


async def test_send_before_start_raises() -> None:
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    with pytest.raises(RuntimeError):
        await adapter.send(OutgoingMessage(channel_id=str(GROUP_ID), text="x", is_group=True))


async def test_send_failure_propagates() -> None:
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    await adapter.start()
    adapter.api.send_error = TelegramAPIError("nope", method="sendMessage")
    try:
        with pytest.raises(TelegramAPIError):
            await adapter.send(
                OutgoingMessage(channel_id=str(GROUP_ID), text="x", is_group=True)
            )
    finally:
        await adapter.stop()


async def test_send_invalid_channel_id_raises() -> None:
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    await adapter.start()
    try:
        with pytest.raises(ValueError):
            await adapter.send(OutgoingMessage(channel_id="   ", text="x"))
    finally:
        await adapter.stop()


async def test_stop_is_idempotent_and_task_really_stops() -> None:
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    await adapter.start()
    task = adapter._poll_task
    assert task is not None

    await adapter.stop()
    assert task.done()
    await adapter.stop()
    await adapter.stop()
    assert adapter.api.closed >= 1
    assert adapter._poll_task is None
    assert adapter._api is None


async def test_stop_without_start_is_safe() -> None:
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    await adapter.stop()


async def test_stop_keeps_offset() -> None:
    """``stop()`` 不重置 offset：它是「已确认到下一条」的游标。

    重置成 0 会让同一实例重新 start 时把 Telegram 侧未确认的 update
    再收一遍（用户看到重复回复）。跨进程重启无法保留，那是另一件事。
    """
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    await adapter.start()
    adapter._offset = 500
    await adapter.stop()
    assert adapter._offset == 500


async def test_409_triggers_delete_webhook() -> None:
    adapter = StubAdapter()
    emitted: list[IncomingMessage] = []
    adapter.attach(make_ctx({**BASE_CONFIG, "poll_timeout": 0}, emitted))
    adapter.api.get_updates_error = TelegramAPIError(
        "Conflict: can't use getUpdates method while webhook is active",
        error_code=409,
        method="getUpdates",
    )
    adapter.api.error_times = 1
    adapter.api.batches = [[upd(msg(text="after-409"))]]

    await adapter.start()
    deleted_before = adapter.api.webhook_deleted
    try:
        for _ in range(300):
            if emitted:
                break
            await asyncio.sleep(0.02)
    finally:
        await adapter.stop()

    # start() 删一次 + 409 之后又删一次
    assert adapter.api.webhook_deleted >= deleted_before + 1
    assert emitted


async def test_webhook_mode_starts_server_and_sets_webhook() -> None:
    """webhook 模式：真的起 aiohttp 服务，真的 POST 一条 update 进来。"""
    adapter = StubAdapter()
    emitted: list[IncomingMessage] = []
    cfg = {
        **BASE_CONFIG,
        "mode": MODE_WEBHOOK,
        "webhook_bind": "127.0.0.1",
        # webhook_port=0：交给内核分配。
        # 不要「先探一个空闲端口、关掉、再让 adapter 去绑」——中间那段窗口里
        # 端口可能被别的进程（并行跑的另一个 pytest、本机 NapCat）抢走，
        # 症状是「单独跑绿、一起跑红」。真实端口从绑好的 site 里读回来。
        "webhook_port": 0,
        "webhook_path": "/tg/hook",
        "webhook_secret": "s3cret",
        "webhook_url": "https://example.test/tg/hook",
    }
    adapter.attach(make_ctx(cfg, emitted))
    await adapter.start()
    try:
        # 用实际绑定的端口，而不是假设等于配置值。
        port = adapter._webhook_port
        assert port > 0

        assert adapter.api.webhook_set == [("https://example.test/tg/hook", "s3cret")]
        assert adapter._poll_task is None

        import aiohttp

        async with aiohttp.ClientSession() as session:
            # 错误的 secret → 403
            async with session.post(
                f"http://127.0.0.1:{port}/tg/hook", json=upd(msg(text="坏"))
            ) as resp:
                assert resp.status == 403
            # 正确的 secret → 200 且 emit
            async with session.post(
                f"http://127.0.0.1:{port}/tg/hook",
                json=upd(msg(text="好")),
                headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"},
            ) as resp:
                assert resp.status == 200
            # 健康检查
            async with session.get(f"http://127.0.0.1:{port}/tg/hook") as resp:
                assert resp.status == 200
    finally:
        await adapter.stop()

    assert [m.text for m in emitted] == ["好"]


async def test_webhook_mode_without_public_url_warns() -> None:
    adapter = StubAdapter()
    adapter.attach(
        make_ctx(
            {
                **BASE_CONFIG,
                "mode": MODE_WEBHOOK,
                "webhook_bind": "127.0.0.1",
                # port=0：内核分配。这条用例只关心「没配 webhook_url 就不
                # setWebhook」，不需要一个可预测的端口，更不该为此占固定端口。
                "webhook_port": 0,
                "webhook_url": "",
            },
            [],
        )
    )
    await adapter.start()
    try:
        # 没配公网 URL 就不该自动 setWebhook
        assert adapter.api.webhook_set == []
    finally:
        await adapter.stop()


async def test_webhook_port_zero_means_ephemeral_not_default() -> None:
    """``webhook_port = 0`` 必须真的走内核分配，不能被改写成默认 8891。

    这是回归测试：旧实现写的是 ``int(cfg.get("webhook_port", 8891) or 8891)``。
    ``0`` 是假值，于是配置的 0 被 ``or`` 悄悄换成 8891 —— 结果「用 port=0
    避开端口冲突」的调用方实际上仍然去抢固定端口，而且没有任何报错提示。
    """
    adapter = StubAdapter()
    adapter.attach(
        make_ctx(
            {
                **BASE_CONFIG,
                "mode": MODE_WEBHOOK,
                "webhook_bind": "127.0.0.1",
                "webhook_port": 0,
                "webhook_url": "",
            },
            [],
        )
    )
    await adapter.start()
    try:
        assert adapter._webhook_port > 0, "应该报出内核分配的真实端口"
        assert adapter._webhook_port != 8891, "0 被改写成默认端口了"
    finally:
        await adapter.stop()


async def test_webhook_port_unset_falls_back_to_default() -> None:
    """真的没配 ``webhook_port`` 时才用默认 8891。

    只测解析函数，**不真的 bind 8891**：那会把这条用例变成「必须独占一个
    固定端口才能过」，正是本次要消灭的「单独跑绿、一起跑红」。
    """
    from jarvis_adapter.builtin.telegram.adapter import (
        DEFAULT_WEBHOOK_PORT,
        _resolve_webhook_port,
    )

    assert _resolve_webhook_port(None) == DEFAULT_WEBHOOK_PORT
    assert _resolve_webhook_port("") == DEFAULT_WEBHOOK_PORT
    # 0 必须原样保留，不能被当成「假值」换成默认端口
    assert _resolve_webhook_port(0) == 0
    assert _resolve_webhook_port("0") == 0
    # 正常值照旧
    assert _resolve_webhook_port(9100) == 9100
    assert _resolve_webhook_port("9100") == 9100


async def test_webhook_port_conflict_raises() -> None:
    """端口被占：start() 里确定性失败，不留下半启动状态。"""
    import socket

    holder = socket.socket()
    try:
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        port = holder.getsockname()[1]

        adapter = StubAdapter()
        adapter.attach(
            make_ctx(
                {
                    **BASE_CONFIG,
                    "mode": MODE_WEBHOOK,
                    "webhook_bind": "127.0.0.1",
                    "webhook_port": port,
                },
                [],
            )
        )
        with pytest.raises(RuntimeError, match="监听"):
            await adapter.start()
        assert adapter._started is False
        await adapter.stop()
    finally:
        holder.close()


# --------------------------------------------------------------------------- #
# 11. 清单与框架发现
# --------------------------------------------------------------------------- #


def test_manifest_matches_class() -> None:
    from pathlib import Path

    plugin_dir = (
        Path(__file__).resolve().parent.parent
        / "jarvis_adapter"
        / "builtin"
        / "telegram"
    )
    manifest = read_manifest(plugin_dir)

    assert manifest.name == "telegram"
    assert manifest.entry_module == "adapter"
    assert manifest.entry_attr == "TelegramAdapter"
    assert manifest.name == TelegramAdapter.name
    assert manifest.version == TelegramAdapter.version
    assert "bot_token" in manifest.schema
    assert manifest.schema["bot_token"]["required"] is True
    assert manifest.schema["bot_token"]["secret"] is True
    assert manifest.schema["mode"]["default"] == "polling"
    assert manifest.schema["base_url"]["default"] == "https://api.telegram.org"
    assert manifest.schema["poll_timeout"]["default"] == 30
    assert manifest.schema["webhook_port"]["default"] == 8891


def test_framework_can_discover_builtin_telegram() -> None:
    from jarvis_adapter.plugin import AdapterPlugin

    manager = PluginManager(include_entry_points=False)
    infos = manager.discover()

    names = [i.name for i in infos]
    assert "telegram" in names

    info = next(i for i in infos if i.name == "telegram")
    assert info.source == "builtin"
    assert issubclass(info.cls, AdapterPlugin)
    assert info.cls.name == "telegram"
    assert not getattr(info.cls, "__abstractmethods__", None)


def test_framework_loads_with_defaults() -> None:
    manager = PluginManager(include_entry_points=False)
    manager.discover()
    plugin = manager.load("telegram", {"bot_token": "t"})
    assert plugin.ctx.config["bot_token"] == "t"
    assert plugin.ctx.config["mode"] == "polling"
    assert plugin.ctx.config["base_url"] == "https://api.telegram.org"
    assert plugin.ctx.config["poll_timeout"] == 30
    assert plugin.ctx.config["webhook_port"] == 8891


def test_framework_rejects_missing_token() -> None:
    from jarvis_adapter.errors import ConfigError

    manager = PluginManager(include_entry_points=False)
    manager.discover()
    with pytest.raises(ConfigError):
        manager.load("telegram", {})


# --------------------------------------------------------------------------- #
# 12. QQ 插件未被改动（回归保险）
# --------------------------------------------------------------------------- #


def test_qq_plugin_still_discoverable() -> None:
    """加 telegram 不能影响 qq 的发现（builtin 目录是共享的）。"""
    manager = PluginManager(include_entry_points=False)
    infos = manager.discover()
    names = {i.name for i in infos}
    assert {"qq", "telegram"} <= names
