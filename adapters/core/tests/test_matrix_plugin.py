"""Matrix 插件（``jarvis_adapter/builtin/matrix/``）测试。

四层，全部 **mock，不需要真 homeserver**：

1. ``convert.py``：纯函数，只喂 dict。覆盖事件类型过滤 / 自己发的 / 私聊判定 /
   两种 @ 写法 / 指令前缀 / 媒体占位符 / reply 与 thread / 时间戳 / 去重窗口。
2. ``api.py``：用 **真实 aiohttp** 起本地假 Matrix homeserver（真跑 HTTP 往返），
   验证 ``since`` / ``timeout`` 参数、房间 id 的 URL 编码、PUT 方法、
   401/403/429 处理、txnId 唯一性。
3. ``adapter.py``：替换 ``_make_api``，验证**初始同步不处理事件**、
   后续用 ``next_batch`` 作游标、跨 sync 去重、stop 幂等。
4. 插件清单：``plugin.toml`` 与类属性一致，框架能发现并加载。

为什么第 1 层和第 3 层要分开：``convert`` 的语义正确性与「游标怎么推进」
是两件独立的事。混在一个用例里，失败时看不出是「转换写错了」还是
「游标没更新」——而这两种 bug 的修法完全不同。
"""

from __future__ import annotations

import asyncio
from typing import Any, Mapping

import pytest

from jarvis_adapter.context import PluginContext, make_plugin_logger
from jarvis_adapter.manager import PluginManager, read_manifest
from jarvis_adapter.message import IncomingMessage, OutgoingMessage

from jarvis_adapter.builtin.matrix import convert as conv
from jarvis_adapter.builtin.matrix.adapter import MatrixAdapter
from jarvis_adapter.builtin.matrix.api import (
    CLIENT_API_PREFIX,
    MatrixAPI,
    MatrixAPIError,
    MatrixAuthError,
    MatrixForbiddenError,
    TxnIdGenerator,
    encode_path_segment,
    room_send_path,
)
from jarvis_adapter.builtin.matrix.convert import (
    RecentEventIds,
    collect_direct_rooms,
    collect_member_names,
    extract_reply_to,
    iter_timeline_events,
    mentions_me,
    message_to_incoming,
    parse_allow_rooms,
    render_content,
)

SELF_ID = "@jarvis:matrix.org"
USER_ID = "@alice:matrix.org"
OTHER_USER = "@bob:matrix.org"
ROOM_ID = "!abcdef:matrix.org"
DM_ROOM = "!dmroom:matrix.org"
ACCESS_TOKEN = "PLACEHOLDER"


# --------------------------------------------------------------------------- #
# 事件构造器
# --------------------------------------------------------------------------- #


def msg_event(
    body: str = "你好",
    *,
    sender: str = USER_ID,
    event_id: str = "$evt1",
    room_id: str = ROOM_ID,
    msgtype: str = "m.text",
    ts: int = 1796464800000,
    relates: Mapping[str, Any] | None = None,
    mentions: list[str] | None = None,
    content_extra: Mapping[str, Any] | None = None,
    event_type: str = "m.room.message",
) -> dict[str, Any]:
    """造一条 ``m.room.message`` 时间线事件。默认是房间里的普通文本消息。"""
    content: dict[str, Any] = {"msgtype": msgtype, "body": body}
    if relates is not None:
        content["m.relates_to"] = dict(relates)
    if mentions is not None:
        content["m.mentions"] = {"user_ids": list(mentions)}
    if content_extra:
        content.update(content_extra)
    event: dict[str, Any] = {
        "type": event_type,
        "event_id": event_id,
        "sender": sender,
        "origin_server_ts": ts,
        "room_id": room_id,
        "content": content,
    }
    return event


