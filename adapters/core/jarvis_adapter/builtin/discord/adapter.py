"""DiscordAdapter：Discord Bot 适配器插件。

职责边界（框架 vs 插件）
----------------------
框架负责：要不要回（Router）、会话 id（Session）、调 Jarvis（Brain）、长回复分段。
**插件只管三件事**：连上 Discord Gateway、把 ``MESSAGE_CREATE`` 转成
:class:`IncomingMessage`、把 :class:`OutgoingMessage` 用 REST 发出去。

所以本文件里**没有**任何「群里要不要回」「前缀怎么判」的业务判断——那些已经
在 ``convert.py`` 里算成布尔标记了，剩下由框架决定。

两条连接
--------
Discord 的收发走**两个通道**，这与 QQ（OneBot 一个 WS 全包）不同：

::

    收：wss://gateway.discord.gg  ← GatewayClient（长连接、心跳、补发）
    发：https://discord.com/api/v10/channels/{id}/messages  ← DiscordAPI

为什么不把发送也塞进 Gateway：Discord 的 WS **只推不收**（除了心跳与 IDENTIFY
这类控制帧）。发消息必须走 REST。好处是「发送失败」与「连接断开」互不牵连：
网关卡住时 REST 照样能发，REST 被限流时收消息也不受影响。

启动不阻塞
----------
``start()`` 里 ``await gateway.connect()`` 只做「建连 + 等 HELLO + 发 IDENTIFY」，
不等 READY（大公会的 READY 可能几十 MB，等它会拖住整个进程启动）。
读循环丢进 ``asyncio.create_task``，``start()`` 立刻返回。

为什么 start 里要 await connect 而不是全靠 run_forever
----------------------------------------------------
如果全都丢给后台任务，``start()`` 会「成功」返回，而 token 错这种问题要等到
几秒后才在日志里出现——运维看到的是「插件启动了但没反应」，很难定位。
先同步连一次，让 401/4004 这类**启动期就能发现**的错误直接抛出来。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, Mapping

from jarvis_adapter.message import OutgoingMessage
from jarvis_adapter.plugin import AdapterPlugin

from .api import (
    DEFAULT_API_BASE,
    ChannelRateLimiter,
    DiscordAPI,
    DiscordAPIError,
)
from .convert import PLATFORM, message_to_incoming, parse_allowed_channels
from .gateway import DEFAULT_INTENTS, GatewayClient

logger = logging.getLogger(__name__)

#: ``stop()`` 等后台任务收尾的上限（秒）。
#:
#: 框架给 ``stop()`` 5 秒总预算，这里必须更小——否则框架超时会把我们 cancel，
#: 我们反而没机会把 WS 关干净（aiohttp 会打 "Unclosed client session"）。
_SHUTDOWN_GRACE_SECONDS = 3.0

#: 本插件关心的 Gateway 事件。其余（GUILD_CREATE、PRESENCE_UPDATE…）直接忽略，
#: 不进回调——大公会每秒可能有上百个这类事件，过滤在最前面最省。
_WANTED_EVENTS = frozenset({"MESSAGE_CREATE"})


class DiscordAdapter(AdapterPlugin):
    """Discord Bot 适配器（Gateway 收 + REST 发）。"""

    name = "discord"
    version = "1.0.0"
    description = "Discord Bot 适配器"

    def __init__(self) -> None:
        super().__init__()
        self._api: DiscordAPI | None = None
        self._gateway: GatewayClient | None = None
        self._read_task: asyncio.Task[Any] | None = None
        self._started = False

        #: 从配置解析出来的运行期参数（``start()`` 里填）。
        self._command_prefix = "!"
        self._allow_channels: frozenset[str] = frozenset()

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #

    def _make_api(self, token: str, base_url: str, timeout: float) -> DiscordAPI:
        """构造 REST 客户端。单独一个方法是为了让测试整段替换掉。"""
        return DiscordAPI(
            token,
            base_url=base_url,
            timeout=timeout,
            rate_limiter=self._make_rate_limiter(),
        )

    def _make_rate_limiter(self) -> ChannelRateLimiter:
        """每频道令牌桶。默认 5 条 / 5 秒，与 Discord 官方口径一致。"""
        return ChannelRateLimiter(capacity=5, window=5.0)

    def _make_gateway(
        self,
        api: DiscordAPI,
        token: str,
        intents: int,
        on_event: Callable[[str, Mapping[str, Any]], Awaitable[None]],
        url_override: str = "",
    ) -> GatewayClient:
        """构造 Gateway 客户端。同样留给测试替换。"""
        return GatewayClient(
            api,
            token,
            intents=intents,
            on_event=on_event,
            url_override=url_override,
        )

    async def start(self) -> None:
        """建 REST session → 连 Gateway → 起读循环。**不阻塞**。"""
        if self._started:
            self.ctx.logger.debug("已启动，忽略重复 start")
            return

        cfg = self.ctx.config
        token = str(cfg.get("bot_token", "") or "").strip()
        if not token:
            # 框架的 config_schema 已经挡过 required，这里是双保险：
            # 万一有人绕过校验（比如直接 attach 一个空 config）也要报清楚。
            raise RuntimeError("Discord 适配器缺少 bot_token")

        base_url = str(cfg.get("api_base", DEFAULT_API_BASE) or DEFAULT_API_BASE)
        timeout = float(cfg.get("request_timeout_seconds", 10.0) or 10.0)
        self._command_prefix = str(cfg.get("command_prefix", "!") or "")
        self._allow_channels = parse_allowed_channels(cfg.get("allow_channel_ids"))
        intents = int(cfg.get("intents", DEFAULT_INTENTS) or DEFAULT_INTENTS)

        # gateway_url 非空时覆盖自动发现（自建网关 / 测试用假 Gateway）。
        gateway_override = str(cfg.get("gateway_url", "") or "").strip()

        api = self._make_api(token, base_url, timeout)
        await api.start()
        self._api = api

        gateway = self._make_gateway(
            api, token, intents, self._on_gateway_event, gateway_override
        )
        self._gateway = gateway

        try:
            await gateway.connect()
        except BaseException as exc:
            # 启动失败要回到「未启动」：框架可能重试，也可能只是记日志，
            # 但绝不能留下一个半开的 session（那会让进程退出时报警告）。
            self._api = None
            self._gateway = None
            await api.close()
            raise RuntimeError(
                f"连接 Discord Gateway 失败: {type(exc).__name__}: {exc}"
            ) from exc

        self._read_task = asyncio.create_task(
            gateway.run_forever(), name="discord-gateway"
        )
        self._read_task.add_done_callback(self._on_read_done)

        self._started = True
        self.ctx.logger.info(
            "Discord 适配器已启动（intents=%d，前缀=%r，频道过滤=%s）",
            intents,
            self._command_prefix,
            ",".join(sorted(self._allow_channels)) or "全部",
        )
        if not (intents & (1 << 15)):
            # 这一条太常见又太隐蔽，必须在启动日志里喊出来。
            self.ctx.logger.warning(
                "intents 未包含 MESSAGE_CONTENT（32768）：所有消息的正文都会是空的。"
                "请在 Discord Developer Portal → Bot → Privileged Gateway Intents 开启"
            )

    def _on_read_done(self, task: asyncio.Task[Any]) -> None:
        """读循环结束时的日志。

        正常 ``stop()`` 是 CancelledError，不报。只有「没在停止却挂了」才 ERROR。
        """
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            return
        if self._started:
            try:
                self.ctx.logger.error("Gateway 读循环意外退出: %s", exc)
            except RuntimeError:
                logger.error("Gateway 读循环意外退出（插件已停止）: %s", exc)

    async def stop(self) -> None:
        """关 Gateway + REST。**幂等**：重复调用不发第二次关闭。"""
        # 先把状态摘干净：即使下面 await 被 cancel，实例也已经是「未启动」。
        task = self._read_task
        gateway = self._gateway
        api = self._api
        self._read_task = None
        self._gateway = None
        self._api = None
        self._started = False

        if gateway is not None:
            try:
                await gateway.close()
            except Exception:
                logger.debug("关闭 Gateway 时抛异常（忽略）", exc_info=True)

        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(task, _SHUTDOWN_GRACE_SECONDS)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
            except Exception:
                logger.debug("读循环退出时抛异常（已忽略）", exc_info=True)

        if api is not None:
            try:
                await api.close()
            except Exception:
                logger.debug("关闭 REST session 时抛异常（忽略）", exc_info=True)

    # ------------------------------------------------------------------ #
    # 收消息
    # ------------------------------------------------------------------ #

    @property
    def bot_id(self) -> str:
        """bot 自己的用户 id（READY 之后才有值）。"""
        gateway = self._gateway
        return gateway.bot_id if gateway is not None else ""

    async def _on_gateway_event(
        self, event: str, data: Mapping[str, Any]
    ) -> None:
        """Gateway 事件 → ``IncomingMessage`` → 交给框架。

        只有 ``MESSAGE_CREATE`` 会产生消息。其余事件（含 READY/RESUMED）
        最多打一条 DEBUG——它们对「要不要回」没有意义。
        """
        if event not in _WANTED_EVENTS:
            return

        try:
            bot_id = self.bot_id
            msg = message_to_incoming(
                data,
                bot_id=bot_id,
                command_prefix=self._command_prefix,
                allow_channel_ids=self._allow_channels,
            )
            if msg is None:
                return
            await self.emit(msg)
        except asyncio.CancelledError:
            raise
        except Exception:
            # 一条脏消息不能让整条读循环崩掉（崩了就断线重连，反复几次会被
            # Discord 判成异常客户端）。GatewayClient 已经包了一层，这里再包
            # 一层是为了保住 ``convert`` 的异常不被误判成连接错误。
            self.ctx.logger.exception("处理 MESSAGE_CREATE 失败（连接保持）")

    # ------------------------------------------------------------------ #
    # 发消息
    # ------------------------------------------------------------------ #

    async def send(self, msg: OutgoingMessage) -> None:
        """把一段回复发出去。

        失败**必须抛异常**——框架会重试一次，两次都失败才放弃这条分段。
        这里不吞异常是刻意的：静默失败会让用户以为「模型没回」，
        而实际是发送侧的问题。

        ``is_group`` 在 Discord 侧**不需要**区分：REST 端点都是
        ``POST /channels/{id}/messages``，服务器频道和私信频道都走同一条。
        这个字段是给框架的 Router 用的，插件只要 ``channel_id``。
        """
        api = self._api
        if api is None:
            raise RuntimeError("Discord 适配器未启动或已停止，无法发送")

        channel_id = str(msg.channel_id or "").strip()
        if not channel_id:
            raise ValueError(f"OutgoingMessage.channel_id 非法: {msg.channel_id!r}")

        try:
            result = await api.send_message(
                channel_id, msg.text, msg.reply_to_id or None
            )
        except DiscordAPIError:
            # 原样抛：``DiscordAuthError`` / ``DiscordForbiddenError`` 带着
            # status 和 body，框架日志里能直接看出「是 token 错还是没权限」。
            raise

        self.ctx.logger.debug(
            "已发送 channel=%s group=%s len=%d message_id=%s",
            channel_id,
            msg.is_group,
            len(msg.text),
            result.get("id", "-") if isinstance(result, Mapping) else "-",
        )


__all__ = ["PLATFORM", "DiscordAdapter"]
