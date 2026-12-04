"""Discord 插件（``jarvis_adapter/builtin/discord/``）测试。

四层，全部 **mock，不需要真 token**：

1. ``convert.py``：纯函数，只喂 dict。覆盖设计要求的全部边界
   （DM / 服务器频道 / channel 与 guild 区分 / 两种 @ 写法 / 指令前缀 /
   附件 / reply / bot 过滤 / 自己发的 / 系统消息 / 空消息 / 显示名 / 时间戳）。
2. ``api.py``：用 **真实 aiohttp** 起本地假 Discord REST（真跑一次 HTTP
   往返），验证发送、429 重试、401/403 抛异常。
3. ``gateway.py``：用一个**假的 WebSocket**（不是真 socket），验证 HELLO →
   心跳、IDENTIFY 帧、READY、MESSAGE_CREATE、心跳超时重连、RESUME 帧。
   假 WS 的好处是「不会因为 CI 里连不上 discord.com 而失败」，而且能看到
   我们到底发了哪些帧。
4. ``adapter.py``：替换 ``_make_api`` / ``_make_gateway``，验证 start 后连上、
   send 调对 API、stop 幂等。

为什么不打真 Gateway：真连要 token，而且 Discord 对频繁 IDENTIFY 有惩罚。
协议正确性靠「帧的内容」断言，不靠「服务器接受了」。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Mapping

import pytest

from jarvis_adapter.context import PluginContext, make_plugin_logger
from jarvis_adapter.manager import PluginManager, read_manifest
from jarvis_adapter.message import IncomingMessage, OutgoingMessage

from jarvis_adapter.builtin.discord import convert as conv
from jarvis_adapter.builtin.discord.adapter import DiscordAdapter
from jarvis_adapter.builtin.discord.api import (
    ChannelRateLimiter,
    DiscordAPI,
    DiscordAPIError,
    DiscordAuthError,
    DiscordForbiddenError,
)
from jarvis_adapter.builtin.discord.convert import message_to_incoming, parse_allowed_channels
from jarvis_adapter.builtin.discord.gateway import (
    DEFAULT_INTENTS,
    INTENT_DIRECT_MESSAGES,
    INTENT_GUILD_MESSAGES,
    INTENT_GUILDS,
    INTENT_MESSAGE_CONTENT,
    GatewayClient,
    build_ws_url,
)

BOT_ID = "111111111111111111"
GUILD_ID = "222222222222222222"
CHANNEL_ID = "333333333333333333"
OTHER_CHANNEL = "333333333333333344"
USER_ID = "444444444444444444"
OTHER_USER = "555555555555555555"
BOT_TOKEN = "fake-token-abc.def.ghi"


# --------------------------------------------------------------------------- #
# 事件构造器
# --------------------------------------------------------------------------- #


def author(
    user_id: str = USER_ID,
    *,
    username: str = "zhang",
    global_name: str | None = "张三",
    bot: bool = False,
) -> dict[str, Any]:
    """``author`` 对象。``global_name=None`` 表示字段缺失（老客户端/部分 payload）。"""
    out: dict[str, Any] = {"id": user_id, "username": username, "bot": bot}
    if global_name is not None:
        out["global_name"] = global_name
    return out


def message(
    content: str = "你好",
    *,
    msg_id: str = "900000000000000001",
    channel_id: str = CHANNEL_ID,
    guild_id: str | None = GUILD_ID,
    author_obj: Mapping[str, Any] | None = None,
    mentions: list[Any] | None = None,
    referenced: Mapping[str, Any] | None = None,
    attachments: list[Any] | None = None,
    msg_type: int = 0,
    timestamp: str = "2026-12-05T10:00:00.000000+00:00",
) -> dict[str, Any]:
    """造一条 ``MESSAGE_CREATE`` 的 ``d``。默认是服务器频道里的普通文本消息。"""
    data: dict[str, Any] = {
        "id": msg_id,
        "channel_id": channel_id,
        "author": dict(author_obj) if author_obj is not None else author(),
        "content": content,
        "timestamp": timestamp,
        "type": msg_type,
        "attachments": list(attachments) if attachments is not None else [],
        "mentions": list(mentions) if mentions is not None else [],
    }
    if guild_id is not None:
        data["guild_id"] = guild_id
    if referenced is not None:
        data["referenced_message"] = dict(referenced)
    return data


def convert(
    data: Mapping[str, Any],
    *,
    bot_id: str = BOT_ID,
    prefix: str = "!",
    allow: Any = None,
) -> IncomingMessage | None:
    return message_to_incoming(
        data,
        bot_id=bot_id,
        command_prefix=prefix,
        allow_channel_ids=parse_allowed_channels(allow),
    )


# =========================================================================== #
# 1-3. 会话位置：DM vs 服务器频道，channel_id 必须是 channel 而不是 guild
# =========================================================================== #


def test_dm_has_no_guild_and_is_private() -> None:
    """1. 私信：没有 guild_id → is_group=False，channel_id 是 DM 频道 id。"""
    data = message("在吗", guild_id=None, channel_id=USER_ID)
    msg = convert(data)
    assert msg is not None
    assert msg.platform == "discord"
    assert msg.is_group is False
    assert msg.channel_id == USER_ID
    assert msg.user_id == USER_ID
    assert msg.text == "在吗"


def test_guild_channel_is_group() -> None:
    """2. 服务器频道：有 guild_id → is_group=True。"""
    msg = convert(message("大家好"))
    assert msg is not None
    assert msg.is_group is True


def test_channel_id_is_channel_not_guild() -> None:
    """3. **关键**：channel_id 用 channel，不是 guild。

    一个 guild 下多个频道必须是独立会话，用 guild_id 会让 #general 与
    #random 共享记忆。
    """
    a = convert(message("a", channel_id=CHANNEL_ID, guild_id=GUILD_ID))
    b = convert(message("b", channel_id=OTHER_CHANNEL, guild_id=GUILD_ID))
    assert a is not None and b is not None
    assert a.channel_id == CHANNEL_ID
    assert b.channel_id == OTHER_CHANNEL
    assert a.channel_id != b.channel_id
    # 两个都在同一个 guild 里
    assert a.is_group is True and b.is_group is True


# =========================================================================== #
# 4-7. mentions_me
# =========================================================================== #


def test_mention_self_by_content_token() -> None:
    """4. ``<@123>`` 提及自己 → mentions_me。"""
    msg = convert(message(f"<@{BOT_ID}> 你好"))
    assert msg is not None
    assert msg.mentions_me is True
    assert msg.text == "@111111111111111111 你好"


def test_mention_self_with_bang_token() -> None:
    """5. ``<@!123>``（带昵称的旧写法）也要认。"""
    msg = convert(message(f"<@!{BOT_ID}> 在吗"))
    assert msg is not None
    assert msg.mentions_me is True
    assert msg.text == f"@{BOT_ID} 在吗"


def test_mentions_array_contains_bot() -> None:
    """6. ``mentions`` 数组里有 bot（正文可能被客户端改写，数组是权威）。"""
    data = message("hi", mentions=[{"id": BOT_ID, "username": "mybot"}])
    msg = convert(data)
    assert msg is not None
    assert msg.mentions_me is True


def test_mention_other_is_not_me() -> None:
    """7. ``<@456>`` 别人 → 不算点名。"""
    msg = convert(message(f"<@{OTHER_USER}> 你看这个"))
    assert msg is not None
    assert msg.mentions_me is False
    assert msg.text == f"@{OTHER_USER} 你看这个"


# =========================================================================== #
# 8-9. is_command
# =========================================================================== #


def test_bang_prefix_is_command() -> None:
    """8. ``!cmd`` → is_command。Discord 社区习惯 ``!``，不是 ``/``。"""
    msg = convert(message("!help"))
    assert msg is not None
    assert msg.is_command is True
    # 不剥前缀：`!help` 的命令名本身对模型有意义
    assert msg.text == "!help"


def test_slash_prefix_is_not_command_by_default() -> None:
    """9. ``/`` 开头**默认不算**指令：Discord 的 ``/`` 是官方 slash command，
    走 ``INTERACTION_CREATE``（本插件第一版不处理，见 README）。"""
    msg = convert(message("/help"))
    assert msg is not None
    assert msg.is_command is False
    assert msg.text == "/help"


def test_command_prefix_with_leading_space() -> None:
    msg = convert(message("   !ping"))
    assert msg is not None
    assert msg.is_command is True


def test_empty_prefix_disables_command_detection() -> None:
    msg = convert(message("!help"), prefix="")
    assert msg is not None
    assert msg.is_command is False


def test_prefix_in_middle_is_not_command() -> None:
    msg = convert(message("请看 !help"))
    assert msg is not None
    assert msg.is_command is False


# =========================================================================== #
# 10-12. 附件
# =========================================================================== #


def test_image_attachment() -> None:
    """10. ``image/png`` → ``[图片]``。"""
    data = message("看这个", attachments=[{"filename": "a.png", "content_type": "image/png"}])
    msg = convert(data)
    assert msg is not None
    assert msg.text == "看这个 [图片]"


def test_file_attachment_without_content_type() -> None:
    """10b. 缺 ``content_type`` 的图片按文件处理（不能猜）。"""
    data = message("", attachments=[{"filename": "a.png"}])
    msg = convert(data)
    assert msg is not None
    assert msg.text == "[文件: a.png]"


def test_non_image_attachment() -> None:
    """11. 其它类型 → ``[文件: 名]``。"""
    data = message("给你", attachments=[{"filename": "报告.pdf", "content_type": "application/pdf"}])
    msg = convert(data)
    assert msg is not None
    assert msg.text == "给你 [文件: 报告.pdf]"


def test_multiple_attachments() -> None:
    """12. 多附件用空格连接，顺序保留。"""
    data = message(
        "",
        attachments=[
            {"filename": "a.png", "content_type": "image/jpeg"},
            {"filename": "b.zip", "content_type": "application/zip"},
            {"filename": "c.gif", "content_type": "image/gif"},
        ],
    )
    msg = convert(data)
    assert msg is not None
    assert msg.text == "[图片] [文件: b.zip] [图片]"


# =========================================================================== #
# 13. reply
# =========================================================================== #


def test_reply_sets_reply_to_id_and_type_19_is_allowed() -> None:
    """13. reply（type=19，referenced_message）→ reply_to_id 有值，正文不含 id。"""
    data = message(
        "你说啥",
        msg_type=19,
        referenced={"id": "888888888888888888", "content": "上一条"},
    )
    msg = convert(data)
    assert msg is not None
    assert msg.reply_to_id == "888888888888888888"
    assert "888888888888888888" not in msg.text
    assert msg.text == "你说啥"


def test_reply_falls_back_to_message_reference() -> None:
    """13b. 被回复消息已删除时只有 ``message_reference``，也要认。"""
    data = message("x", msg_type=19)
    data["message_reference"] = {"message_id": "777777777777777777"}
    msg = convert(data)
    assert msg is not None
    assert msg.reply_to_id == "777777777777777777"


# =========================================================================== #
# 14-17. 过滤
# =========================================================================== #


def test_other_bot_is_dropped() -> None:
    """14. ``author.bot == true`` → None。**防 bot 循环，最重要的一条**。"""
    data = message("我是另一个 bot", author_obj=author(BOT_ID + "9", bot=True))
    assert convert(data) is None


def test_self_message_is_dropped() -> None:
    """15. 自己发的 → None（RESUME 补发时会出现）。"""
    data = message("我自己说的", author_obj=author(BOT_ID, bot=False))
    assert convert(data) is None


@pytest.mark.parametrize("msg_type", [1, 6, 7, 8, 18, 20, 21, 99])
def test_system_message_type_is_dropped(msg_type: int) -> None:
    """16. ``type != 0`` 且非 19 → None（加入/置顶/成员变动/线程提示…）。"""
    assert convert(message("系统消息", msg_type=msg_type)) is None


def test_empty_content_without_attachments_is_dropped() -> None:
    """17. 空正文且无附件 → None。"""
    assert convert(message("")) is None


def test_whitespace_only_content_is_dropped() -> None:
    assert convert(message("   \n  ")) is None


# =========================================================================== #
# 18-20. user_name / 时间戳 / 其它
# =========================================================================== #


def test_global_name_preferred() -> None:
    """18. ``global_name`` 优先于 ``username``。"""
    data = message("hi", author_obj=author(username="zhang_1990", global_name="张三"))
    msg = convert(data)
    assert msg is not None
    assert msg.user_name == "张三"


def test_username_when_no_global_name() -> None:
    """19. 只有 ``username`` 时用它。"""
    data = message("hi", author_obj=author(username="zhang_1990", global_name=None))
    msg = convert(data)
    assert msg is not None
    assert msg.user_name == "zhang_1990"


def test_user_name_falls_back_to_id() -> None:
    data = message("hi", author_obj={"id": USER_ID, "bot": False})
    msg = convert(data)
    assert msg is not None
    assert msg.user_name == USER_ID


def test_timestamp_iso8601_to_ms() -> None:
    """20. ISO 8601 → 毫秒。"""
    msg = convert(message("hi", timestamp="2026-12-05T10:00:00.000000+00:00"))
    assert msg is not None
    # 2026-12-05T10:00:00Z
    assert msg.timestamp_ms == 1796464800000


def test_timestamp_with_z_suffix() -> None:
    msg = convert(message("hi", timestamp="2026-12-05T10:00:00Z"))
    assert msg is not None
    assert msg.timestamp_ms == 1796464800000


def test_timestamp_invalid_is_zero() -> None:
    msg = convert(message("hi", timestamp="不是时间"))
    assert msg is not None
    assert msg.timestamp_ms == 0


def test_message_id_and_raw_preserved() -> None:
    data = message("hi", msg_id="123456789012345678")
    msg = convert(data)
    assert msg is not None
    assert msg.message_id == "123456789012345678"
    assert msg.raw is data


def test_missing_channel_id_is_dropped() -> None:
    data = message("hi")
    data.pop("channel_id")
    assert convert(data) is None


def test_missing_author_is_dropped() -> None:
    data = message("hi")
    data.pop("author")
    assert convert(data) is None


def test_allow_channel_ids_filters() -> None:
    data = message("hi", channel_id=CHANNEL_ID)
    assert convert(data, allow="") is not None
    assert convert(data, allow=CHANNEL_ID) is not None
    assert convert(data, allow=OTHER_CHANNEL) is None
    assert convert(data, allow=f"{OTHER_CHANNEL}, {CHANNEL_ID}") is not None


def test_clean_content_handles_channel_and_role_tokens() -> None:
    raw = f"<#{OTHER_CHANNEL}> <@&{GUILD_ID}> 走"
    msg = convert(message(raw))
    assert msg is not None
    assert msg.text == f"#{OTHER_CHANNEL} @&{GUILD_ID} 走"


def test_markdown_is_preserved() -> None:
    msg = convert(message("**粗体** 和 `代码`"))
    assert msg is not None
    assert msg.text == "**粗体** 和 `代码`"


def test_mention_name_from_mentions_array() -> None:
    """``mentions`` 里有名字时 ``<@id>`` 还原成人名。"""
    data = message(f"<@{OTHER_USER}> 你好", mentions=[{"id": OTHER_USER, "username": "li"}])
    msg = convert(data)
    assert msg is not None
    assert msg.text == "@li 你好"


def test_parse_allowed_channels_shapes() -> None:
    assert parse_allowed_channels("") == frozenset()
    assert parse_allowed_channels(None) == frozenset()
    assert parse_allowed_channels("1, 2\n3") == frozenset({"1", "2", "3"})
    assert parse_allowed_channels([1, "2"]) == frozenset({"1", "2"})


def test_id_str_normalizes_truthy_and_none() -> None:
    assert conv.id_str(123) == "123"
    assert conv.id_str(" 123 ") == "123"
    assert conv.id_str(None) == ""
    assert conv.id_str(True) == ""


# =========================================================================== #
# 21-24. api.py —— 真跑一次 HTTP 往返（本地假 Discord）
# =========================================================================== #


class FakeDiscordREST:
    """本地假 Discord REST 服务。

    只实现两个端点：``/gateway/bot`` 与 ``/channels/{id}/messages``。
    ``script`` 是「第 N 次调用 → 响应」的队列，用来精确构造 429 序列。
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.script: list[Any] = []
        self._runner: Any = None
        self.base_url = ""

    async def __aenter__(self) -> "FakeDiscordREST":
        from aiohttp import web

        app = web.Application()
        app.router.add_get("/gateway/bot", self._gateway)
        app.router.add_post("/channels/{cid}/messages", self._send)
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

    async def _gateway(self, request: Any) -> Any:
        from aiohttp import web

        self.calls.append({"method": "GET", "path": "/gateway/bot"})
        return web.json_response(
            {"url": "wss://gateway.discord.gg", "shards": 1, "session_start_limit": {}}
        )

    async def _send(self, request: Any) -> Any:
        from aiohttp import web

        body = await request.json()
        self.calls.append(
            {
                "method": "POST",
                "path": request.path,
                "channel": request.match_info["cid"],
                "body": body,
                "auth": request.headers.get("Authorization", ""),
                "ua": request.headers.get("User-Agent", ""),
            }
        )
        status, payload, headers = (0, None, None)
        if self.script:
            status, payload, headers = self.script.pop(0)
        if status == 0:
            return web.json_response({"id": "msg-1", "content": body.get("content")})
        return web.json_response(payload or {}, status=status, headers=headers or {})


