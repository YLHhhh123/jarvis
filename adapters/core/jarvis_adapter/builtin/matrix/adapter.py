"""MatrixAdapter：Matrix Client-Server API 适配器插件。

职责边界（框架 vs 插件）
----------------------
框架负责：要不要回（Router）、会话 id（Session）、调 Jarvis（Brain）、长回复分段。
**插件只管三件事**：``/sync`` 长轮询收事件、把事件转成
:class:`IncomingMessage`、把 :class:`OutgoingMessage` 发出去。

所以本文件里**没有**任何「群里要不要回」「怎么判 @」的业务判断——那些已经
在 ``convert.py`` 里算成布尔标记了，剩下由框架决定。

连接模型：一条 HTTP 长轮询，收发同源
-----------------------------------
与 Discord（WS 收 + REST 发，两个通道）不同，Matrix 的收发都走同一个
Client-Server API，只是方法不同::

    收：GET  /_matrix/client/v3/sync?since=<cursor>&timeout=30000   ← 挂起
    发：PUT  /_matrix/client/v3/rooms/{roomId}/send/m.room.message/{txnId}

好处是「发送失败」与「收消息卡住」互不牵连：sync 正挂在那儿等事件时，
``send()`` 用同一个 session 发一条 PUT 完全不受影响（aiohttp 的
``ClientSession`` 支持并发请求，连接池默认 100）。

``since`` 游标：本插件最容易踩的坑
----------------------------------
``/sync`` 的语义是**增量**：带 ``since`` 就只返回「那之后的新事件」，
响应里的 ``next_batch`` 是下次该用的游标。规则只有两条，但错一条就出事：

1. **下次必须用返回的 ``next_batch`` 作为 ``since``**。漏了这一步，每一轮
   都从同一个游标拉，同一批消息会被反复处理——用户看到机器人对同一句话
   回复十几次。
2. **首次同步不能带 ``since``，而且不能处理它返回的事件**。不带 ``since``
   时服务端返回的是「当前房间状态的完整快照 + 每个房间最近的一段时间线」
   （synapse 默认每房间最多 10 条）。如果把这些当新消息处理，机器人会在
   第一次启动时把最近的历史消息**全部**回复一遍——这是最丢人的一种故障，
   而且只在首次部署时出现，测试环境里很难复现。

所以 ``start()`` 里先做一次**初始同步**：不带 ``since``、``timeout=0``、
只取 ``next_batch``，事件一条都不看。这次同步还顺带拿到 ``m.direct``
（哪些房间是私聊），一举两得。

启动不阻塞
----------
``start()`` 里 ``await api.whoami()``（或 login）与初始 ``/sync`` 是同步做完的：
- ``whoami`` 失败（token 错）必须**在启动期**就抛出来，否则运维看到的是
  「插件启动了但没反应」，很难联想到 token；
- 初始同步的 ``timeout=0``，正常几百毫秒就回，不拖慢进程启动。

之后的 sync 循环丢进 ``asyncio.create_task``，``start()`` 立刻返回。

轮询异常不退出
--------------
与 Telegram 插件同理由：一条网络抖动就让 bot 永久静默、而进程还活着，
是监控最难发现的一种故障。所以记日志 → 睡一会儿 → 继续。只有
``CancelledError``（``stop()`` 触发）才结束循环。

**退避而不是固定 3 秒**：Matrix 的 429 可能持续几十秒（联邦房间的
``/sync`` 很吃服务端资源），固定 3 秒会一直撞墙；退避到 30 秒封顶
既能尽快恢复，又不会把日志刷满。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any, Awaitable, Callable, Mapping

from jarvis_adapter.message import OutgoingMessage
from jarvis_adapter.plugin import AdapterPlugin

from .api import (
    DEFAULT_TIMEOUT,
    MatrixAPI,
    MatrixAPIError,
    MatrixAuthError,
    TxnIdGenerator,
)
from .convert import (
    PLATFORM,
    RecentEventIds,
    collect_direct_rooms,
    collect_member_names,
    iter_timeline_events,
    message_to_incoming,
    parse_allow_rooms,
)

logger = logging.getLogger(__name__)

#: ``stop()`` 等后台任务收尾的上限（秒）。
#:
#: 框架给 ``stop()`` 5 秒总预算，这里必须更小——否则框架超时会把我们 cancel，
#: 我们反而没机会把 session 关干净（aiohttp 会打 "Unclosed client session"）。
_SHUTDOWN_GRACE_SECONDS = 3.0

#: sync 循环出错后的**起始**退避（秒）。
_POLL_BACKOFF_INITIAL = 1.0

#: 退避上限（秒）。见模块注释「退避而不是固定 3 秒」。
_POLL_BACKOFF_MAX = 30.0

#: 初始同步的 ``timeout``。**必须是 0**：我们要的是「立刻给我当前游标」，
#: 不是「挂 30 秒等第一条新消息」——那会让启动白白慢半分钟。
_INITIAL_SYNC_TIMEOUT_MS = 0


class MatrixAdapter(AdapterPlugin):
    """Matrix 适配器（``/sync`` 长轮询收 + REST 发）。"""

    name = PLATFORM
    version = "1.0.0"
    description = "Matrix Client-Server API 适配器（/sync 长轮询）"

    def __init__(self) -> None:
        super().__init__()
        self._api: MatrixAPI | None = None
        """CS API 客户端。测试里由 :meth:`_make_api` 换成桩。"""

        self._poll_task: asyncio.Task[Any] | None = None
        """sync 循环任务。``stop()`` 取消它。"""

        self._stopping = False
        """``stop()`` 已开始。循环里用它做第二道退出判断。"""

        self._started = False
        """``start()`` 成功过。让 ``start`` / ``stop`` 幂等。"""

        self._self_user_id = ""
        """自己的 mxid（``@bot:server``）。挡自己发的消息、判断点名都要它。"""

        self._since = ""
        """``/sync`` 游标。初始同步拿到 ``next_batch`` 后填上。

        存成实例字段而不是循环局部变量：排障时能在日志/调试器里看到
        「上次同步到哪」，将来做「重启不重收」也只需要把它落盘。
        """

        self._dedupe = RecentEventIds()
        """event_id 去重窗口。跨 sync 保留，所以放在实例上。"""

        self._direct_rooms: frozenset[str] = frozenset()
        """私聊房间集合（来自 ``m.direct``）。每次 sync 都可能更新。"""

        self._member_names: dict[str, str] = {}
        """``user_id → displayname`` 的累积缓存。

        只用于 ``user_name``，不参与任何判断，所以过期一点无所谓；
        但不清空——清空会让「这次 sync 没带该成员变更」的用户突然变成
        裸 mxid，看起来像 bug。
        """

        self._command_prefix = "!"
        self._allow_rooms: frozenset[str] = frozenset()
        self._sync_timeout_ms = 30000

    # ------------------------------------------------------------------ #
    # 构造（测试可覆盖）
    # ------------------------------------------------------------------ #

    def _make_api(self, token: str, homeserver: str, timeout: float) -> MatrixAPI:
        """构造 REST 客户端。单独一个方法是为了让测试整段替换掉。"""
        return MatrixAPI(
            token,
            homeserver=homeserver,
            timeout=timeout,
            txn_ids=TxnIdGenerator(),
        )

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #

    async def start(self) -> None:
        """认证 → 初始同步取游标 → 起 sync 循环。**不阻塞**。"""
        if self._started:
            self.ctx.logger.debug("已启动，忽略重复 start")
            return

        cfg = self.ctx.config
        homeserver = str(cfg.get("homeserver", "https://matrix.org") or "").strip()
        if not homeserver:
            raise RuntimeError("Matrix 适配器缺少 homeserver")

        access_token = str(cfg.get("access_token", "") or "").strip()
        user_id = str(cfg.get("user_id", "") or "").strip()
        password = str(cfg.get("password", "") or "")
        device_name = str(cfg.get("device_name", "jarvis-adapter") or "jarvis-adapter")

        if not access_token and not (user_id and password):
            # schema 里三者都不是 required（因为二选一），所以这道检查必须在
            # 代码里做，并且把「两种方式」都写进错误信息——只说「缺 token」
            # 会让人以为必须去别处生成一个。
            raise RuntimeError(
                "Matrix 适配器认证信息不足：请配置 access_token，"
                "或同时配置 user_id + password 让插件自己登录一次"
            )

        timeout = float(cfg.get("request_timeout_seconds", DEFAULT_TIMEOUT) or DEFAULT_TIMEOUT)
        self._command_prefix = str(cfg.get("command_prefix", "!") or "")
        self._allow_rooms = parse_allow_rooms(cfg.get("allow_room_ids"))
        self._sync_timeout_ms = int(cfg.get("sync_timeout_ms", 30000) or 0)
        if self._sync_timeout_ms < 0:
            self._sync_timeout_ms = 0
            self.ctx.logger.warning("sync_timeout_ms 为负，按 0（不挂起）处理")
        self._dedupe = RecentEventIds(int(cfg.get("dedupe_capacity", 2048) or 2048))

        # 登录流程需要一个非空 token 才能构造 MatrixAPI（构造期就检查）。
        # 用占位串而不是跳过检查：让「有没有认证信息」在构造期统一收口。
        api = self._make_api(access_token or "PLACEHOLDER", homeserver, timeout)
        await api.start()
        self._api = api

        try:
            if not access_token:
                # 没配 token：用账号密码换一个。login 成功后 api 内部已换成真 token。
                self.ctx.logger.info("未配置 access_token，使用 user_id + password 登录")
                payload = await api.login(user_id, password, device_name=device_name)
                self._self_user_id = str(payload.get("user_id", "") or "").strip()

            # whoami 必须在起循环之前：没有 self_user_id，convert 挡不掉自己
            # 发的消息，机器人会对自己刚才的回复再回一轮（两个实例互相回更热闹）。
            me = await api.whoami()
            whoami_id = str(me.get("user_id", "") or "").strip()
            if whoami_id:
                self._self_user_id = whoami_id
            if not self._self_user_id:
                raise RuntimeError("whoami 没有返回 user_id，无法判断自己发的消息")

            # **初始同步**：不带 since、timeout=0，只取 next_batch，事件全丢。
            # 见模块注释「since 游标：本插件最容易踩的坑」第 2 条。
            initial = await api.sync(
                "", timeout_ms=_INITIAL_SYNC_TIMEOUT_MS, full_state=False
            )
        except BaseException as exc:
            # 启动失败要回到「未启动」：框架可能重试，但绝不能留下一个半开的
            # session（那会让进程退出时报警告）。
            self._api = None
            self._self_user_id = ""
            await api.close()
            if isinstance(exc, (MatrixAPIError, MatrixAuthError)):
                raise RuntimeError(
                    f"连接 Matrix 失败（homeserver 或认证信息不对）: {exc}"
                ) from exc
            raise

        self._apply_initial_sync(initial)

        self._stopping = False
        self._poll_task = asyncio.create_task(self._poll_loop(), name=f"{PLATFORM}-sync")
        self._poll_task.add_done_callback(self._on_poll_done)

        self._started = True
        self.ctx.logger.info(
            "Matrix 适配器已启动: self=%s homeserver=%s since=%s 前缀=%r 房间过滤=%s",
            self._self_user_id,
            homeserver,
            _short(self._since) or "<空>",
            self._command_prefix,
            ",".join(sorted(self._allow_rooms)) or "全部",
        )

    def _apply_initial_sync(self, payload: Mapping[str, Any]) -> None:
        """消化初始同步的响应：**只取游标与房间元信息，不处理任何事件**。

        为什么单独一个方法：测试要能直接喂一个假 payload 来断言
        「初始同步一条消息都不 emit」，不必起 HTTP 服务。

        为什么还要读 ``m.direct``：初始同步是唯一一次「免费拿到完整
        account_data」的机会（后续增量 sync 里它只在变更时出现）。
        不读它，私聊房间会被当成群聊——Router 的行为会完全不同。
        """
        next_batch = payload.get("next_batch")
        if isinstance(next_batch, str) and next_batch.strip():
            self._since = next_batch.strip()
        else:
            # 服务端没给 next_batch 是异常情况（规范要求必填）。
            # 不抛错：下一条消息可能会重复，但至少插件能跑起来。
            self.ctx.logger.warning(
                "初始 sync 响应里没有 next_batch，游标保持为空"
                "（首条消息可能被重复处理一次）"
            )

        self._direct_rooms = collect_direct_rooms(payload)
        names = collect_member_names(payload)
        if names:
            self._member_names.update(names)
        self.ctx.logger.debug(
            "初始同步完成: next_batch=%s 私聊房间=%d 已知成员名=%d（事件已全部丢弃）",
            _short(self._since),
            len(self._direct_rooms),
            len(self._member_names),
        )

    # ------------------------------------------------------------------ #
    # sync 循环
    # ------------------------------------------------------------------ #

    async def _poll_loop(self) -> None:
        """``/sync`` 长轮询循环。只有取消才退出。"""
        api = self._api
        assert api is not None  # start() 保证

        backoff = _POLL_BACKOFF_INITIAL
        while not self._stopping:
            try:
                payload = await api.sync(
                    self._since, timeout_ms=self._sync_timeout_ms
                )
            except asyncio.CancelledError:
                raise
            except MatrixAuthError as exc:
                # token 失效（被登出 / 改密码）重试一万次也不会好，但也不该
                # 让整个进程退出——其它平台的适配器还在正常工作。
                # 退避到上限继续试，日志里说清楚「需要人工换 token」。
                self.ctx.logger.error(
                    "Matrix 认证失败（access_token 可能已失效，需要人工更新）: %s", exc
                )
                await self._sleep_backoff(backoff)
                backoff = min(backoff * 2, _POLL_BACKOFF_MAX)
                continue
            except MatrixAPIError as exc:
                self.ctx.logger.error("sync 失败: %s", exc)
                await self._sleep_backoff(backoff)
                backoff = min(backoff * 2, _POLL_BACKOFF_MAX)
                continue
            except Exception:
                # 兜底：任何未预期异常都不能让循环退出（进程还活着但 bot 静默，
                # 这是最难被发现的一种故障）。
                self.ctx.logger.exception("sync 出现未预期异常（循环继续）")
                await self._sleep_backoff(backoff)
                backoff = min(backoff * 2, _POLL_BACKOFF_MAX)
                continue

            # 成功一轮就重置退避：连续成功时不该背着上一次的惩罚。
            backoff = _POLL_BACKOFF_INITIAL
            await self._handle_sync(payload)

    async def _sleep_backoff(self, seconds: float) -> None:
        """可被 ``stop()`` 打断的等待。

        用 ``asyncio.sleep`` 而不是 ``Event.wait``：cancel 已经能打断它，
        再引入一个 Event 只是多一个要维护的状态。
        """
        try:
            await asyncio.sleep(seconds)
        except asyncio.CancelledError:
            raise

    async def _handle_sync(self, payload: Mapping[str, Any]) -> None:
        """消化一次增量 sync：更新游标 → 更新元信息 → 逐条处理事件。

        **顺序很重要**：先更新 ``since`` 再处理事件。理由与 Telegram 的
        ``offset`` 相同——即使某条事件处理时抛异常，这一批也已经确认过了，
        不会下一轮重复拿到。重复处理比漏处理危险（用户看到两条一样的回复）。
        """
        next_batch = payload.get("next_batch")
        if isinstance(next_batch, str) and next_batch.strip():
            self._since = next_batch.strip()
        else:
            # 增量 sync 没有 next_batch：保持旧游标。下一轮会拿到同样的事件，
            # 靠 event_id 去重挡住重复回复。
            self.ctx.logger.warning("sync 响应里没有 next_batch，沿用旧游标")

        # 私聊集合：增量 sync 里只有变更时才有 m.direct。有就整体替换
        # （它是权威快照，不是增量），没有就保留上次的。
        if _has_direct(payload):
            self._direct_rooms = collect_direct_rooms(payload)
        names = collect_member_names(payload)
        if names:
            self._member_names.update(names)

        for room_id, event in iter_timeline_events(payload):
            if self._stopping:
                break
            await self._dispatch(room_id, event)

    async def _dispatch(self, room_id: str, event: Mapping[str, Any]) -> None:
        """一条时间线事件 → ``IncomingMessage`` → 交给框架。

        异常在这里收住：抛出去会把 sync 循环带崩，一条脏数据不该让 bot 掉线。
        """
        try:
            # 去重放在最前面：连「是不是消息事件」都不用看，重复的事件
            # 整条跳过最省。
            event_id = event.get("event_id")
            if not self._dedupe.add(str(event_id or "")):
                # 空 event_id 也走到这里（add 返回 False）。那说明这条事件
                # 连 id 都没有，无法回复引用，也无法去重——直接丢。
                if not event_id:
                    self.ctx.logger.debug("事件缺少 event_id，已丢弃 room=%s", room_id)
                else:
                    self.ctx.logger.debug("重复事件已跳过 event_id=%s", event_id)
                return

            msg = message_to_incoming(
                event,
                room_id=room_id,
                self_user_id=self._self_user_id,
                command_prefix=self._command_prefix,
                allow_room_ids=self._allow_rooms,
                direct_rooms=self._direct_rooms,
                member_names=self._member_names,
            )
            if msg is None:
                return
            await self.emit(msg)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.ctx.logger.exception(
                "处理 Matrix 事件失败（循环保持）room=%s event=%s",
                room_id,
                event.get("event_id"),
            )

    def _on_poll_done(self, task: asyncio.Task[Any]) -> None:
        """sync 循环结束时的日志。正常取消不报。"""
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            return
        if self._started and not self._stopping:
            try:
                self.ctx.logger.error("sync 循环意外退出: %s", exc)
            except RuntimeError:
                logger.error("sync 循环意外退出（插件已停止）: %s", exc)

    # ------------------------------------------------------------------ #
    # 发消息
    # ------------------------------------------------------------------ #

    async def send(self, msg: OutgoingMessage) -> None:
        """把一段回复发出去。

        失败**必须抛异常**——框架会重试一次，两次都失败才放弃这条分段。
        这里不吞异常是刻意的：静默失败会让用户以为「模型没回」，
        而实际是发送侧的问题。

        ``is_group`` 在 Matrix 侧**不需要**区分：发消息端点都是
        ``PUT /rooms/{roomId}/send/...``，群房间和私聊房间走同一条。
        这个字段是给框架的 Router 用的，插件只要 ``room_id``。

        ``txn_id`` 由 ``MatrixAPI`` 内部的生成器发号，**不在这里传**：
        让「每个请求都有唯一 txnId」成为 API 层的默认行为，
        比让每个调用点记得传更可靠。
        """
        api = self._api
        if api is None:
            raise RuntimeError("Matrix 适配器未启动或已停止，无法发送")

        room_id = str(msg.channel_id or "").strip()
        if not room_id:
            raise ValueError(f"OutgoingMessage.channel_id 非法: {msg.channel_id!r}")

        result = await api.send_message(
            room_id, msg.text, reply_to=msg.reply_to_id or ""
        )

        self.ctx.logger.debug(
            "已发送 room=%s group=%s len=%d event_id=%s",
            room_id,
            msg.is_group,
            len(msg.text),
            result.get("event_id", "-") if isinstance(result, Mapping) else "-",
        )

    # ------------------------------------------------------------------ #
    # 停止
    # ------------------------------------------------------------------ #

    async def stop(self) -> None:
        """停掉 sync 循环并关闭 session。**幂等**：重复调用不做第二次收尾。"""
        # 先把状态全部摘下来：即使下面 await 被框架 cancel，实例也已经处于
        # 「未启动」状态，不会再发出任何请求。
        task = self._poll_task
        api = self._api
        self._poll_task = None
        self._api = None
        self._started = False
        self._stopping = True

        if task is not None and not task.done():
            task.cancel()
            # 用 ``asyncio.wait`` 而不是 ``await task``：被我们 cancel 的任务，
            # await 它会抛 **CancelledError**，而那与我们自己被取消是同一个
            # 异常类型——冒出去会让框架以为 stop() 被中断，记一条误导性警告。
            done, pending = await asyncio.wait({task}, timeout=_SHUTDOWN_GRACE_SECONDS)
            if pending:
                logger.warning("sync 循环在 %.0fs 内未退出", _SHUTDOWN_GRACE_SECONDS)
            elif not task.cancelled():
                # 取一次结果，避免 "Task exception was never retrieved"。
                with contextlib.suppress(Exception):
                    task.exception()

        if api is not None:
            try:
                await api.close()
            except Exception:
                logger.debug("关闭 Matrix session 异常（已忽略）", exc_info=True)

        # **不重置 self._since / self._dedupe**：
        #   1. 同一实例被重新 start（框架目前不复用实例，但 restart 逻辑将来
        #      可能这么做）时，从空游标开始意味着把历史消息再收一遍——
        #      去重窗口能挡住大部分，但那是补救不是设计。
        #   2. 排障时它是有价值的现场：日志里能看到「上次同步到哪」。
        # 跨进程重启无法保留（除非落盘），那是另一件事，不在 stop 的职责里。


def _short(value: str, limit: int = 16) -> str:
    """游标在日志里截短显示。

    ``next_batch`` 可能有几百个字符（synapse 的是 ``s72595_4483_1934_...``），
    整条打进日志会把一行 INFO 撑成三行，反而看不到有用信息。
    """
    text = str(value or "")
    return text if len(text) <= limit else text[:limit] + "…"


def _has_direct(payload: Mapping[str, Any]) -> bool:
    """这次 sync 里有没有 ``m.direct`` 事件。

    用来区分「没有变更」与「变更成空集合」：前者要保留旧值，
    后者要清空。直接把 ``collect_direct_rooms`` 的结果赋回去会把
    「没变更」误判成「全部清空」，私聊房间立刻被当成群聊。
    """
    account_data = payload.get("account_data")
    if not isinstance(account_data, Mapping):
        return False
    events = account_data.get("events")
    if not isinstance(events, list):
        return False
    return any(
        isinstance(e, Mapping) and e.get("type") == "m.direct" for e in events
    )


__all__ = ["PLATFORM", "MatrixAdapter"]
