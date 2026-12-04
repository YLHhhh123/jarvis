"""QQ 插件（``jarvis_adapter/builtin/qq/``）测试。

两层：

1. **``convert`` / ``onebot``**：纯函数，只喂 dict。覆盖设计文档要求的全部
   边界（at 自己 / at 别人 / at all / 图片 / 混合 / reply / 群 / 私聊 /
   自己发的 / 指令 / 显示名 / 非 message 事件）。
2. **``QQAdapter``**：用假的 ``CQHttp`` 替身，**不监听任何端口**，
   验证「收到事件 → emit」与「send → send_msg 参数正确」。

刻意不提真实端口：CI 里跑测试同时开 6221 会和本机 NapCat 抢端口，
而且 hypercorn 启动失败在测试里表现为「莫名其妙超时」，很难定位。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from jarvis_adapter.context import PluginContext, make_plugin_logger
from jarvis_adapter.manager import PluginManager, read_manifest
from jarvis_adapter.message import IncomingMessage, OutgoingMessage

from jarvis_adapter.builtin.qq.adapter import QQAdapter
from jarvis_adapter.builtin.qq.convert import event_to_message
from jarvis_adapter.builtin.qq.onebot import (
    build_message_segments,
    event_timestamp_ms,
    id_str,
    normalize_segments,
    segments_to_text,
    sender_display_name,
)

SELF_ID = "10001"
GROUP_ID = "20002"
USER_ID = "30003"


# --------------------------------------------------------------------------- #
# 事件构造器
# --------------------------------------------------------------------------- #


def text_seg(text: str) -> dict[str, Any]:
    return {"type": "text", "data": {"text": text}}


def at_seg(qq: str) -> dict[str, Any]:
    return {"type": "at", "data": {"qq": qq}}


def seg(kind: str, **data: Any) -> dict[str, Any]:
    return {"type": kind, "data": data}


def group_event(
    message: list[Any],
    *,
    user_id: str = USER_ID,
    self_id: str = SELF_ID,
    group_id: str = GROUP_ID,
    card: str = "",
    nickname: str = "昵称",
    message_id: int = 4242,
    time: int = 1_700_000_000,
) -> dict[str, Any]:
    return {
        "post_type": "message",
        "message_type": "group",
        "sub_type": "normal",
        "self_id": int(self_id),
        "user_id": int(user_id),
        "group_id": int(group_id),
        "message_id": message_id,
        "message": message,
        "raw_message": "",
        "time": time,
        "sender": {"user_id": int(user_id), "nickname": nickname, "card": card},
    }


def private_event(
    message: list[Any],
    *,
    user_id: str = USER_ID,
    self_id: str = SELF_ID,
    nickname: str = "昵称",
    message_id: int = 777,
) -> dict[str, Any]:
    return {
        "post_type": "message",
        "message_type": "private",
        "sub_type": "friend",
        "self_id": int(self_id),
        "user_id": int(user_id),
        "message_id": message_id,
        "message": message,
        "raw_message": "",
        "time": 1_700_000_000,
        "sender": {"user_id": int(user_id), "nickname": nickname, "card": ""},
    }


def convert(event: dict[str, Any], *, prefix: str = "/") -> IncomingMessage | None:
    return event_to_message(event, self_id=SELF_ID, group_prefix=prefix)


# --------------------------------------------------------------------------- #
# 1. 纯文本
# --------------------------------------------------------------------------- #


def test_plain_text() -> None:
    msg = convert(group_event([text_seg("你好")]))
    assert msg is not None
    assert msg.text == "你好"
    assert msg.platform == "qq"
    assert msg.user_id == USER_ID
    assert msg.is_group is True
    assert msg.mentions_me is False
    assert msg.is_command is False


def test_plain_text_private() -> None:
    msg = convert(private_event([text_seg("在吗")]))
    assert msg is not None
    assert msg.text == "在吗"
    assert msg.is_group is False


def test_empty_text_segment_yields_empty_text() -> None:
    """空 text 段是合法输入：text 为空串，交给 Router 判 EMPTY。"""
    msg = convert(group_event([]))
    assert msg is not None
    assert msg.text == ""


# --------------------------------------------------------------------------- #
# 2 / 3 / 4. at 段
# --------------------------------------------------------------------------- #


def test_at_self_mentions_me() -> None:
    msg = convert(group_event([at_seg(SELF_ID), text_seg(" 你好")]))
    assert msg is not None
    assert msg.mentions_me is True
    assert msg.text == f"@{SELF_ID} 你好"


def test_at_other_is_not_mentioned_and_shows_qq_number() -> None:
    """at 别人：不算点名；显示名用 QQ 号（OneBot 标准不提供 at 名）。"""
    msg = convert(group_event([at_seg("123456"), text_seg(" 你看这个")]))
    assert msg is not None
    assert msg.mentions_me is False
    assert msg.text == "@123456 你看这个"


def test_at_all_mentions_me_and_renders_placeholder() -> None:
    msg = convert(group_event([at_seg("all"), text_seg(" 开会了")]))
    assert msg is not None
    assert msg.mentions_me is True
    assert msg.text == "@全体成员 开会了"


def test_at_all_uppercase_token() -> None:
    """``ALL`` 大写也要认——不同实现对大小写的处理不一致。"""
    msg = convert(group_event([at_seg("ALL")]))
    assert msg is not None
    assert msg.mentions_me is True
    assert msg.text == "@全体成员"


def test_at_with_unknown_qq_does_not_crash() -> None:
    msg = convert(group_event([{"type": "at", "data": {}}, text_seg(" 嗨")]))
    assert msg is not None
    assert msg.mentions_me is False
    assert msg.text == "@未知 嗨"


# --------------------------------------------------------------------------- #
# 5 / 6. 占位符与顺序
# --------------------------------------------------------------------------- #


def test_image_becomes_placeholder() -> None:
    msg = convert(group_event([seg("image", file="a.jpg", url="http://x/a.jpg")]))
    assert msg is not None
    assert msg.text == "[图片]"


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("face", "[表情]"),
        ("mface", "[表情]"),
        ("record", "[语音]"),
        ("video", "[视频]"),
        ("file", "[文件]"),
        ("forward", "[合并转发]"),
        ("json", "[卡片]"),
        ("xml", "[卡片]"),
        ("dice", "[骰子]"),
        ("weird_unknown", "[weird_unknown]"),
    ],
)
def test_placeholder_table(kind: str, expected: str) -> None:
    msg = convert(group_event([seg(kind)]))
    assert msg is not None
    assert msg.text == expected


def test_mixed_segments_keep_order() -> None:
    msg = convert(
        group_event([text_seg("看"), at_seg("123456"), text_seg(" 和"), seg("image")])
    )
    assert msg is not None
    assert msg.text == "看@123456 和[图片]"


def test_mixed_at_self_and_image() -> None:
    msg = convert(group_event([at_seg(SELF_ID), text_seg(" 这是啥"), seg("image")]))
    assert msg is not None
    assert msg.text == f"@{SELF_ID} 这是啥[图片]"
    assert msg.mentions_me is True


# --------------------------------------------------------------------------- #
# 7. reply 段
# --------------------------------------------------------------------------- #


def test_reply_segment_sets_reply_to_id_without_text() -> None:
    msg = convert(
        group_event([seg("reply", id="999"), at_seg(SELF_ID), text_seg(" 你说啥")])
    )
    assert msg is not None
    assert msg.reply_to_id == "999"
    assert "999" not in msg.text
    assert msg.text == f"@{SELF_ID} 你说啥"


def test_reply_segment_alone_produces_empty_text() -> None:
    msg = convert(group_event([seg("reply", id=888)]))
    assert msg is not None
    assert msg.reply_to_id == "888"
    assert msg.text == ""


# --------------------------------------------------------------------------- #
# 8 / 9. 会话位置
# --------------------------------------------------------------------------- #


def test_group_channel_id_is_group_id() -> None:
    msg = convert(group_event([text_seg("hi")], group_id="55555", user_id="66666"))
    assert msg is not None
    assert msg.is_group is True
    assert msg.channel_id == "55555"
    assert msg.user_id == "66666"


def test_private_channel_id_is_user_id() -> None:
    msg = convert(private_event([text_seg("hi")], user_id="66666"))
    assert msg is not None
    assert msg.is_group is False
    assert msg.channel_id == "66666"
    assert msg.user_id == "66666"


def test_group_message_without_group_id_is_dropped() -> None:
    event = group_event([text_seg("hi")])
    event.pop("group_id")
    assert convert(event) is None


def test_unsupported_message_type_is_dropped() -> None:
    """discuss（讨论组）已从 OneBot v11 移除，不处理。"""
    event = group_event([text_seg("hi")])
    event["message_type"] = "discuss"
    assert convert(event) is None


# --------------------------------------------------------------------------- #
# 10 / 13. 丢弃
# --------------------------------------------------------------------------- #


def test_self_message_is_dropped() -> None:
    msg = convert(group_event([text_seg("我是 bot")], user_id=SELF_ID))
    assert msg is None


def test_self_message_dropped_even_if_ids_are_strings() -> None:
    """self_id/user_id 一个是 int 一个是 str 也必须判出来。"""
    event = group_event([text_seg("x")])
    event["self_id"] = SELF_ID  # 字符串
    event["user_id"] = int(SELF_ID)  # 整数
    assert convert(event) is None


@pytest.mark.parametrize("post_type", ["notice", "request", "meta_event", "message_sent"])
def test_non_message_post_type_is_dropped(post_type: str) -> None:
    event = group_event([text_seg("x")])
    event["post_type"] = post_type
    assert convert(event) is None


def test_missing_post_type_is_dropped() -> None:
    event = group_event([text_seg("x")])
    event.pop("post_type")
    assert convert(event) is None


def test_missing_user_id_is_dropped() -> None:
    event = group_event([text_seg("x")])
    event.pop("user_id")
    assert convert(event) is None


# --------------------------------------------------------------------------- #
# 11. is_command
# --------------------------------------------------------------------------- #


def test_command_prefix_detected_and_stripped() -> None:
    msg = convert(group_event([text_seg("/hello")]))
    assert msg is not None
    assert msg.is_command is True
    assert msg.text == "hello"


def test_command_prefix_with_extra_spaces() -> None:
    msg = convert(group_event([text_seg("/   你好")]))
    assert msg is not None
    assert msg.is_command is True
    assert msg.text == "你好"


def test_plain_group_message_is_not_command() -> None:
    msg = convert(group_event([text_seg("你好")]))
    assert msg is not None
    assert msg.is_command is False


def test_command_prefix_not_inside_text() -> None:
    """前缀判定是「整条消息开头」，中间出现的 ``/`` 不算指令。"""
    msg = convert(group_event([text_seg("请看 /help")]))
    assert msg is not None
    assert msg.is_command is False
    assert msg.text == "请看 /help"


def test_empty_prefix_disables_command_detection() -> None:
    msg = convert(group_event([text_seg("/hello")]), prefix="")
    assert msg is not None
    assert msg.is_command is False
    assert msg.text == "/hello"


def test_private_message_keeps_prefix() -> None:
    """私聊不剥前缀：一对一没有「指令 vs 闲聊」的歧义，动正文只会丢信息。"""
    msg = convert(private_event([text_seg("/hello")]))
    assert msg is not None
    assert msg.text == "/hello"


# --------------------------------------------------------------------------- #
# 12. user_name
# --------------------------------------------------------------------------- #


def test_group_uses_card_first() -> None:
    msg = convert(group_event([text_seg("hi")], card="群里的我", nickname="全局昵称"))
    assert msg is not None
    assert msg.user_name == "群里的我"


def test_group_falls_back_to_nickname() -> None:
    msg = convert(group_event([text_seg("hi")], card="", nickname="全局昵称"))
    assert msg is not None
    assert msg.user_name == "全局昵称"


def test_group_falls_back_to_user_id() -> None:
    msg = convert(group_event([text_seg("hi")], card="", nickname=""))
    assert msg is not None
    assert msg.user_name == USER_ID


def test_whitespace_card_falls_back() -> None:
    msg = convert(group_event([text_seg("hi")], card="   ", nickname="昵称X"))
    assert msg is not None
    assert msg.user_name == "昵称X"


def test_private_uses_nickname() -> None:
    msg = convert(private_event([text_seg("hi")], nickname="小窗昵称"))
    assert msg is not None
    assert msg.user_name == "小窗昵称"


def test_private_ignores_card() -> None:
    """私聊没有群名片这回事：sender.card 即使有值也不该被采用。"""
    event = private_event([text_seg("hi")], nickname="昵称Y")
    event["sender"]["card"] = "不该用这个"
    msg = convert(event)
    assert msg is not None
    assert msg.user_name == "昵称Y"


# --------------------------------------------------------------------------- #
# 元信息
# --------------------------------------------------------------------------- #


def test_message_id_and_timestamp() -> None:
    msg = convert(group_event([text_seg("hi")], message_id=1234, time=1_700_000_000))
    assert msg is not None
    assert msg.message_id == "1234"
    assert msg.timestamp_ms == 1_700_000_000_000


def test_raw_is_preserved() -> None:
    event = group_event([text_seg("hi")])
    msg = convert(event)
    assert msg is not None
    assert msg.raw == event


def test_cq_string_message_is_treated_as_plain_text() -> None:
    """OneBot 被配成 messageFormat=string 时不解析 CQ 码，整串当文本。"""
    event = group_event("[CQ:at,qq=10001] 你好")
    msg = convert(event)
    assert msg is not None
    assert msg.text == "[CQ:at,qq=10001] 你好"
    assert msg.mentions_me is False  # 明确不解析，所以不认定名


def test_dirty_segment_does_not_crash() -> None:
    """非 dict、None、缺 type 的段全部丢弃，不污染正文。"""
    msg = convert(group_event(["不是字典", None, {"data": {"text": "无type"}}, text_seg(" 还在")]))
    assert msg is not None
    assert msg.text == "还在"


def test_dict_without_type_is_dropped() -> None:
    msg = convert(group_event([{"data": {"text": "x"}}, text_seg("正文")]))
    assert msg is not None
    assert msg.text == "正文"


# --------------------------------------------------------------------------- #
# onebot 辅助函数
# --------------------------------------------------------------------------- #


def test_id_str_normalizes_float_and_none() -> None:
    assert id_str(12345) == "12345"
    assert id_str(12345.0) == "12345"
    assert id_str(" 12345 ") == "12345"
    assert id_str(None) == ""
    assert id_str(True) == ""


def test_event_timestamp_seconds_and_millis() -> None:
    assert event_timestamp_ms({"time": 1_700_000_000}) == 1_700_000_000_000
    assert event_timestamp_ms({"time": 1_700_000_000_000}) == 1_700_000_000_000
    assert event_timestamp_ms({}) == 0
    assert event_timestamp_ms({"time": "bad"}) == 0
    assert event_timestamp_ms({"time": -5}) == 0


def test_normalize_segments_shapes() -> None:
    assert normalize_segments(None) == []
    assert normalize_segments([]) == []
    assert normalize_segments([text_seg("a")]) == [text_seg("a")]
    assert normalize_segments("hi") == [text_seg("hi")]


def test_segments_to_text_without_self_id() -> None:
    """拿不到 self_id 时，at 一律不算点名（只会被 @all 置真）。"""
    parsed = segments_to_text([at_seg("10001")], self_id="")
    assert parsed.mentions_me is False
    assert parsed.text == "@10001"


def test_segments_to_text_records_at_targets() -> None:
    parsed = segments_to_text([at_seg("111"), at_seg("222")], self_id=SELF_ID)
    assert parsed.at_targets == ("111", "222")


def test_sender_display_name_with_non_mapping() -> None:
    assert sender_display_name(None, "42") == "42"
    assert sender_display_name("bad", "42") == "42"


def test_build_message_segments_without_reply() -> None:
    assert build_message_segments("hi") == [text_seg("hi")]


def test_build_message_segments_with_reply_first() -> None:
    out = build_message_segments("hi", "555")
    assert out[0] == {"type": "reply", "data": {"id": "555"}}
    assert out[1] == text_seg("hi")


# --------------------------------------------------------------------------- #
# 14-17. QQAdapter
# --------------------------------------------------------------------------- #


class FakeServerApp:
    """假的 Quart app：``run_task`` 只等 shutdown 事件，不碰任何 socket。"""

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
    """假的 ``CQHttp``：记录 handler 与 send_msg 调用。"""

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

    async def fire(self, event_name: str, event: dict[str, Any]) -> None:
        for handler in self.handlers.get(event_name, []):
            await handler(event)


class StubAdapter(QQAdapter):
    """测试子类：用 FakeBot 替换真实 CQHttp。

    类名不以 ``Test`` 开头，否则 pytest 会试着把它当测试类收集，
    然后抱怨「有 __init__ 不能收集」。
    """

    # ``__init_subclass__`` 会读 cls.__dict__，所以必须重新声明 name。
    name = "qq"
    version = "2.0.0"

    def __init__(self) -> None:
        super().__init__()
        self.bot = FakeBot()
        self.make_bot_calls: list[tuple[str, float]] = []

    def _make_bot(self, access_token: str, api_timeout: float) -> Any:
        self.make_bot_calls.append((access_token, api_timeout))
        return self.bot

    async def _wait_listening(
        self, task: asyncio.Task[Any], bind: str, port: int
    ) -> bool:
        """跳过真实的端口探测：FakeServerApp 不 bind 任何端口。

        探端口这一步在 ``_smoke_qq_plugin.py`` 里用真实 hypercorn 验过了；
        单测要的是「不碰 socket」，所以这里直接认为已就绪。
        """
        await asyncio.sleep(0)
        return not task.done()


def make_ctx(config: dict[str, Any], emitted: list[IncomingMessage]) -> PluginContext:
    async def _emit(msg: IncomingMessage) -> None:
        emitted.append(msg)

    return PluginContext(
        config=config,
        logger=make_plugin_logger("qq"),
        emit=_emit,
        plugin_name="qq",
    )


BASE_CONFIG: dict[str, Any] = {
    # port=0：让内核分配，不占任何固定端口。
    # 为什么不写 6221：本机 NapCat / 上一轮没退干净的进程可能正占着它，
    # 而 QQAdapter.start() 会先做 bind 预检，占着就直接抛「端口已被占用」——
    # 症状正是「单独跑绿、一起跑红」，换台机器复现不了。
    # 这里验证的是「配置里的 port 原样交给 run_task」，用 0 不影响这条语义。
    "port": 0,
    "bind": "127.0.0.1",
    "path": "/ws",
    "access_token": "secret-token",
    "group_prefix": "/",
}


async def test_start_registers_handlers_and_emits() -> None:
    """14. ``start()`` 后，真实事件能走到 ``emit``。"""
    adapter = StubAdapter()
    emitted: list[IncomingMessage] = []
    adapter.attach(make_ctx(dict(BASE_CONFIG), emitted))

    await adapter.start()
    try:
        assert adapter.bot.server_app.runs, "run_task 应被调用一次"
        # 断言「配置里的 port 原样传给 run_task」，而不是绑死某个具体端口号：
        # 具体号是部署参数，拿它做断言只会把测试绑到本机环境上。
        assert adapter.bot.server_app.runs[0]["port"] == BASE_CONFIG["port"]
        assert {"message.group", "message.private", "meta_event"} <= set(
            adapter.bot.handlers
        )

        await adapter.bot.fire("message.group", group_event([at_seg(SELF_ID), text_seg(" 你好")]))
    finally:
        await adapter.stop()

    assert len(emitted) == 1
    assert emitted[0].text == f"@{SELF_ID} 你好"
    assert emitted[0].mentions_me is True
    assert emitted[0].is_group is True
    assert emitted[0].channel_id == GROUP_ID


async def test_start_is_idempotent() -> None:
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    await adapter.start()
    await adapter.start()
    try:
        assert len(adapter.bot.server_app.runs) == 1
    finally:
        await adapter.stop()


async def test_own_message_is_not_emitted() -> None:
    adapter = StubAdapter()
    emitted: list[IncomingMessage] = []
    adapter.attach(make_ctx(dict(BASE_CONFIG), emitted))
    await adapter.start()
    try:
        await adapter.bot.fire(
            "message.group", group_event([text_seg("hi")], user_id=SELF_ID)
        )
    finally:
        await adapter.stop()
    assert emitted == []


async def test_handler_exception_does_not_escape() -> None:
    """一条脏事件不能让读循环崩掉。"""
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    await adapter.start()
    try:
        await adapter.bot.fire("message.group", {"post_type": "message"})  # type: ignore[arg-type]
    finally:
        await adapter.stop()


async def test_send_group_uses_group_id() -> None:
    """15. 群聊发给 group_id。"""
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    await adapter.start()
    try:
        # 先走一条群消息，让插件记住「这个会话用哪个 self_id」。
        await adapter.bot.fire("message.group", group_event([text_seg("hi")]))
        await adapter.send(
            OutgoingMessage(channel_id=GROUP_ID, text="回复", is_group=True)
        )
    finally:
        await adapter.stop()

    assert len(adapter.bot.sent) == 1
    params = adapter.bot.sent[0]
    assert params["message_type"] == "group"
    assert params["group_id"] == int(GROUP_ID)
    assert "user_id" not in params
    assert params["message"] == [text_seg("回复")]
    assert params["self_id"] == int(SELF_ID)


async def test_send_private_uses_user_id() -> None:
    """16. 私聊发给 user_id。"""
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    await adapter.start()
    try:
        await adapter.bot.fire("message.private", private_event([text_seg("hi")]))
        await adapter.send(
            OutgoingMessage(channel_id=USER_ID, text="回复", is_group=False)
        )
    finally:
        await adapter.stop()

    params = adapter.bot.sent[0]
    assert params["message_type"] == "private"
    assert params["user_id"] == int(USER_ID)
    assert "group_id" not in params


async def test_send_includes_reply_segment() -> None:
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    await adapter.start()
    try:
        await adapter.send(
            OutgoingMessage(
                channel_id=GROUP_ID, text="引用回复", is_group=True, reply_to_id="4321"
            )
        )
    finally:
        await adapter.stop()

    segments = adapter.bot.sent[0]["message"]
    assert segments[0] == {"type": "reply", "data": {"id": "4321"}}
    assert segments[1] == text_seg("引用回复")


async def test_send_before_start_raises() -> None:
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    with pytest.raises(RuntimeError):
        await adapter.send(OutgoingMessage(channel_id=GROUP_ID, text="x", is_group=True))


async def test_send_failure_propagates() -> None:
    """``send`` 失败必须抛异常（框架靠它决定重试）。"""

    class FailingBot(FakeBot):
        async def send_msg(self, **params: Any) -> dict[str, Any]:
            raise RuntimeError("模拟 OneBot 发送失败")

    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    await adapter.start()
    adapter.bot.__class__ = FailingBot
    try:
        with pytest.raises(RuntimeError):
            await adapter.send(
                OutgoingMessage(channel_id=GROUP_ID, text="x", is_group=True)
            )
    finally:
        await adapter.stop()


async def test_stop_is_idempotent() -> None:
    """17. ``stop()`` 重复调用不炸。"""
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    await adapter.start()
    await adapter.stop()
    await adapter.stop()
    await adapter.stop()
    assert adapter.bot.server_app.exited is True


async def test_stop_without_start_is_safe() -> None:
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    await adapter.stop()


async def test_start_passes_access_token() -> None:
    adapter = StubAdapter()
    adapter.attach(make_ctx({**BASE_CONFIG, "access_token": "tok-123"}, []))
    await adapter.start()
    try:
        assert adapter.make_bot_calls == [("tok-123", 180.0)]
    finally:
        await adapter.stop()


async def test_start_failure_raises() -> None:
    """``run_task`` 立刻结束 → start 抛异常，不留下半启动状态。"""

    class BoomAdapter(StubAdapter):
        name = "qq"

        def _make_bot(self, access_token: str, api_timeout: float) -> Any:
            class BoomServerApp(FakeServerApp):
                def run_task(self, **kwargs: Any) -> Any:
                    async def _serve() -> None:
                        raise OSError("boom")

                    return _serve()

            bot = FakeBot()
            bot.server_app = BoomServerApp()
            return bot

    adapter = BoomAdapter()
    # port=0：bind 预检一定通过（内核随机分配），从而确保走到 run_task 的分支。
    adapter.attach(make_ctx({**BASE_CONFIG, "port": 0}, []))
    with pytest.raises(RuntimeError):
        await adapter.start()
    # 失败后应回到「未启动」，可以再试一次
    assert adapter._started is False
    assert adapter._bot is None


async def test_start_fails_when_port_is_taken() -> None:
    """端口被占：在 ``start()`` 里确定性失败，而不是「启动成功后发不出去」。"""
    import socket

    holder = socket.socket()
    try:
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        taken_port = holder.getsockname()[1]

        adapter = StubAdapter()
        adapter.attach(make_ctx({**BASE_CONFIG, "port": taken_port}, []))
        with pytest.raises(RuntimeError, match="已被占用"):
            await adapter.start()
        assert adapter._started is False
        assert adapter._bot is None
        await adapter.stop()
    finally:
        holder.close()


async def test_group_prefix_config_is_used() -> None:
    adapter = StubAdapter()
    emitted: list[IncomingMessage] = []
    adapter.attach(make_ctx({**BASE_CONFIG, "group_prefix": "!"}, emitted))
    await adapter.start()
    try:
        await adapter.bot.fire("message.group", group_event([text_seg("!help")]))
    finally:
        await adapter.stop()
    assert emitted[0].is_command is True
    assert emitted[0].text == "help"


# --------------------------------------------------------------------------- #
# 插件清单与框架发现
# --------------------------------------------------------------------------- #


def test_manifest_matches_class() -> None:
    from pathlib import Path

    plugin_dir = Path(__file__).resolve().parent.parent / "jarvis_adapter" / "builtin" / "qq"
    manifest = read_manifest(plugin_dir)

    assert manifest.name == "qq"
    assert manifest.entry_module == "adapter"
    assert manifest.entry_attr == "QQAdapter"
    assert manifest.name == QQAdapter.name
    assert manifest.version == QQAdapter.version
    assert set(manifest.schema) == {
        "port",
        "bind",
        "path",
        "access_token",
        "group_prefix",
    }
    assert manifest.schema["access_token"]["required"] is True
    assert manifest.schema["access_token"]["secret"] is True
    assert manifest.schema["port"]["default"] == 6221


def test_framework_can_discover_builtin_qq() -> None:
    """框架的目录扫描能认出这个插件（真实走一遍 plugin.toml + 动态导入）。

    注意：框架把内置插件加载到合成包 ``_JARVIS_plugin_qq`` 下，所以它拿到的
    ``QQAdapter`` 类对象与本文件顶部静态 import 的那个**不是同一个对象**
    （同一个源文件被导入了两次）。这里因此断言「是 AdapterPlugin 子类且
    名字/版本正确」，而不是 ``issubclass(cls, QQAdapter)``。
    插件代码不能依赖类的跨路径身份——这条限制写在 README 的已知限制里。
    """
    from jarvis_adapter.plugin import AdapterPlugin

    manager = PluginManager(include_entry_points=False)
    infos = manager.discover()

    names = [i.name for i in infos]
    assert "qq" in names

    info = next(i for i in infos if i.name == "qq")
    assert info.source == "builtin"
    assert issubclass(info.cls, AdapterPlugin)
    assert info.cls.name == "qq"
    assert info.cls.version == "2.0.0"
    # 三个抽象方法都实现了（否则框架加载时就会拒绝）。
    assert not getattr(info.cls, "__abstractmethods__", None)


def test_framework_can_load_with_valid_config() -> None:
    from jarvis_adapter.plugin import AdapterPlugin

    manager = PluginManager(include_entry_points=False)
    manager.discover()
    plugin = manager.load("qq", {"access_token": "t", "port": 7000})
    assert isinstance(plugin, AdapterPlugin)
    assert plugin.name == "qq"
    assert plugin.ctx.config["access_token"] == "t"
    assert plugin.ctx.config["port"] == 7000
    assert plugin.ctx.config["group_prefix"] == "/"


def test_framework_rejects_missing_access_token() -> None:
    from jarvis_adapter.errors import ConfigError

    manager = PluginManager(include_entry_points=False)
    manager.discover()
    with pytest.raises(ConfigError):
        manager.load("qq", {})