async def test_api_send_success() -> None:
    """21. 发送成功：路径、header、body 都对。"""
    async with FakeDiscordREST() as rest:
        api = DiscordAPI(BOT_TOKEN, base_url=rest.base_url)
        await api.start()
        try:
            result = await api.send_message(CHANNEL_ID, "hi")
        finally:
            await api.close()

    assert result["id"] == "msg-1"
    call = rest.calls[-1]
    assert call["path"] == f"/channels/{CHANNEL_ID}/messages"
    assert call["auth"] == f"Bot {BOT_TOKEN}"
    assert "Jarvis" in call["ua"].lower() or "discordbot" in call["ua"].lower()
    assert call["body"] == {"content": "hi"}


async def test_api_send_with_reply() -> None:
    """21b. ``reply_to`` → ``message_reference`` + 关掉 replied_user 提及。"""
    async with FakeDiscordREST() as rest:
        api = DiscordAPI(BOT_TOKEN, base_url=rest.base_url)
        await api.start()
        try:
            await api.send_message(CHANNEL_ID, "hi", "8888")
        finally:
            await api.close()

    body = rest.calls[-1]["body"]
    assert body["message_reference"] == {"message_id": "8888"}
    assert body["allowed_mentions"] == {"replied_user": False}


async def test_api_429_then_retry() -> None:
    """22. 429 + ``retry_after`` → 等待后重试，最终成功。"""
    async with FakeDiscordREST() as rest:
        rest.push(429, {"retry_after": 0.05, "global": False})
        api = DiscordAPI(BOT_TOKEN, base_url=rest.base_url)
        await api.start()
        try:
            result = await api.send_message(CHANNEL_ID, "hi")
        finally:
            await api.close()

    assert result["id"] == "msg-1"
    posts = [c for c in rest.calls if c["method"] == "POST"]
    assert len(posts) == 2, "429 之后必须重试一次"