def sync_payload(
    events: list[Mapping[str, Any]],
    *,
    next_batch: str = "s1",
    room_id: str = ROOM_ID,
    direct: list[str] | None = None,
    state: list[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """造一个 ``/sync`` 响应。

    ``events`` 进 ``rooms.join.<room_id>.timeline.events``——**这正是真实
    结构**，消息不在顶层数组里。测试里如果图省事把事件放顶层，
    ``iter_timeline_events`` 的路径就永远测不到。
    """
    payload: dict[str, Any] = {
        "next_batch": next_batch,
        "rooms": {
            "join": {
                room_id: {
                    "timeline": {"events": list(events), "limited": False},
                    "state": {"events": list(state or [])},
                }
            }
        },
    }
    if direct is not None:
        payload["account_data"] = {
            "events": [
                {"type": "m.direct", "content": {USER_ID: list(direct)}},
            ]
        }
    return payload


def convert(
    event: Mapping[str, Any],
    *,
    self_id: str = SELF_ID,
    prefix: str = "!",
    allow: Any = None,
    direct: Any = None,
    names: Mapping[str, str] | None = None,
    room_id: str = "",
) -> IncomingMessage | None:
    return message_to_incoming(
        event,
        room_id=room_id,
        self_user_id=self_id,
        command_prefix=prefix,
        allow_room_ids=parse_allow_rooms(allow),
        direct_rooms=frozenset(direct or ()),
        member_names=names,
    )


# =========================================================================== #
# 1. 事件类型过滤
# =========================================================================== #


def test_text_message_converts() -> None:
    """1. 普通 ``m.text`` → IncomingMessage，字段齐全。"""
    msg = convert(msg_event("你好"))
    assert msg is not None
    assert msg.platform == "matrix"
    assert msg.channel_id == ROOM_ID
    assert msg.user_id == USER_ID
    assert msg.text == "你好"
    assert msg.message_id == "$evt1"
    assert msg.timestamp_ms == 1796464800000


@pytest.mark.parametrize(
    "event_type",
    [
        "m.room.member",
        "m.reaction",
        "m.room.encrypted",
        "m.typing",
        "m.room.name",
        "m.room.power_levels",
        "m.receipt",
        "m.call.invite",
        "com.example.custom",
    ],
)
def test_non_message_event_is_dropped(event_type: str) -> None:
    """2. 只有 ``m.room.message`` 产消息。

    漏这一条，成员加入、reaction、已读回执都会触发模型一轮空回答。
    加密事件（``m.room.encrypted``）也在这里被挡掉——本插件不解密。
    """
    event = msg_event("x", event_type=event_type)
    assert convert(event) is None


def test_self_message_is_dropped() -> None:
    """3. 自己发的 → None（防自问自答；联邦/重连时服务端会把自己的消息推回来）。"""
    assert convert(msg_event("我自己说的", sender=SELF_ID)) is None


def test_missing_sender_is_dropped() -> None:
    event = msg_event("hi")
    event.pop("sender")
    assert convert(event) is None


def test_missing_room_id_is_dropped() -> None:
    event = msg_event("hi")
    event.pop("room_id")
    assert convert(event) is None


def test_room_id_falls_back_to_container_key() -> None:
    """4. 事件体里没有 ``room_id`` 时用外层容器键。

    联邦转发的某些实现会漏填事件体的 room_id，但 ``rooms.join`` 的键一定在。
    """
    event = msg_event("hi")
    event.pop("room_id")
    msg = convert(event, room_id=ROOM_ID)
    assert msg is not None
    assert msg.channel_id == ROOM_ID


def test_empty_body_is_dropped() -> None:
    assert convert(msg_event("")) is None
    assert convert(msg_event("   \n  ")) is None


def test_allow_room_ids_filters() -> None:
    assert convert(msg_event("hi"), allow="") is not None
    assert convert(msg_event("hi"), allow=ROOM_ID) is not None
    assert convert(msg_event("hi"), allow=DM_ROOM) is None
    assert convert(msg_event("hi"), allow=f"{DM_ROOM}, {ROOM_ID}") is not None


# =========================================================================== #
# 2. 群 / 私聊
# =========================================================================== #


def test_room_not_in_direct_is_group() -> None:
    """5. 不在 ``m.direct`` 里的房间 → is_group=True。"""
    msg = convert(msg_event("大家好"))
    assert msg is not None
    assert msg.is_group is True


def test_direct_room_is_private() -> None:
    """6. ``m.direct`` 里登记过的房间 → is_group=False。

    Matrix 的私聊也是房间，服务端不会在消息上标「这是私聊」，
    只能靠账户数据判定。
    """
    msg = convert(msg_event("在吗"), direct=[ROOM_ID])
    assert msg is not None
    assert msg.is_group is False


def test_collect_direct_rooms_shape() -> None:
    payload = sync_payload([], direct=[DM_ROOM])
    assert collect_direct_rooms(payload) == frozenset({DM_ROOM})


def test_collect_direct_rooms_empty_without_account_data() -> None:
    assert collect_direct_rooms({"next_batch": "s1"}) == frozenset()


def test_collect_direct_rooms_ignores_bad_shapes() -> None:
    payload = {
        "account_data": {
            "events": [
                {"type": "m.direct", "content": "不是映射"},
                {"type": "m.direct", "content": {USER_ID: "不是列表"}},
                {"type": "m.direct", "content": {USER_ID: [DM_ROOM, 123, ""]}},
                {"type": "other", "content": {USER_ID: ["!nope:x"]}},
            ]
        }
    }
    # 123 会被 id_str 收敛成 "123"（假数据容忍），空串被丢掉，"!nope:x" 不来自 m.direct
    assert collect_direct_rooms(payload) == frozenset({DM_ROOM, "123"})


# =========================================================================== #
# 3. mentions_me
# =========================================================================== #


def test_mention_via_m_mentions() -> None:
    """7. ``content["m.mentions"]["user_ids"]`` 含自己 → mentions_me。"""
    msg = convert(msg_event("hi", mentions=[SELF_ID]))
    assert msg is not None
    assert msg.mentions_me is True


def test_mention_via_full_mxid_in_body() -> None:
    """8. 正文里出现完整 mxid（老客户端只能这么 @）。"""
    msg = convert(msg_event(f"{SELF_ID} 你好"))
    assert msg is not None
    assert msg.mentions_me is True


def test_mention_via_localpart_in_body() -> None:
    """9. 正文里出现 ``@jarvis``（不带 server 的简写）。"""
    msg = convert(msg_event("@jarvis 在吗"))
    assert msg is not None
    assert msg.mentions_me is True


def test_mention_other_user_is_not_me() -> None:
    msg = convert(msg_event(f"{OTHER_USER} 你看这个"))
    assert msg is not None
    assert msg.mentions_me is False


def test_mentions_me_false_when_self_unknown() -> None:
    """self_user_id 未知时恒 False（不猜）。"""
    event = msg_event("@jarvis 在吗", mentions=[SELF_ID])
    assert mentions_me(event["content"], "@jarvis 在吗", "") is False


def test_short_localpart_does_not_trigger() -> None:
    """10. localpart 少于 3 字符时不启用简写匹配。

    否则 ``@a:server`` 会把所有含 ``@a`` 的消息都判成点名。
    """
    assert mentions_me({}, "@a 你好", "@a:matrix.org") is False


def test_localpart_does_not_match_longer_name() -> None:
    """``@jarvis2`` 不该被 ``@jarvis`` 命中（右侧边界）。"""
    assert mentions_me({}, "@jarvis2 你好", SELF_ID) is False


# =========================================================================== #
# 4. is_command / 正文渲染
# =========================================================================== #


def test_bang_prefix_is_command() -> None:
    """11. ``!cmd`` → is_command，且**不剥前缀**（命令名对模型有意义）。"""
    msg = convert(msg_event("!help"))
    assert msg is not None
    assert msg.is_command is True
    assert msg.text == "!help"


def test_slash_prefix_is_not_command_by_default() -> None:
    msg = convert(msg_event("/help"))
    assert msg is not None
    assert msg.is_command is False


def test_command_prefix_with_leading_space() -> None:
    msg = convert(msg_event("   !ping"))
    assert msg is not None
    assert msg.is_command is True


def test_empty_prefix_disables_command_detection() -> None:
    msg = convert(msg_event("!help"), prefix="")
    assert msg is not None
    assert msg.is_command is False


def test_emote_gets_star_prefix() -> None:
    """12. ``m.emote``（``/me 笑了``）加 ``* `` 前缀，否则看不出是动作。"""
    msg = convert(msg_event("笑了", msgtype="m.emote"))
    assert msg is not None
    assert msg.text == "* 笑了"


def test_image_msgtype_placeholder() -> None:
    """13. ``m.image`` → ``[图片] 文件名``，不下载字节。"""
    event = msg_event(
        "photo.jpg",
        msgtype="m.image",
        content_extra={"url": "mxc://matrix.org/abc", "filename": "photo.jpg"},
    )
    msg = convert(event)
    assert msg is not None
    assert msg.text == "[图片] photo.jpg"


def test_file_msgtype_uses_filename() -> None:
    event = msg_event(
        "报告.pdf",
        msgtype="m.file",
        content_extra={"url": "mxc://matrix.org/def", "filename": "报告.pdf"},
    )
    msg = convert(event)
    assert msg is not None
    assert msg.text == "[文件: 报告.pdf]"


def test_audio_and_video_placeholders() -> None:
    audio = convert(msg_event("voice.ogg", msgtype="m.audio"))
    video = convert(msg_event("clip.mp4", msgtype="m.video"))
    assert audio is not None and audio.text == "[语音] voice.ogg"
    assert video is not None and video.text == "[视频] clip.mp4"


def test_location_msgtype() -> None:
    event = msg_event("", msgtype="m.location", content_extra={"geo_uri": "geo:1,2"})
    msg = convert(event)
    assert msg is not None
    assert msg.text == "[位置: geo:1,2]"


def test_markdown_is_preserved() -> None:
    msg = convert(msg_event("**粗体** 和 `代码`"))
    assert msg is not None
    assert msg.text == "**粗体** 和 `代码`"


def test_render_content_handles_non_mapping() -> None:
    assert render_content("不是映射") == ""
    assert render_content({"msgtype": "m.text", "body": None}) == ""


# =========================================================================== #
# 5. reply / thread
# =========================================================================== #


def test_reply_sets_reply_to_id() -> None:
    """14. ``m.in_reply_to`` → reply_to_id，正文不含 event_id。"""
    event = msg_event("你说啥", relates={"m.in_reply_to": {"event_id": "$orig"}})
    msg = convert(event)
    assert msg is not None
    assert msg.reply_to_id == "$orig"
    assert "$orig" not in msg.text


def test_thread_root_is_used_as_reply_to() -> None:
    """15. 线程消息退回线程根（``rel_type == m.thread``）。"""
    event = msg_event("线程里", relates={"rel_type": "m.thread", "event_id": "$root"})
    msg = convert(event)
    assert msg is not None
    assert msg.reply_to_id == "$root"


def test_in_reply_to_wins_over_thread() -> None:
    event = msg_event(
        "x",
        relates={
            "rel_type": "m.thread",
            "event_id": "$root",
            "m.in_reply_to": {"event_id": "$specific"},
        },
    )
    assert extract_reply_to(event["content"]) == "$specific"


def test_no_relates_means_no_reply() -> None:
    assert extract_reply_to({}) == ""
    assert extract_reply_to({"m.relates_to": "不是映射"}) == ""


# =========================================================================== #
# 6. 成员名 / 时间戳 / 工具函数
# =========================================================================== #


def test_member_name_from_state_events() -> None:
    """16. 显示名来自 ``m.room.member`` 的 ``displayname``。"""
    state = [
        {
            "type": "m.room.member",
            "state_key": USER_ID,
            "sender": USER_ID,
            "content": {"membership": "join", "displayname": "爱丽丝"},
        }
    ]
    payload = sync_payload([], state=state)
    names = collect_member_names(payload)
    assert names == {USER_ID: "爱丽丝"}

    msg = convert(msg_event("hi"), names=names)
    assert msg is not None
    assert msg.user_name == "爱丽丝"


def test_member_name_falls_back_to_mxid() -> None:
    """拿不到 displayname 时回落 mxid（保证非空）。"""
    msg = convert(msg_event("hi"))
    assert msg is not None
    assert msg.user_name == USER_ID


def test_member_name_ignores_left_members() -> None:
    """``membership=leave`` 的 displayname 是历史残留，不该用。"""
    state = [
        {
            "type": "m.room.member",
            "state_key": USER_ID,
            "content": {"membership": "leave", "displayname": "旧名字"},
        }
    ]
    assert collect_member_names(sync_payload([], state=state)) == {}


def test_member_names_from_timeline_too() -> None:
    """成员事件也可能出现在 timeline（新成员加入）。"""
    timeline = [
        {
            "type": "m.room.member",
            "state_key": OTHER_USER,
            "content": {"membership": "join", "displayname": "鲍勃"},
        }
    ]
    assert collect_member_names(sync_payload(timeline)) == {OTHER_USER: "鲍勃"}


def test_timestamp_is_already_ms() -> None:
    """17. ``origin_server_ts`` 本来就是毫秒，不做 ISO 解析。"""
    msg = convert(msg_event("hi", ts=1796464800123))
    assert msg is not None
    assert msg.timestamp_ms == 1796464800123


@pytest.mark.parametrize("bad", [None, "不是数字", True, -5, 1.5])
def test_bad_timestamp_becomes_zero_or_int(bad: Any) -> None:
    msg = convert(msg_event("hi", ts=bad))
    assert msg is not None
    # 1.5 → 1（截断）；其余非法值 → 0
    assert msg.timestamp_ms in (0, 1)


def test_message_id_and_raw_preserved() -> None:
    event = msg_event("hi", event_id="$abc")
    msg = convert(event)
    assert msg is not None
    assert msg.message_id == "$abc"
    assert msg.raw is event


def test_role_handle_is_bot_defaults() -> None:
    """18. 第一版不解析 power_levels / 不区分 bot，两个字段保持默认值。"""
    msg = convert(msg_event("hi"))
    assert msg is not None
    assert msg.role.value == "unknown"
    assert msg.handle == ""
    assert msg.is_bot is False


def test_parse_allow_rooms_keeps_colon_in_room_id() -> None:
    """19. 房间 id 里的 ``:`` 不能被当成分隔符切掉。"""
    assert parse_allow_rooms("") == frozenset()
    assert parse_allow_rooms(None) == frozenset()
    assert parse_allow_rooms("!a:x,!b:y") == frozenset({"!a:x", "!b:y"})
    assert parse_allow_rooms("!a:x !b:y\n!c:z") == frozenset({"!a:x", "!b:y", "!c:z"})


def test_id_str_normalizes() -> None:
    assert conv.id_str(123) == "123"
    assert conv.id_str(" 123 ") == "123"
    assert conv.id_str(None) == ""
    assert conv.id_str(True) == ""


def test_iter_timeline_events_skips_bad_shapes() -> None:
    """20. 结构畸形的事件被跳过，不抛异常。"""
    payload = {
        "rooms": {
            "join": {
                "!a:x": {"timeline": {"events": [{"type": "m.room.message"}, "字符串"]}},
                "!b:x": {"timeline": "不是映射"},
                "!c:x": {},
            },
            "invite": {"!d:x": {"timeline": {"events": [{"type": "m.room.message"}]}}},
        }
    }
    got = list(iter_timeline_events(payload))
    assert len(got) == 1
    assert got[0][0] == "!a:x"


def test_iter_timeline_events_without_rooms() -> None:
    assert list(iter_timeline_events({"next_batch": "s1"})) == []


# =========================================================================== #
# 7. event_id 去重窗口
# =========================================================================== #


def test_dedupe_first_seen_returns_true() -> None:
    """21. 第一次见到返回 True，第二次返回 False。"""
    dedupe = RecentEventIds(capacity=4)
    assert dedupe.add("$a") is True
    assert dedupe.add("$a") is False
    assert dedupe.add("$b") is True


def test_dedupe_empty_id_returns_false() -> None:
    """空 event_id 无法去重，一律当「不该处理」。"""
    dedupe = RecentEventIds()
    assert dedupe.add("") is False
    assert dedupe.add(None) is False  # type: ignore[arg-type]


def test_dedupe_evicts_oldest() -> None:
    """22. 容量满时淘汰最旧的（LRU），不是整个清空。"""
    dedupe = RecentEventIds(capacity=3)
    for i in range(3):
        assert dedupe.add(f"$e{i}") is True
    assert len(dedupe) == 3
    # 塞第 4 个：$e0 应被淘汰
    assert dedupe.add("$e3") is True
    assert len(dedupe) == 3
    assert "$e0" not in dedupe
    assert "$e3" in dedupe
    # $e0 再出现算「新」的（已经滑出窗口）
    assert dedupe.add("$e0") is True


def test_dedupe_duplicate_refreshes_recency() -> None:
    """重复的 id 会被移到队尾，避免「刚好在淘汰边缘被踢掉又被重投」。"""
    dedupe = RecentEventIds(capacity=3)
    for i in range(3):
        dedupe.add(f"$e{i}")
    assert dedupe.add("$e0") is False  # 刷新 $e0 的新鲜度
    dedupe.add("$e3")  # 该淘汰的是 $e1（最久没被碰过）
    assert "$e0" in dedupe
    assert "$e1" not in dedupe


def test_dedupe_clear() -> None:
    dedupe = RecentEventIds(capacity=2)
    dedupe.add("$a")
    dedupe.clear()
    assert len(dedupe) == 0
    assert dedupe.add("$a") is True


# =========================================================================== #
# 8. api.py 的纯函数部分
# =========================================================================== #


def test_room_id_is_url_encoded() -> None:
    """23. **房间 id 必须 URL-encode**：``!`` 和 ``:`` 都要转义。

    不编码时，某些反向代理会把 ``!abc`` 之后当成 fragment 截断，
    或者直接 400。synapse/dendrite/conduit 都接受编码后的形式。
    """
    path = room_send_path("!abc:matrix.org", "txn1")
    assert path == (
        "/_matrix/client/v3/rooms/%21abc%3Amatrix.org"
        "/send/m.room.message/txn1"
    )
    assert "!" not in path
    assert ":" not in path


def test_encode_path_segment_encodes_slash_and_space() -> None:
    """24. ``/`` 也要编码（否则路径会被拆成两段）；空格用 ``%20`` 不是 ``+``。"""
    assert encode_path_segment("a/b") == "a%2Fb"
    assert encode_path_segment("a b") == "a%20b"
    assert "+" not in encode_path_segment("a b")


def test_room_send_path_uses_client_prefix() -> None:
    assert room_send_path("!r:x", "t").startswith(CLIENT_API_PREFIX + "/rooms/")


def test_txn_ids_are_unique() -> None:
    """25. **txnId 必须唯一**：撞号会让服务端把第二条当重试静默吞掉。"""
    gen = TxnIdGenerator("jarvis")
    ids = [gen.next() for _ in range(500)]
    assert len(set(ids)) == 500
    assert all(i.startswith("jarvis-") for i in ids)
    assert gen.issued == 500


def test_txn_id_generator_default_prefix() -> None:
    gen = TxnIdGenerator("")
    assert gen.next().startswith("jarvis-")


def test_txn_ids_differ_across_instances() -> None:
    """两个生成器实例（模拟进程重启）不该产生相同 id。

    靠时间戳段保证：序号都从 1 开始，但毫秒时间戳不同。
    """
    a = TxnIdGenerator()
    b = TxnIdGenerator()
    first_a = a.next()
    # 等到下一毫秒，避免同毫秒内两次调用拿到相同时间戳（序号又都是 1）
    import time as _time

    deadline = _time.time() + 0.01
    while _time.time() < deadline and int(_time.time() * 1000) == int(
        first_a.split("-")[1]
    ):
        pass
    first_b = b.next()
    assert first_a != first_b


def test_api_rejects_empty_token() -> None:
    with pytest.raises(ValueError):
        MatrixAPI("")


def test_api_rejects_empty_homeserver() -> None:
    with pytest.raises(ValueError):
        MatrixAPI(ACCESS_TOKEN, homeserver="  ")


def test_api_strips_trailing_slash() -> None:
    api = MatrixAPI(ACCESS_TOKEN, homeserver="https://matrix.org/")
    assert api.homeserver == "https://matrix.org"


# =========================================================================== #
# 9. api.py —— 真跑一次 HTTP 往返（本地假 homeserver）
# =========================================================================== #


class FakeHomeserver:
    """本地假 Matrix homeserver。

    只实现四个端点：``/sync``、``/account/whoami``、``/login``、
    ``/rooms/{room}/send/{type}/{txn}``。

    ``script`` 是「第 N 次调用 → 响应」的队列，用来精确构造 429 / 401 序列。
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.script: list[Any] = []
        self._runner: Any = None
        self.base_url = ""

    async def __aenter__(self) -> "FakeHomeserver":
        from aiohttp import web

        app = web.Application()
        app.router.add_get("/_matrix/client/v3/sync", self._sync)
        app.router.add_get("/_matrix/client/v3/account/whoami", self._whoami)
        app.router.add_post("/_matrix/client/v3/login", self._login)
        app.router.add_put(
            "/_matrix/client/v3/rooms/{room}/send/{etype}/{txn}", self._send
        )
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

    def push(self, status: int, payload: Any = None, headers: Any = None) -> None:
        self.script.append((status, payload, headers))

    def _pop(self) -> tuple[int, Any, Any]:
        if self.script:
            return self.script.pop(0)
        return (0, None, None)

    async def _sync(self, request: Any) -> Any:
        from aiohttp import web

        self.calls.append(
            {
                "method": "GET",
                "path": "/sync",
                "query": dict(request.query),
                "auth": request.headers.get("Authorization", ""),
            }
        )
        status, payload, headers = self._pop()
        if status == 0:
            return web.json_response({"next_batch": "s-next", "rooms": {}})
        return web.json_response(payload or {}, status=status, headers=headers or {})

    async def _whoami(self, request: Any) -> Any:
        from aiohttp import web

        self.calls.append(
            {
                "method": "GET",
                "path": "/whoami",
                "auth": request.headers.get("Authorization", ""),
            }
        )
        status, payload, headers = self._pop()
        if status == 0:
            return web.json_response({"user_id": SELF_ID, "device_id": "DEV1"})
        return web.json_response(payload or {}, status=status, headers=headers or {})

    async def _login(self, request: Any) -> Any:
        from aiohttp import web

        body = await request.json()
        self.calls.append({"method": "POST", "path": "/login", "body": body})
        status, payload, headers = self._pop()
        if status == 0:
            return web.json_response(
                {"access_token": "TOKEN-FROM-LOGIN", "user_id": SELF_ID, "device_id": "DEV2"}
            )
        return web.json_response(payload or {}, status=status, headers=headers or {})

    async def _send(self, request: Any) -> Any:
        from aiohttp import web

        body = await request.json()
        self.calls.append(
            {
                "method": "PUT",
                # 注意：这里的路径**已经被 aiohttp/yarl 解码**（%21 → !），
                # 所以它只能验证「服务端理解成哪个房间」，不能验证编码本身。
                # 编码的线上证据在 test_room_id_encoding_on_the_wire 里。
                "room": request.match_info["room"],
                "etype": request.match_info["etype"],
                "txn": request.match_info["txn"],
                "body": body,
                "auth": request.headers.get("Authorization", ""),
            }
        )
        status, payload, headers = self._pop()
        if status == 0:
            return web.json_response({"event_id": "$out1"})
        return web.json_response(payload or {}, status=status, headers=headers or {})


async def test_api_send_uses_put_and_encodes_room() -> None:
    """26. 发送用 **PUT**（用 POST 会 405），房间 id 编码，带 Bearer。"""
    async with FakeHomeserver() as hs:
        api = MatrixAPI(ACCESS_TOKEN, homeserver=hs.base_url)
        await api.start()
        try:
            result = await api.send_message(ROOM_ID, "hi")
        finally:
            await api.close()

    assert result["event_id"] == "$out1"
    call = hs.calls[-1]
    assert call["method"] == "PUT"
    assert call["room"] == ROOM_ID, "服务端解码后应还原成原始房间 id"
    assert call["etype"] == "m.room.message"
    assert call["auth"] == f"Bearer {ACCESS_TOKEN}"
    assert call["body"] == {"msgtype": "m.text", "body": "hi"}


class RawRequestRecorder:
    """裸 TCP 服务器：只记录**请求行原文**，然后回一个 JSON。

    为什么要它：aiohttp 的**服务端**会用 yarl 解析路径，而 yarl 会把
    ``%21``/``%3A`` 这类「子分隔符」的百分号编码**还原**成 ``!`` / ``:``。
    于是 ``request.raw_path`` 拿到的是解码后的路径，断言「编码是否真的发出去了」
    就变成了空转。只有在 socket 层读请求行，才能证明线上到底发了什么。
    """

    def __init__(self) -> None:
        self.request_lines: list[str] = []
        self.bodies: list[bytes] = []
        self._server: Any = None
        self.base_url = ""

    async def __aenter__(self) -> "RawRequestRecorder":
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handle(self, reader: Any, writer: Any) -> None:
        import contextlib

        try:
            while True:
                line = await reader.readline()
                if not line:
                    return
                request_line = line.decode("latin-1").rstrip("\r\n")
                if not request_line:
                    return
                headers: dict[str, str] = {}
                while True:
                    raw = await reader.readline()
                    if raw in (b"\r\n", b"\n", b""):
                        break
                    key, _, value = raw.decode("latin-1").partition(":")
                    headers[key.strip().lower()] = value.strip()
                length = int(headers.get("content-length", "0") or 0)
                body = await reader.readexactly(length) if length else b""

                self.request_lines.append(request_line)
                self.bodies.append(body)

                payload = b'{"event_id": "$wire"}'
                writer.write(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Content-Length: " + str(len(payload)).encode() + b"\r\n"
                    b"Connection: close\r\n\r\n" + payload
                )
                await writer.drain()
                # 一个连接一个请求，够用且不会有 keep-alive 的时序问题
                return
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()


async def test_room_id_encoding_on_the_wire() -> None:
    """26b. 线上请求行里房间 id **确实**被编码成 ``%21...%3A...``。

    这是「反向代理把 ``!`` 之后当 fragment 截断」这个坑的唯一可靠验证方式。
    """
    async with RawRequestRecorder() as rec:
        api = MatrixAPI(ACCESS_TOKEN, homeserver=rec.base_url)
        await api.start()
        try:
            await api.send_message(ROOM_ID, "hi")
        finally:
            await api.close()

    assert len(rec.request_lines) == 1
    request_line = rec.request_lines[0]
    method, path, _version = request_line.split(" ")
    assert method == "PUT"
    assert path.startswith("/_matrix/client/v3/rooms/%21abcdef%3Amatrix.org/send/")
    assert "!" not in path and ":" not in path
    assert path.endswith("/m.room.message/" + path.rsplit("/", 1)[1])
    # txnId 必须出现在路径最后一段，且非空
    assert path.rsplit("/", 1)[1]



async def test_api_send_with_reply_adds_relates_to() -> None:
    """27. 引用回复 → ``m.relates_to.m.in_reply_to`` + fallback body。"""
    async with FakeHomeserver() as hs:
        api = MatrixAPI(ACCESS_TOKEN, homeserver=hs.base_url)
        await api.start()
        try:
            await api.send_message(ROOM_ID, "回复", reply_to="$orig")
        finally:
            await api.close()

    body = hs.calls[-1]["body"]
    assert body["m.relates_to"] == {"m.in_reply_to": {"event_id": "$orig"}}
    assert body["body"].startswith("> <$orig>")
    assert "回复" in body["body"]


async def test_api_send_auto_generates_distinct_txn_ids() -> None:
    """28. 每次发送自动发号，两次的 txnId 不同（否则第二条会被吞）。"""
    async with FakeHomeserver() as hs:
        api = MatrixAPI(ACCESS_TOKEN, homeserver=hs.base_url)
        await api.start()
        try:
            await api.send_message(ROOM_ID, "第一条")
            await api.send_message(ROOM_ID, "第二条")
        finally:
            await api.close()

    txns = [c["txn"] for c in hs.calls if c["method"] == "PUT"]
    assert len(txns) == 2
    assert txns[0] != txns[1]


async def test_api_sync_passes_since_and_timeout_ms() -> None:
    """29. ``since`` 与 ``timeout``（毫秒）必须原样进 query。"""
    async with FakeHomeserver() as hs:
        api = MatrixAPI(ACCESS_TOKEN, homeserver=hs.base_url)
        await api.start()
        try:
            payload = await api.sync("s123", timeout_ms=30000)
        finally:
            await api.close()

    assert payload["next_batch"] == "s-next"
    query = hs.calls[-1]["query"]
    assert query["since"] == "s123"
    assert query["timeout"] == "30000"


async def test_api_sync_without_since_omits_param() -> None:
    """30. 首次同步**不带** ``since``（带了就变成增量，拿不到完整快照）。"""
    async with FakeHomeserver() as hs:
        api = MatrixAPI(ACCESS_TOKEN, homeserver=hs.base_url)
        await api.start()
        try:
            await api.sync("", timeout_ms=0)
        finally:
            await api.close()

    query = hs.calls[-1]["query"]
    assert "since" not in query
    assert query["timeout"] == "0"


async def test_api_whoami() -> None:
    async with FakeHomeserver() as hs:
        api = MatrixAPI(ACCESS_TOKEN, homeserver=hs.base_url)
        await api.start()
        try:
            me = await api.whoami()
        finally:
            await api.close()
    assert me["user_id"] == SELF_ID
    assert hs.calls[-1]["auth"] == f"Bearer {ACCESS_TOKEN}"


async def test_api_login_replaces_token() -> None:
    """31. login 成功后内部 token 换成新的，后续请求用它。"""
    async with FakeHomeserver() as hs:
        api = MatrixAPI("PLACEHOLDER", homeserver=hs.base_url)
        await api.start()
        try:
            payload = await api.login("@jarvis:matrix.org", "PLACEHOLDER", device_name="d")
            assert payload["access_token"] == "TOKEN-FROM-LOGIN"
            await api.whoami()
        finally:
            await api.close()

    login_call = next(c for c in hs.calls if c["path"] == "/login")
    assert login_call["body"]["type"] == "m.login.password"
    assert login_call["body"]["identifier"] == {
        "type": "m.id.user",
        "user": "@jarvis:matrix.org",
    }
    assert login_call["body"]["initial_device_display_name"] == "d"
    # whoami 用的是登录后的新 token
    assert hs.calls[-1]["auth"] == "Bearer TOKEN-FROM-LOGIN"


async def test_api_429_then_retry() -> None:
    """32. 429 + ``retry_after_ms``（**毫秒**）→ 等待后重试。"""
    async with FakeHomeserver() as hs:
        hs.push(429, {"errcode": "M_LIMIT_EXCEEDED", "retry_after_ms": 50})
        api = MatrixAPI(ACCESS_TOKEN, homeserver=hs.base_url)
        await api.start()
        try:
            result = await api.send_message(ROOM_ID, "hi")
        finally:
            await api.close()

    assert result["event_id"] == "$out1"
    puts = [c for c in hs.calls if c["method"] == "PUT"]
    assert len(puts) == 2, "429 之后必须重试一次"


async def test_api_429_retry_after_header_is_seconds() -> None:
    """33. 没有 ``retry_after_ms`` 时读 ``Retry-After`` header（**秒**）。

    单位混用是这一层最容易出的 bug：把 0.05 秒当成 50 秒会挂死，
    把 50 毫秒当成 50 秒会让整个进程卡住。
    """
    async with FakeHomeserver() as hs:
        hs.push(429, {}, {"Retry-After": "0.05"})
        api = MatrixAPI(ACCESS_TOKEN, homeserver=hs.base_url)
        await api.start()
        try:
            loop = asyncio.get_running_loop()
            start = loop.time()
            await api.send_message(ROOM_ID, "hi")
            elapsed = loop.time() - start
        finally:
            await api.close()
    assert elapsed < 1.0, f"Retry-After 应按秒处理，实际等了 {elapsed:.2f}s"


async def test_api_429_gives_up_after_max_retries() -> None:
    async with FakeHomeserver() as hs:
        for _ in range(10):
            hs.push(429, {"retry_after_ms": 10})
        api = MatrixAPI(ACCESS_TOKEN, homeserver=hs.base_url)
        await api.start()
        try:
            with pytest.raises(MatrixAPIError) as excinfo:
                await api.send_message(ROOM_ID, "hi")
        finally:
            await api.close()
    assert excinfo.value.status == 429


async def test_api_401_raises_auth_error() -> None:
    """34. 401 → ``MatrixAuthError``（token 错，重试没意义），且不重试。"""
    async with FakeHomeserver() as hs:
        hs.push(401, {"errcode": "M_UNKNOWN_TOKEN", "error": "Invalid token"})
        api = MatrixAPI(ACCESS_TOKEN, homeserver=hs.base_url)
        await api.start()
        try:
            with pytest.raises(MatrixAuthError) as excinfo:
                await api.send_message(ROOM_ID, "hi")
        finally:
            await api.close()
    assert excinfo.value.status == 401
    assert excinfo.value.errcode == "M_UNKNOWN_TOKEN"
    assert len([c for c in hs.calls if c["method"] == "PUT"]) == 1


async def test_api_403_raises_forbidden() -> None:
    """35. 403 → ``MatrixForbiddenError``（不在房间里 / 没权限）。"""
    async with FakeHomeserver() as hs:
        hs.push(403, {"errcode": "M_FORBIDDEN", "error": "not in room"})
        api = MatrixAPI(ACCESS_TOKEN, homeserver=hs.base_url)
        await api.start()
        try:
            with pytest.raises(MatrixForbiddenError) as excinfo:
                await api.send_message(ROOM_ID, "hi")
        finally:
            await api.close()
    assert excinfo.value.errcode == "M_FORBIDDEN"


async def test_api_500_raises_generic_error() -> None:
    async with FakeHomeserver() as hs:
        hs.push(500, {"errcode": "M_UNKNOWN", "error": "boom"})
        api = MatrixAPI(ACCESS_TOKEN, homeserver=hs.base_url)
        await api.start()
        try:
            with pytest.raises(MatrixAPIError) as excinfo:
                await api.send_message(ROOM_ID, "hi")
        finally:
            await api.close()
    assert excinfo.value.status == 500


async def test_api_rejects_empty_room_id() -> None:
    api = MatrixAPI(ACCESS_TOKEN)
    with pytest.raises(ValueError):
        await api.send_message("", "hi")


# =========================================================================== #
# 10. adapter.py —— 游标管理 / 去重 / 生命周期
# =========================================================================== #


class StubAPI:
    """假 MatrixAPI。

    ``initial_payload`` 是 ``start()`` 里那次初始同步的响应；
    之后的每次 ``sync()`` 从 ``queue`` 取一个 payload（队列空时**挂住**，
    模拟真实长轮询，也让测试能精确控制「什么时候来了新事件」）。
    """

    def __init__(self) -> None:
        self.sync_calls: list[dict[str, Any]] = []
        self.initial_payload: dict[str, Any] = {"next_batch": "s0", "rooms": {}}
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.closed = 0
        self.started = 0
        self.whoami_user = SELF_ID
        self.whoami_error: Exception | None = None
        self.sync_error: Exception | None = None
        self.login_calls: list[dict[str, Any]] = []
        self.login_payload: dict[str, Any] = {
            "access_token": "TOKEN",
            "user_id": SELF_ID,
            "device_id": "DEV",
        }
        self.send_error: Exception | None = None

    async def start(self) -> None:
        self.started += 1

    async def close(self) -> None:
        self.closed += 1

    async def whoami(self) -> dict[str, Any]:
        if self.whoami_error is not None:
            raise self.whoami_error
        return {"user_id": self.whoami_user, "device_id": "DEV"}

    async def login(
        self, user: str, password: str, *, device_name: str = "jarvis-adapter"
    ) -> dict[str, Any]:
        self.login_calls.append(
            {"user": user, "password": password, "device_name": device_name}
        )
        return dict(self.login_payload)

    async def sync(
        self,
        since: str = "",
        *,
        timeout_ms: int = 30000,
        filter_id: str = "",
        full_state: bool = False,
    ) -> dict[str, Any]:
        self.sync_calls.append({"since": since, "timeout_ms": timeout_ms})
        if not since:
            return dict(self.initial_payload)
        if self.sync_error is not None:
            err = self.sync_error
            self.sync_error = None
            raise err
        # 挂住直到测试塞入一个 payload（模拟长轮询）
        return await self.queue.get()

    async def send_message(
        self,
        room_id: str,
        text: str,
        *,
        txn_id: str = "",
        reply_to: str = "",
        msgtype: str = "m.text",
    ) -> dict[str, Any]:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(
            {"room_id": room_id, "text": text, "reply_to": reply_to, "txn_id": txn_id}
        )
        return {"event_id": f"$out{len(self.sent)}"}


class StubAdapter(MatrixAdapter):
    """测试子类：用 StubAPI 替换真实网络。

    必须重新声明 ``name``：``__init_subclass__`` 读的是 ``cls.__dict__``。
    """

    name = "matrix"
    version = "1.0.0"

    def __init__(self) -> None:
        super().__init__()
        self.api = StubAPI()

    def _make_api(self, token: str, homeserver: str, timeout: float) -> Any:
        return self.api


def make_ctx(config: dict[str, Any], emitted: list[IncomingMessage]) -> PluginContext:
    async def _emit(msg: IncomingMessage) -> None:
        emitted.append(msg)

    return PluginContext(
        config=config,
        logger=make_plugin_logger("matrix"),
        emit=_emit,
        plugin_name="matrix",
    )


BASE_CONFIG: dict[str, Any] = {
    "homeserver": "https://matrix.org",
    "access_token": ACCESS_TOKEN,
    "user_id": "",
    "password": "",
    "device_name": "jarvis-adapter",
    "command_prefix": "!",
    "allow_room_ids": "",
    "sync_timeout_ms": 30000,
    "request_timeout_seconds": 10,
    "dedupe_capacity": 2048,
}


async def wait_until(predicate: Any, timeout: float = 2.0) -> bool:
    """轮询等待条件成立（避免对事件循环调度顺序做假设）。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.005)
    return predicate()


async def start_adapter(
    config: dict[str, Any] | None = None,
) -> tuple[StubAdapter, list[IncomingMessage]]:
    adapter = StubAdapter()
    emitted: list[IncomingMessage] = []
    adapter.attach(make_ctx({**BASE_CONFIG, **(config or {})}, emitted))
    await adapter.start()
    return adapter, emitted


async def test_initial_sync_does_not_process_events() -> None:
    """36. **最关键的一条**：首次同步不处理任何事件。

    不带 ``since`` 的首次 ``/sync`` 会返回完整快照 + 每个房间最近的历史。
    把这些当新消息处理，机器人会在第一次启动时把历史消息全部回复一遍。
    """
    adapter = StubAdapter()
    emitted: list[IncomingMessage] = []
    adapter.api.initial_payload = sync_payload(
        [msg_event("历史消息一", event_id="$old1"), msg_event("历史消息二", event_id="$old2")],
        next_batch="s-baseline",
    )
    adapter.attach(make_ctx(dict(BASE_CONFIG), emitted))
    await adapter.start()
    try:
        await asyncio.sleep(0.02)
        assert emitted == [], "初始同步的历史事件一条都不能 emit"
        assert adapter._since == "s-baseline"
        # 初始同步必须是 timeout=0 且不带 since
        assert adapter.api.sync_calls[0] == {"since": "", "timeout_ms": 0}
    finally:
        await adapter.stop()


async def test_initial_sync_records_direct_rooms() -> None:
    """37. 初始同步顺带拿到 ``m.direct``（私聊房间集合）。"""
    adapter = StubAdapter()
    adapter.api.initial_payload = sync_payload([], next_batch="s0", direct=[DM_ROOM])
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    await adapter.start()
    try:
        assert adapter._direct_rooms == frozenset({DM_ROOM})
    finally:
        await adapter.stop()


async def test_incremental_sync_uses_next_batch_as_since() -> None:
    """38. **游标推进**：下一次 ``/sync`` 必须带上一轮的 ``next_batch``。

    漏了这一步，每轮都从同一个游标拉，同一批消息被反复处理——
    用户看到机器人对同一句话回复十几次。
    """
    adapter, emitted = await start_adapter()
    try:
        # 第 2 次调用（poll 循环的第一次）应该带初始同步拿到的 s0
        assert await wait_until(lambda: len(adapter.api.sync_calls) >= 2)
        assert adapter.api.sync_calls[1]["since"] == "s0"
        assert adapter.api.sync_calls[1]["timeout_ms"] == 30000

        await adapter.api.queue.put(sync_payload([msg_event("新消息")], next_batch="s1"))
        assert await wait_until(lambda: len(emitted) == 1)
        assert emitted[0].text == "新消息"

        # 第 3 次调用必须用 s1
        assert await wait_until(lambda: len(adapter.api.sync_calls) >= 3)
        assert adapter.api.sync_calls[2]["since"] == "s1"
    finally:
        await adapter.stop()


async def test_duplicate_event_across_syncs_is_emitted_once() -> None:
    """39. **事件去重**：同一 event_id 在两次 sync 里出现，只 emit 一次。

    真实成因：进程重启后 since 丢失、服务端 ``limited`` 时间线重发重叠事件、
    联邦延迟导致同一事件走两条路径进来。
    """
    adapter, emitted = await start_adapter()
    try:
        assert await wait_until(lambda: len(adapter.api.sync_calls) >= 2)
        same = msg_event("重复的消息", event_id="$dup")
        await adapter.api.queue.put(sync_payload([same], next_batch="s1"))
        assert await wait_until(lambda: len(emitted) == 1)

        await adapter.api.queue.put(sync_payload([same], next_batch="s2"))
        # 给循环足够时间处理第二轮
        assert await wait_until(lambda: len(adapter.api.sync_calls) >= 4)
        assert len(emitted) == 1, "同一条 event_id 不能 emit 两次"
    finally:
        await adapter.stop()


async def test_self_and_non_message_events_are_not_emitted() -> None:
    """40. 端到端：自己发的、非消息事件都不产消息。"""
    adapter, emitted = await start_adapter()
    try:
        assert await wait_until(lambda: len(adapter.api.sync_calls) >= 2)
        events = [
            msg_event("我自己说的", sender=SELF_ID, event_id="$self"),
            msg_event("成员变动", event_id="$member", event_type="m.room.member"),
            msg_event("正常消息", event_id="$ok"),
        ]
        await adapter.api.queue.put(sync_payload(events, next_batch="s1"))
        assert await wait_until(lambda: len(emitted) == 1)
        assert emitted[0].text == "正常消息"
        assert emitted[0].channel_id == ROOM_ID
    finally:
        await adapter.stop()


async def test_send_calls_api_with_room_and_reply() -> None:
    """41. ``send`` 调对 API：room_id、正文、reply_to。"""
    adapter, _ = await start_adapter()
    try:
        await adapter.send(
            OutgoingMessage(channel_id=ROOM_ID, text="回复", is_group=True, reply_to_id="$x")
        )
        await adapter.send(OutgoingMessage(channel_id=DM_ROOM, text="私聊回复", is_group=False))
    finally:
        await adapter.stop()

    assert adapter.api.sent[0] == {
        "room_id": ROOM_ID,
        "text": "回复",
        "reply_to": "$x",
        "txn_id": "",
    }
    assert adapter.api.sent[1]["room_id"] == DM_ROOM
    assert adapter.api.sent[1]["reply_to"] == ""


async def test_send_before_start_raises() -> None:
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    with pytest.raises(RuntimeError):
        await adapter.send(OutgoingMessage(channel_id=ROOM_ID, text="x"))


async def test_send_failure_propagates() -> None:
    """``send`` 失败必须抛异常（框架靠它决定重试）。"""
    adapter, _ = await start_adapter()
    adapter.api.send_error = MatrixForbiddenError(403, "not in room", errcode="M_FORBIDDEN")
    try:
        with pytest.raises(MatrixForbiddenError):
            await adapter.send(OutgoingMessage(channel_id=ROOM_ID, text="x"))
    finally:
        adapter.api.send_error = None
        await adapter.stop()


async def test_start_is_idempotent() -> None:
    adapter, _ = await start_adapter()
    try:
        assert adapter.api.started == 1
        await adapter.start()
        assert adapter.api.started == 1, "重复 start 不该再建一次连接"
    finally:
        await adapter.stop()


async def test_stop_is_idempotent() -> None:
    """42. ``stop()`` 重复调用不炸，且只关一次 session。"""
    adapter, _ = await start_adapter()
    await adapter.stop()
    await adapter.stop()
    await adapter.stop()
    assert adapter.api.closed == 1


async def test_stop_without_start_is_safe() -> None:
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    await adapter.stop()


async def test_start_failure_cleans_up() -> None:
    """43. 认证失败时：回到未启动、关掉 session、抛带原因的 RuntimeError。"""
    adapter = StubAdapter()
    adapter.api.whoami_error = MatrixAuthError(
        401, '{"errcode": "M_UNKNOWN_TOKEN"}', errcode="M_UNKNOWN_TOKEN"
    )
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    with pytest.raises(RuntimeError, match="连接 Matrix 失败"):
        await adapter.start()
    assert adapter._started is False
    assert adapter._api is None
    assert adapter.api.closed == 1


async def test_missing_credentials_raises() -> None:
    adapter = StubAdapter()
    adapter.attach(
        make_ctx({**BASE_CONFIG, "access_token": "", "user_id": "", "password": ""}, [])
    )
    with pytest.raises(RuntimeError, match="认证信息不足"):
        await adapter.start()


async def test_login_path_when_no_access_token() -> None:
    """44. 没配 access_token 时用 user_id + password 登录一次。"""
    adapter, _ = await start_adapter(
        {"access_token": "", "user_id": "@jarvis:matrix.org", "password": "PLACEHOLDER"}
    )
    try:
        assert adapter.api.login_calls == [
            {
                "user": "@jarvis:matrix.org",
                "password": "PLACEHOLDER",
                "device_name": "jarvis-adapter",
            }
        ]
        assert adapter._self_user_id == SELF_ID
    finally:
        await adapter.stop()


async def test_command_prefix_and_allow_rooms_config_are_used() -> None:
    adapter, emitted = await start_adapter(
        {"command_prefix": "?", "allow_room_ids": ROOM_ID}
    )
    try:
        assert await wait_until(lambda: len(adapter.api.sync_calls) >= 2)
        events = [
            msg_event("?help", event_id="$c1"),
            msg_event("!help", event_id="$c2"),
            msg_event("别的房间", event_id="$c3", room_id="!other:matrix.org"),
        ]
        await adapter.api.queue.put(sync_payload(events, next_batch="s1"))
        assert await wait_until(lambda: len(emitted) == 2)
        assert emitted[0].is_command is True
        assert emitted[1].is_command is False
        # 不在 allow_room_ids 里的房间被过滤
        assert all(m.channel_id == ROOM_ID for m in emitted)
    finally:
        await adapter.stop()


async def test_sync_error_does_not_kill_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """45. 一轮 sync 报错不能让循环退出（否则进程活着但 bot 永久静默）。"""
    monkeypatch.setattr(
        "jarvis_adapter.builtin.matrix.adapter._POLL_BACKOFF_INITIAL", 0.01
    )
    monkeypatch.setattr(
        "jarvis_adapter.builtin.matrix.adapter._POLL_BACKOFF_MAX", 0.02
    )
    adapter, emitted = await start_adapter()
    try:
        assert await wait_until(lambda: len(adapter.api.sync_calls) >= 2)
        adapter.api.sync_error = MatrixAPIError(502, "bad gateway")
        await adapter.api.queue.put(sync_payload([msg_event("恢复后")], next_batch="s9"))
        assert await wait_until(lambda: len(emitted) == 1, timeout=3.0)
        assert emitted[0].text == "恢复后"
    finally:
        await adapter.stop()


async def test_bad_event_does_not_kill_loop() -> None:
    """46. 一条畸形事件不能让整条 sync 循环崩掉。"""
    adapter, emitted = await start_adapter()
    try:
        assert await wait_until(lambda: len(adapter.api.sync_calls) >= 2)
        events = [
            {"type": "m.room.message", "event_id": "$broken"},  # 缺 sender
            msg_event("好的", event_id="$good"),
        ]
        await adapter.api.queue.put(sync_payload(events, next_batch="s1"))
        assert await wait_until(lambda: len(emitted) == 1)
        assert emitted[0].text == "好的"
    finally:
        await adapter.stop()


async def test_since_survives_stop() -> None:
    """47. ``stop()`` 不重置游标（排障现场 + 重启不重收）。"""
    adapter, _ = await start_adapter()
    assert await wait_until(lambda: len(adapter.api.sync_calls) >= 2)
    await adapter.api.queue.put(sync_payload([], next_batch="s42"))
    assert await wait_until(lambda: adapter._since == "s42")
    await adapter.stop()
    assert adapter._since == "s42"


# =========================================================================== #
# 11. 插件清单与框架发现
# =========================================================================== #


def test_manifest_matches_class() -> None:
    from pathlib import Path

    plugin_dir = (
        Path(__file__).resolve().parent.parent / "jarvis_adapter" / "builtin" / "matrix"
    )
    manifest = read_manifest(plugin_dir)

    assert manifest.name == "matrix"
    assert manifest.entry_module == "adapter"
    assert manifest.entry_attr == "MatrixAdapter"
    assert manifest.name == MatrixAdapter.name
    assert manifest.version == MatrixAdapter.version
    # 认证三件套都不是 required：access_token 与 user_id+password 二选一，
    # 由 adapter.start() 在代码里检查。
    assert manifest.schema["access_token"]["secret"] is True
    assert manifest.schema["password"]["secret"] is True
    assert "required" not in manifest.schema["access_token"]
    assert manifest.schema["homeserver"]["default"] == "https://matrix.org"
    assert manifest.schema["command_prefix"]["default"] == "!"
    assert manifest.schema["sync_timeout_ms"]["default"] == 30000


def test_framework_can_discover_builtin_matrix() -> None:
    """48. 框架的目录扫描能认出这个插件（真实走一遍 plugin.toml + 动态导入）。"""
    from jarvis_adapter.plugin import AdapterPlugin

    manager = PluginManager(include_entry_points=False)
    infos = manager.discover()

    names = [i.name for i in infos]
    assert "matrix" in names

    info = next(i for i in infos if i.name == "matrix")
    assert info.source == "builtin"
    assert issubclass(info.cls, AdapterPlugin)
    assert info.cls.name == "matrix"
    assert not getattr(info.cls, "__abstractmethods__", None)


def test_framework_can_load_with_valid_config() -> None:
    manager = PluginManager(include_entry_points=False)
    manager.discover()
    plugin = manager.load("matrix", {"access_token": "PLACEHOLDER"})
    assert plugin.name == "matrix"
    assert plugin.ctx.config["access_token"] == "PLACEHOLDER"
    assert plugin.ctx.config["homeserver"] == "https://matrix.org"
    assert plugin.ctx.config["sync_timeout_ms"] == 30000