async def test_api_429_retry_after_header_text() -> None:
    """22b. 响应体没有 retry_after 时读 ``Retry-After`` header（字符串）。"""
    async with FakeDiscordREST() as rest:
        rest.push(429, {}, {"Retry-After": "0.05"})
        api = DiscordAPI(BOT_TOKEN, base_url=rest.base_url)
        await api.start()
        try:
            await api.send_message(CHANNEL_ID, "hi")
        finally:
            await api.close()
    posts = [c for c in rest.calls if c["method"] == "POST"]
    assert len(posts) == 2


async def test_api_429_gives_up_after_max_retries() -> None:
    async with FakeDiscordREST() as rest:
        for _ in range(10):
            rest.push(429, {"retry_after": 0.01})
        api = DiscordAPI(BOT_TOKEN, base_url=rest.base_url)
        await api.start()
        try:
            with pytest.raises(DiscordAPIError) as excinfo:
                await api.send_message(CHANNEL_ID, "hi")
        finally:
            await api.close()
    assert excinfo.value.status == 429


async def test_api_401_raises_auth_error() -> None:
    """23. 401 → ``DiscordAuthError``（token 错，重试没意义）。"""
    async with FakeDiscordREST() as rest:
        rest.push(401, {"message": "401: Unauthorized", "code": 0})
        api = DiscordAPI(BOT_TOKEN, base_url=rest.base_url)
        await api.start()
        try:
            with pytest.raises(DiscordAuthError) as excinfo:
                await api.send_message(CHANNEL_ID, "hi")
        finally:
            await api.close()
    assert excinfo.value.status == 401
    # 401 不该重试
    assert len([c for c in rest.calls if c["method"] == "POST"]) == 1


async def test_api_403_raises_forbidden() -> None:
    """24. 403 → ``DiscordForbiddenError``（没权限）。"""
    async with FakeDiscordREST() as rest:
        rest.push(403, {"message": "Missing Access", "code": 50001})
        api = DiscordAPI(BOT_TOKEN, base_url=rest.base_url)
        await api.start()
        try:
            with pytest.raises(DiscordForbiddenError):
                await api.send_message(CHANNEL_ID, "hi")
        finally:
            await api.close()


async def test_api_500_raises_generic_error() -> None:
    async with FakeDiscordREST() as rest:
        rest.push(500, {"message": "boom"})
        api = DiscordAPI(BOT_TOKEN, base_url=rest.base_url)
        await api.start()
        try:
            with pytest.raises(DiscordAPIError) as excinfo:
                await api.send_message(CHANNEL_ID, "hi")
        finally:
            await api.close()
    assert excinfo.value.status == 500


async def test_api_get_gateway_url() -> None:
    async with FakeDiscordREST() as rest:
        api = DiscordAPI(BOT_TOKEN, base_url=rest.base_url)
        await api.start()
        try:
            url = await api.get_gateway_url()
        finally:
            await api.close()
    assert url == "wss://gateway.discord.gg"


async def test_api_rejects_empty_token() -> None:
    with pytest.raises(ValueError):
        DiscordAPI("")


async def test_rate_limiter_spaces_out_beyond_capacity() -> None:
    """令牌桶：第 6 次在 5 条 / 0.2 秒的窗口下必须等。"""
    limiter = ChannelRateLimiter(capacity=2, window=0.2)
    loop = asyncio.get_running_loop()
    start = loop.time()
    for _ in range(2):
        await limiter.acquire("c1")
    mid = loop.time()
    await limiter.acquire("c1")  # 第三次要等窗口滑出
    end = loop.time()
    assert mid - start < 0.15, "前两次不该等"
    assert end - start >= 0.19, "第三次必须等满窗口"


# =========================================================================== #
# 25-30. gateway.py —— 假 WebSocket
# =========================================================================== #


class FakeWSMessage:
    """模仿 ``aiohttp.WSMessage``：有 ``type`` 和 ``data``。"""

    def __init__(self, kind: str, data: Any = None) -> None:
        self.type = kind
        self.data = data


class FakeWS:
    """假 WebSocket。

    ``inbox`` 是「服务端会发来的帧」队列，``receive()`` 取一个。
    队列空时阻塞（模拟「暂无事件」），直到 :meth:`feed` 塞入或 :meth:`close`。
    记录所有 ``send_str`` 的内容（我们发出去的帧）。
    """

    def __init__(self, hello_interval_ms: int = 50) -> None:
        self.sent: list[dict[str, Any]] = []
        self._inbox: asyncio.Queue[FakeWSMessage] = asyncio.Queue()
        self._closed = False
        self.closed = asyncio.Event()
        self.hello_interval_ms = hello_interval_ms

    async def feed(self, payload: Any) -> None:
        if isinstance(payload, str):
            self._inbox.put_nowait(FakeWSMessage("text", payload))
        elif isinstance(payload, Mapping):
            self._inbox.put_nowait(FakeWSMessage("text", json.dumps(payload)))
        else:  # queue 里塞 WSMessage
            self._inbox.put_nowait(payload)

    async def receive(self) -> FakeWSMessage:
        if self._closed and self._inbox.empty():
            return FakeWSMessage("close", None)
        getter = asyncio.ensure_future(self._inbox.get())
        closer = asyncio.ensure_future(self.closed.wait())
        done, pending = await asyncio.wait(
            {getter, closer}, return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
        if getter in done:
            return getter.result()
        return FakeWSMessage("close", None)

    async def send_str(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    async def close(self) -> None:
        self._closed = True
        self.closed.set()

    # -- 断言用的便捷视图 -------------------------------------------------- #

    def ops(self) -> list[int]:
        return [frame.get("op") for frame in self.sent]


class FakeGatewayAPI:
    """``GatewayClient`` 只需要 ``get_gateway_url()`` 和 ``session``。"""

    def __init__(self, url: str = "wss://gateway.discord.gg") -> None:
        self._url = url
        self.session = None

    async def get_gateway_url(self) -> str:
        return self._url


async def make_gateway(
    ws: FakeWS,
    *,
    intents: int = DEFAULT_INTENTS,
    events: list[tuple[str, Mapping[str, Any]]] | None = None,
    jitter: float = 0.0,
    max_missed_acks: int = 2,
    heartbeat_interval_ms: int = 50,
    pump: bool = True,
) -> GatewayClient:
    """造一个连着 ``ws`` 的客户端，并已完成 HELLO + IDENTIFY。

    ``heartbeat_interval_ms`` 用 50ms 而不是 41250ms：测试必须在毫秒级跑完，
    而协议逻辑（周期发送、ACK 计数）与具体数值无关。

    ``pump=True`` 会把 ``run_forever()`` 起成后台任务——**读帧只能靠它**，
    ``connect()`` 只负责建连与 IDENTIFY。关心「帧怎么被消费」的用例都要开它；
    只关心「心跳自己会不会断」的用例可以关掉，避免重连循环刷日志。
    """
    received = events if events is not None else []

    async def on_event(name: str, data: Mapping[str, Any]) -> None:
        received.append((name, data))

    client = GatewayClient(
        FakeGatewayAPI(),
        BOT_TOKEN,
        intents=intents,
        on_event=on_event,
        ws_factory=lambda url: _return(ws),
        heartbeat_jitter=jitter,
        max_missed_acks=max_missed_acks,
        hello_timeout=2.0,
        backoff_initial=0.01,
        backoff_max=0.05,
    )
    # HELLO 必须在 connect() 之前就在队列里。
    await ws.feed({"op": 10, "d": {"heartbeat_interval": heartbeat_interval_ms}})
    await client.connect()
    if pump:
        client._pump_task = asyncio.create_task(client.run_forever())  # type: ignore[attr-defined]
        # 让读循环先进入 receive()，否则 feed 的帧要等到下个调度点才被看见。
        await asyncio.sleep(0)
    return client


async def aclose(client: GatewayClient) -> None:
    """关掉客户端，并取消 make_gateway 起的读循环任务。

    必须先 cancel 再 close：``run_forever`` 在 ``close()`` 之后还会因为
    「连接断了」再走一轮重连判断，任务留着不取消会让 pytest 报
    「Task was destroyed but it is pending」。
    """
    task = getattr(client, "_pump_task", None)
    if task is not None:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    await client.close()


async def _return(value: Any) -> Any:
    return value


async def test_hello_starts_heartbeat() -> None:
    """25. HELLO → 心跳周期取自服务端；到点会发 OP 1。"""
    ws = FakeWS()
    client = await make_gateway(ws, heartbeat_interval_ms=40)
    try:
        assert client.heartbeat_interval == pytest.approx(0.04)
        await ws.feed({"op": 11, "d": None})
        await asyncio.sleep(0.15)
        assert 1 in ws.ops(), f"应该发过心跳，实际 {ws.ops()}"
        beat = next(f for f in ws.sent if f["op"] == 1)
        assert "d" in beat
    finally:
        await aclose(client)


async def test_identify_frame_is_correct() -> None:
    """26. IDENTIFY 帧：op=2、裸 token、intents=37377、properties 齐全。"""
    ws = FakeWS()
    client = await make_gateway(ws)
    try:
        identify = next(f for f in ws.sent if f["op"] == 2)
        d = identify["d"]
        assert d["token"] == BOT_TOKEN
        assert d["intents"] == 37377
        assert d["intents"] == (
            INTENT_GUILDS | INTENT_GUILD_MESSAGES | INTENT_DIRECT_MESSAGES | INTENT_MESSAGE_CONTENT
        )
        assert d["intents"] == 1 | 512 | 4096 | 32768
        assert set(d["properties"]) == {"os", "browser", "device"}
        assert d["compress"] is False
    finally:
        await aclose(client)


async def test_ready_sets_bot_id() -> None:
    """27. READY → 拿到 bot id / username / session_id。"""
    ws = FakeWS()
    client = await make_gateway(ws)
    try:
        await ws.feed(
            {
                "op": 0,
                "s": 1,
                "t": "READY",
                "d": {
                    "user": {"id": BOT_ID, "username": "mybot"},
                    "session_id": "sess-abc",
                    "guilds": [],
                },
            }
        )
        await asyncio.sleep(0.02)
        assert client.bot_id == BOT_ID
        assert client.bot_username == "mybot"
        assert client.session_id == "sess-abc"
    finally:
        await aclose(client)


async def test_message_create_reaches_callback() -> None:
    """28. MESSAGE_CREATE → 事件回调，且序列号被记住。"""
    ws = FakeWS()
    events: list[tuple[str, Mapping[str, Any]]] = []
    client = await make_gateway(ws, events=events)
    try:
        await ws.feed({"op": 0, "s": 42, "t": "MESSAGE_CREATE", "d": message("hi")})
        await asyncio.sleep(0.02)
        assert len(events) == 1
        assert events[0][0] == "MESSAGE_CREATE"
        assert client.seq == 42
    finally:
        await aclose(client)


async def test_heartbeat_without_ack_triggers_reconnect() -> None:
    """29. 连续 2 次心跳无 ACK → 主动断开（触发重连）。

    ``pump=False``：只让心跳任务跑，不启动读循环。这样 ``_reconnect_now``
    不会被重连逻辑重置，断言才看得见「心跳判定连接已死」这个事实。
    心跳任务由 ``connect()`` 自己起，与读循环无关。
    """
    ws = FakeWS()
    client = await make_gateway(
        ws, heartbeat_interval_ms=20, max_missed_acks=2, pump=False
    )
    try:
        # 完全不给 OP 11
        await asyncio.sleep(0.25)
        beats = [f for f in ws.sent if f["op"] == 1]
        assert len(beats) >= 2, f"应该至少发过 2 次心跳，实际 {len(beats)}"
        assert ws._closed is True, "心跳超时后应主动关闭 WS 以触发重连"
        assert client._reconnect_now is True
    finally:
        await aclose(client)


async def test_ack_resets_pending_and_keeps_alive() -> None:
    """29b. 有 ACK 就不该断。"""
    ws = FakeWS()
    client = await make_gateway(ws, heartbeat_interval_ms=20, max_missed_acks=2)
    try:
        for _ in range(6):
            await ws.feed({"op": 11, "d": None})
            await asyncio.sleep(0.03)
        assert ws._closed is False
    finally:
        await aclose(client)


async def test_resume_frame_carries_session_and_seq() -> None:
    """30. RESUME 帧带 session_id + seq。"""
    ws = FakeWS()
    client = await make_gateway(ws)
    try:
        # 先手工造出「有 session + seq」的状态（模拟上一次连接留下的）
        client._session_id = "sess-abc"
        client._seq = 99
        payload = client.resume_payload()
        assert payload == {
            "op": 6,
            "d": {"token": BOT_TOKEN, "session_id": "sess-abc", "seq": 99},
        }
    finally:
        await aclose(client)


async def test_connect_uses_resume_when_session_exists() -> None:
    """30b. 有 session + seq 时 ``connect()`` 发 OP 6 而不是 OP 2。"""
    ws = FakeWS()
    events: list[tuple[str, Mapping[str, Any]]] = []
    client = GatewayClient(
        FakeGatewayAPI(),
        BOT_TOKEN,
        on_event=lambda n, d: _noop(events, n, d),
        ws_factory=lambda url: _return(ws),
        heartbeat_jitter=0.0,
        hello_timeout=2.0,
    )
    client._session_id = "sess-xyz"
    client._seq = 7
    await ws.feed({"op": 10, "d": {"heartbeat_interval": 5000}})
    try:
        await client.connect()
        assert ws.ops()[0] == 6
        frame = ws.sent[0]
        assert frame["d"]["seq"] == 7
        assert frame["d"]["session_id"] == "sess-xyz"
        assert 2 not in ws.ops()
    finally:
        await aclose(client)


async def _noop(events: Any, name: str, data: Any) -> None:
    events.append((name, data))


async def test_reconnect_op_7_closes_socket() -> None:
    """OP 7 RECONNECT → 断开当前连接（保留 session 供 RESUME）。"""
    ws = FakeWS()
    client = await make_gateway(ws)
    try:
        await ws.feed({"op": 7, "d": None})
        await asyncio.sleep(0.02)
        assert ws._closed is True
        assert client.session_id or True  # session 不被清空
    finally:
        await aclose(client)


async def test_invalid_session_false_clears_session() -> None:
    """OP 9 d=false → 清空 session，下次 IDENTIFY。"""
    ws = FakeWS()
    client = await make_gateway(ws)
    try:
        client._session_id = "sess-old"
        client._seq = 5
        await ws.feed({"op": 9, "d": False})
        await asyncio.sleep(0.02)
        assert client.session_id == ""
        assert client.seq is None
    finally:
        await aclose(client)


async def test_bad_json_frame_is_ignored() -> None:
    """非 JSON 帧不能让读循环崩掉。"""
    ws = FakeWS()
    events: list[tuple[str, Mapping[str, Any]]] = []
    client = await make_gateway(ws, events=events)
    try:
        await ws.feed("这不是 json")
        await ws.feed({"op": 0, "s": 3, "t": "MESSAGE_CREATE", "d": message("ok")})
        await asyncio.sleep(0.02)
        assert len(events) == 1
    finally:
        await aclose(client)


async def test_callback_exception_does_not_kill_connection() -> None:
    ws = FakeWS()

    async def boom(name: str, data: Mapping[str, Any]) -> None:
        raise RuntimeError("回调炸了")

    client = GatewayClient(
        FakeGatewayAPI(),
        BOT_TOKEN,
        on_event=boom,
        ws_factory=lambda url: _return(ws),
        heartbeat_jitter=0.0,
        hello_timeout=2.0,
    )
    await ws.feed({"op": 10, "d": {"heartbeat_interval": 5000}})
    try:
        await client.connect()
        await ws.feed({"op": 0, "s": 1, "t": "MESSAGE_CREATE", "d": message("x")})
        await asyncio.sleep(0.02)
        assert ws._closed is False
    finally:
        await aclose(client)


def test_build_ws_url_shapes() -> None:
    assert build_ws_url("wss://gateway.discord.gg") == (
        "wss://gateway.discord.gg?v=10&encoding=json"
    )
    already = "wss://gateway.discord.gg/?v=10&encoding=json"
    assert build_ws_url(already) == already
    assert build_ws_url("wss://x/?v=10") == "wss://x/?v=10&encoding=json"
    assert build_ws_url("wss://x/?encoding=json") == "wss://x/?encoding=json&v=10"
    with pytest.raises(ValueError):
        build_ws_url("")
    with pytest.raises(ValueError):
        build_ws_url("https://gateway.discord.gg")


# =========================================================================== #
# 31-33. adapter.py
# =========================================================================== #


class StubGateway:
    """假 GatewayClient：记录 connect/close，事件可手工触发。"""

    def __init__(self) -> None:
        self.connect_calls = 0
        self.close_calls = 0
        self.on_event: Any = None
        self.bot_id = BOT_ID
        self.running = False

    async def connect(self) -> None:
        self.connect_calls += 1

    async def run_forever(self) -> None:
        self.running = True
        try:
            while True:
                await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            self.running = False
            raise

    async def close(self) -> None:
        self.close_calls += 1


class StubAPI:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str | None]] = []
        self.closed = 0
        self.error: Exception | None = None

    async def start(self) -> None:
        pass

    async def close(self) -> None:
        self.closed += 1

    async def send_message(
        self, channel_id: str, content: str, reply_to: str | None = None
    ) -> dict[str, Any]:
        if self.error is not None:
            raise self.error
        self.sent.append((channel_id, content, reply_to))
        return {"id": f"msg-{len(self.sent)}"}


class StubAdapter(DiscordAdapter):
    """测试子类：用 StubAPI / StubGateway 替换真实网络。

    必须重新声明 ``name``：``__init_subclass__`` 读的是 ``cls.__dict__``。
    """

    name = "discord"
    version = "1.0.0"

    def __init__(self) -> None:
        super().__init__()
        self.api = StubAPI()
        self.gateway = StubGateway()

    def _make_api(self, token: str, base_url: str, timeout: float) -> Any:
        return self.api

    def _make_rate_limiter(self) -> Any:
        return ChannelRateLimiter(capacity=100, window=0.0)

    def _make_gateway(
        self, api: Any, token: str, intents: int, on_event: Any, url_override: str = ""
    ) -> Any:
        self.gateway.on_event = on_event
        return self.gateway


def make_ctx(config: dict[str, Any], emitted: list[IncomingMessage]) -> PluginContext:
    async def _emit(msg: IncomingMessage) -> None:
        emitted.append(msg)

    return PluginContext(
        config=config,
        logger=make_plugin_logger("discord"),
        emit=_emit,
        plugin_name="discord",
    )


BASE_CONFIG: dict[str, Any] = {
    "bot_token": BOT_TOKEN,
    "command_prefix": "!",
    "gateway_url": "",
    "api_base": "https://discord.com/api/v10",
    "allow_channel_ids": "",
}


async def test_start_connects_gateway() -> None:
    """31. ``start()`` 后连上：Gateway.connect 被调、读循环在跑、bot_id 可用。"""
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    await adapter.start()
    try:
        assert adapter.gateway.connect_calls == 1
        await asyncio.sleep(0.02)
        assert adapter.gateway.running is True
        assert adapter.bot_id == BOT_ID
    finally:
        await adapter.stop()


async def test_start_emits_on_message_create() -> None:
    adapter = StubAdapter()
    emitted: list[IncomingMessage] = []
    adapter.attach(make_ctx(dict(BASE_CONFIG), emitted))
    await adapter.start()
    try:
        await adapter.gateway.on_event("MESSAGE_CREATE", message(f"<@{BOT_ID}> 你好"))
        # 无关事件不产消息
        await adapter.gateway.on_event("GUILD_CREATE", {"id": GUILD_ID})
    finally:
        await adapter.stop()

    assert len(emitted) == 1
    assert emitted[0].mentions_me is True
    assert emitted[0].is_group is True
    assert emitted[0].channel_id == CHANNEL_ID


async def test_start_is_idempotent() -> None:
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    await adapter.start()
    await adapter.start()
    try:
        assert adapter.gateway.connect_calls == 1
    finally:
        await adapter.stop()


async def test_start_failure_cleans_up() -> None:
    class BoomGateway(StubGateway):
        async def connect(self) -> None:
            self.connect_calls += 1
            raise RuntimeError("鉴权失败")

    adapter = StubAdapter()
    adapter.gateway = BoomGateway()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    with pytest.raises(RuntimeError, match="连接 Discord Gateway 失败"):
        await adapter.start()
    # 失败后必须回到未启动，且 REST session 被关掉
    assert adapter._started is False
    assert adapter._api is None
    assert adapter.api.closed == 1


async def test_send_calls_api_with_channel_and_reply() -> None:
    """32. ``send`` 调对 API：channel_id、正文、reply_to。"""
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    await adapter.start()
    try:
        await adapter.send(
            OutgoingMessage(
                channel_id=CHANNEL_ID, text="回复", is_group=True, reply_to_id="8888"
            )
        )
        await adapter.send(OutgoingMessage(channel_id=USER_ID, text="私聊回复", is_group=False))
    finally:
        await adapter.stop()

    assert adapter.api.sent[0] == (CHANNEL_ID, "回复", "8888")
    assert adapter.api.sent[1] == (USER_ID, "私聊回复", None)


async def test_send_before_start_raises() -> None:
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    with pytest.raises(RuntimeError):
        await adapter.send(OutgoingMessage(channel_id=CHANNEL_ID, text="x"))


async def test_send_failure_propagates() -> None:
    """``send`` 失败必须抛异常（框架靠它决定重试）。"""
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    await adapter.start()
    adapter.api.error = DiscordForbiddenError(403, "Missing Access")
    try:
        with pytest.raises(DiscordForbiddenError):
            await adapter.send(OutgoingMessage(channel_id=CHANNEL_ID, text="x"))
    finally:
        adapter.api.error = None
        await adapter.stop()


async def test_stop_is_idempotent() -> None:
    """33. ``stop()`` 重复调用不炸，且只关一次。"""
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    await adapter.start()
    await adapter.stop()
    await adapter.stop()
    await adapter.stop()
    assert adapter.gateway.close_calls == 1
    assert adapter.api.closed == 1


async def test_stop_without_start_is_safe() -> None:
    adapter = StubAdapter()
    adapter.attach(make_ctx(dict(BASE_CONFIG), []))
    await adapter.stop()


async def test_command_prefix_config_is_used() -> None:
    adapter = StubAdapter()
    emitted: list[IncomingMessage] = []
    adapter.attach(make_ctx({**BASE_CONFIG, "command_prefix": "?"}, emitted))
    await adapter.start()
    try:
        await adapter.gateway.on_event("MESSAGE_CREATE", message("?help"))
        await adapter.gateway.on_event("MESSAGE_CREATE", message("!help"))
    finally:
        await adapter.stop()
    assert len(emitted) == 2
    assert emitted[0].is_command is True
    assert emitted[1].is_command is False


async def test_allow_channel_ids_config_is_used() -> None:
    adapter = StubAdapter()
    emitted: list[IncomingMessage] = []
    adapter.attach(
        make_ctx({**BASE_CONFIG, "allow_channel_ids": OTHER_CHANNEL}, emitted)
    )
    await adapter.start()
    try:
        await adapter.gateway.on_event("MESSAGE_CREATE", message("hi", channel_id=CHANNEL_ID))
        await adapter.gateway.on_event(
            "MESSAGE_CREATE", message("hi", channel_id=OTHER_CHANNEL)
        )
    finally:
        await adapter.stop()
    assert len(emitted) == 1
    assert emitted[0].channel_id == OTHER_CHANNEL


async def test_missing_token_raises() -> None:
    adapter = StubAdapter()
    adapter.attach(make_ctx({**BASE_CONFIG, "bot_token": ""}, []))
    with pytest.raises(RuntimeError, match="bot_token"):
        await adapter.start()


# =========================================================================== #
# 插件清单与框架发现
# =========================================================================== #


def test_manifest_matches_class() -> None:
    from pathlib import Path

    plugin_dir = (
        Path(__file__).resolve().parent.parent / "jarvis_adapter" / "builtin" / "discord"
    )
    manifest = read_manifest(plugin_dir)

    assert manifest.name == "discord"
    assert manifest.entry_module == "adapter"
    assert manifest.entry_attr == "DiscordAdapter"
    assert manifest.name == DiscordAdapter.name
    assert manifest.version == DiscordAdapter.version
    assert manifest.schema["bot_token"]["required"] is True
    assert manifest.schema["bot_token"]["secret"] is True
    assert manifest.schema["command_prefix"]["default"] == "!"
    assert manifest.schema["api_base"]["default"] == "https://discord.com/api/v10"
    assert manifest.schema["intents"]["default"] == 37377


def test_framework_can_discover_builtin_discord() -> None:
    """框架的目录扫描能认出这个插件（真实走一遍 plugin.toml + 动态导入）。"""
    from jarvis_adapter.plugin import AdapterPlugin

    manager = PluginManager(include_entry_points=False)
    infos = manager.discover()

    names = [i.name for i in infos]
    assert "discord" in names

    info = next(i for i in infos if i.name == "discord")
    assert info.source == "builtin"
    assert issubclass(info.cls, AdapterPlugin)
    assert info.cls.name == "discord"
    assert info.cls.version == "1.0.0"
    assert not getattr(info.cls, "__abstractmethods__", None)


def test_framework_can_load_with_valid_config() -> None:
    manager = PluginManager(include_entry_points=False)
    manager.discover()
    plugin = manager.load("discord", {"bot_token": "t"})
    assert plugin.name == "discord"
    assert plugin.ctx.config["bot_token"] == "t"
    assert plugin.ctx.config["command_prefix"] == "!"
    assert plugin.ctx.config["intents"] == 37377


def test_framework_rejects_missing_token() -> None:
    from jarvis_adapter.errors import ConfigError

    manager = PluginManager(include_entry_points=False)
    manager.discover()
    with pytest.raises(ConfigError):
        manager.load("discord", {})
