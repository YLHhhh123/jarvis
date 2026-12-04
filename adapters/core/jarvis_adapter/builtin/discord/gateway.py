"""Discord Gateway（WebSocket）客户端：自己实现，不用 ``discord.py``。

为什么自己写
------------
``discord.py`` 是个大依赖：完整的命令框架、扩展系统、``Bot``/``Client``
两套 API、``cog`` 生命周期、``context`` 注入……我们只需要两件事——
**收 MESSAGE_CREATE** 和 **发 REST 请求**。Gateway 的核心逻辑约 300 行
（HELLO / IDENTIFY / 心跳 / RESUME / 重连），自己写反而每一步都看得见。

连接流程（顺序不能乱）
----------------------
::

    1. GET /gateway/bot          → {"url": "wss://gateway.discord.gg", "shards": 1}
    2. WS 连 <url>/?v=10&encoding=json
    3. 收 OP 10 HELLO            → {"heartbeat_interval": 41250}（毫秒）
    4. 发 OP 2 IDENTIFY（或 OP 6 RESUME）→ 带 token / intents / properties
    5. 收 OP 0 READY             → {"user": {"id": ...}, "session_id": ...}
    6. 之后收 OP 0 MESSAGE_CREATE 等事件，每帧带 s（序列号）
    7. 每 heartbeat_interval 发 OP 1 HEARTBEAT（d = 最后收到的 s）
       服务端回 OP 11 HEARTBEAT_ACK
    8. 连续 2 次没收到 ACK → 判定连接已死 → 重连

关于「先 IDENTIFY 还是先开心跳」
--------------------------------
官方文档写的是「收到 HELLO 后启动心跳，然后 IDENTIFY」。这里改成
**先 IDENTIFY，再启动心跳任务**：心跳的第一发带的是 ``seq=None``，
如果在 IDENTIFY 之前发出去，某些分片实现会把它当成畸形帧。
两者的时间差在毫秒级，对心跳判定没有任何影响。

重连与恢复
----------
三种情况分开处理：

===============  ============================================================
触发              动作
===============  ============================================================
OP 7 RECONNECT   立刻重连（服务端主动要求换连接），保留 session 走 RESUME
OP 9 INVALID_SESSION  d=True → 可 RESUME；d=False → session 作废，
                  清空 session_id/seq，重新 IDENTIFY
连接断开 / 心跳死  指数退避后重连（1,2,4,8,…,60 秒），有 session 走 RESUME
===============  ============================================================

**为什么优先 RESUME 而不是重新 IDENTIFY**：RESUME 能补发断线期间漏掉的
事件（Discord 保留一段时间的 session replay buffer）。重新 IDENTIFY 会
丢掉那几秒的消息，而且网关会重新下发整个 READY（大 bot 的 READY 有几十 MB）。

**为什么要退避**：Discord 对频繁重连有惩罚（无效 session 过多会临时封 IP）。
1→2→4→…→60 秒的指数退避让「网络抖动 30 秒」这类情况最多多等几次，
而不是刷出上百次连接。
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
from typing import Any, Awaitable, Callable, Mapping

# 注意：这里**不** import aiohttp。本模块不直接调用它的任何 API——
# WS 是靠注入进来的 ``ws_factory``（默认由 ``api.session.ws_connect`` 提供），
# 帧类型靠 ``message.type.name`` 字符串比对。少一个 import，这个模块就能在
# 没有 aiohttp 的环境里被单测（纯协议逻辑）。

logger = logging.getLogger(__name__)

#: Gateway 协议版本。写进 WSS URL 的 ``v=`` 参数。
GATEWAY_VERSION = 10

#: 默认心跳周期（秒）。只在测试或真实 HELLO 缺失时用到——生产走服务端给的值。
DEFAULT_HEARTBEAT_INTERVAL = 41.25

#: HELLO 的等待上限（秒）。拿不到 HELLO 说明连接建了但不通（代理/防火墙），
#: 早失败比挂着好。
HELLO_TIMEOUT = 30.0

#: 断线重连的退避参数（秒）。
BACKOFF_INITIAL = 1.0
BACKOFF_MAX = 60.0

#: 连续多少个心跳没收到 ACK 就判定连接已死。
#:
#: 用 2 而不是 1：偶发的丢包/调度抖动会让单个 ACK 迟到几百毫秒，
#: 一次就断会变成「网络稍差就疯狂重连」。
MAX_MISSED_ACKS = 2

#: ---- Intents（位掩码，必须算对，否则收不到消息）----------------------- #
#:
#: 完整清单见 https://discord.com/developers/docs/topics/gateway#gateway-intents
#: 这里只列本插件用到的四个：
#:
#: - ``GUILDS``            1<<0  = 1      服务器/频道/角色等 GUILD_* 事件
#: - ``GUILD_MESSAGES``    1<<9  = 512    服务器频道里的消息（不含成员事件）
#: - ``DIRECT_MESSAGES``   1<<12 = 4096   私信消息
#: - ``MESSAGE_CONTENT``   1<<15 = 32768  **特权**：能读到 content 正文
INTENT_GUILDS = 1 << 0
INTENT_GUILD_MESSAGES = 1 << 9
INTENT_DIRECT_MESSAGES = 1 << 12
INTENT_MESSAGE_CONTENT = 1 << 15

#: 最小可用 intents = 1 | 512 | 4096 | 32768 = **37377**。
#:
#: 少了 ``MESSAGE_CONTENT``（特权 intent，必须在 Developer Portal 手动开启），
#: 消息能收到但 ``content`` 是空串——这是最常见的「bot 不说话」原因。
DEFAULT_INTENTS = (
    INTENT_GUILDS
    | INTENT_GUILD_MESSAGES
    | INTENT_DIRECT_MESSAGES
    | INTENT_MESSAGE_CONTENT
)

#: 供 README / 日志展示的拆解表。
INTENT_BREAKDOWN: dict[str, int] = {
    "GUILDS": INTENT_GUILDS,
    "GUILD_MESSAGES": INTENT_GUILD_MESSAGES,
    "DIRECT_MESSAGES": INTENT_DIRECT_MESSAGES,
    "MESSAGE_CONTENT": INTENT_MESSAGE_CONTENT,
}

#: 事件回调签名：(event_name, data) -> awaitable。
EventCallback = Callable[[str, Mapping[str, Any]], Awaitable[None]]


def build_ws_url(base: str, *, version: int = GATEWAY_VERSION, encoding: str = "json") -> str:
    """把 ``/gateway/bot`` 给的地址补成完整 WSS URL。

    Discord 有时给 ``wss://gateway.discord.gg``（裸），有时给
    ``wss://gateway.discord.gg/?v=10&encoding=json``（已带参数）。这里
    只在**缺少**对应参数时追加，避免拼出 ``?v=10&encoding=json?v=10``。

    注意判断的是 ``"v="`` 而不是 ``"v=10"``：服务端可能升级到 ``v=11``，
    那时我们应当沿用它的版本而不是覆盖成 10。
    """
    if not base:
        raise ValueError("Gateway URL 不能为空")
    if not base.startswith(("wss://", "ws://")):
        raise ValueError(f"Gateway URL 必须是 ws(s):// 开头: {base!r}")
    parts: list[str] = []
    if "v=" not in base:
        parts.append(f"v={version}")
    if "encoding=" not in base:
        parts.append(f"encoding={encoding}")
    if not parts:
        return base
    sep = "&" if "?" in base else "?"
    return base + sep + "&".join(parts)


def _frame_kind(message: Any) -> str:
    """把 aiohttp 的 ``WSMessage`` 归一成 ``text`` / ``binary`` / ``close`` / ``error``。

    为什么要归一：测试里的假 WS 只会给 ``type="text"``（字符串），而
    ``aiohttp.WSMsgType`` 是枚举（``.name`` 是 ``"TEXT"``）。按名字比对
    两种都能认；直接 ``== aiohttp.WSMsgType.TEXT`` 会让假 WS 永远进不了分支。
    """
    kind = getattr(message, "type", None)
    if kind is None:
        return "unknown"
    name = getattr(kind, "name", None) or str(kind)
    name = str(name).upper()
    if name in ("TEXT", "1"):
        return "text"
    if name in ("BINARY", "2"):
        return "binary"
    if name in ("PING", "9"):
        return "ping"
    if name in ("PONG", "10"):
        return "pong"
    if name in ("CLOSE", "CLOSING", "CLOSED", "8", "256", "257"):
        return "close"
    if name in ("ERROR", "3"):
        return "error"
    return "unknown"


class GatewayClient:
    """一条 Discord Gateway 连接 + 它的重连循环。

    用法::

        client = GatewayClient(api, token, on_event=handler)
        await client.connect()          # 打开连接并 IDENTIFY
        task = asyncio.create_task(client.run_forever())
        ...
        await client.close()            # 停

    也可以只 ``await client.run_forever()``——它会在内部调 ``connect()``。
    """

    def __init__(
        self,
        api: Any,
        token: str,
        *,
        intents: int = DEFAULT_INTENTS,
        on_event: EventCallback | None = None,
        url_override: str = "",
        ws_factory: Callable[[str], Awaitable[Any]] | None = None,
        heartbeat_jitter: float | None = None,
        backoff_initial: float = BACKOFF_INITIAL,
        backoff_max: float = BACKOFF_MAX,
        max_missed_acks: int = MAX_MISSED_ACKS,
        hello_timeout: float = HELLO_TIMEOUT,
    ) -> None:
        """
        api:
            需要提供 ``get_gateway_url()`` 与（默认 ws 工厂用的）``session``。
        token:
            原始 bot token（**不带** ``Bot `` 前缀；IDENTIFY 里要求裸 token）。
        intents:
            位掩码。默认 :data:`DEFAULT_INTENTS`（37377）。
        on_event:
            事件回调 ``(event_name, data)``。``READY`` / ``RESUMED`` 也会走它
            （插件据此打日志），但状态更新在内部先做，回调抛异常不影响连接。
        url_override:
            非空时跳过 ``/gateway/bot`` 发现，直接用这个地址。自建网关 /
            测试里的假 Gateway 用得上。
        ws_factory:
            测试注入点：``async (url) -> ws``。默认用 ``api.session.ws_connect``。
        heartbeat_jitter:
            第一发心跳的抖动比例（``0 <= x < 1``），乘心跳周期。``None`` =
            随机；测试传 ``0.0`` 保证确定性。Discord 官方要求随机化，
            避免大量 bot 在同一毫秒一起打网关。
        """
        self._api = api
        self._token = token
        self._intents = int(intents)
        self._on_event = on_event
        self._url_override = str(url_override or "").strip()
        self._ws_factory = ws_factory
        self._jitter = heartbeat_jitter
        self._backoff_initial = max(0.0, float(backoff_initial))
        self._backoff_max = max(self._backoff_initial, float(backoff_max))
        self._max_missed_acks = max(1, int(max_missed_acks))
        self._hello_timeout = hello_timeout

        self._ws: Any = None
        self._session_id: str = ""
        self._seq: int | None = None
        self._bot_id: str = ""
        self._bot_username: str = ""
        self._heartbeat_interval = DEFAULT_HEARTBEAT_INTERVAL
        self._heartbeat_task: asyncio.Task[Any] | None = None
        self._hb_stop: asyncio.Event | None = None
        self._pending_acks = 0
        self._closed = False
        self._reconnect_now = False

        #: 观测计数，测试与运维都用得上。
        self.connect_count = 0
        self.identify_count = 0
        self.resume_count = 0
        self.reconnect_count = 0

    # -- 只读视图 ---------------------------------------------------------- #

    @property
    def bot_id(self) -> str:
        """READY 里拿到的 bot 用户 id。未就绪时为空串。"""
        return self._bot_id

    @property
    def bot_username(self) -> str:
        return self._bot_username

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def seq(self) -> int | None:
        return self._seq

    @property
    def heartbeat_interval(self) -> float:
        return self._heartbeat_interval

    @property
    def is_connected(self) -> bool:
        return self._ws is not None

    @property
    def intents(self) -> int:
        return self._intents

    # -- 帧构造（纯函数，便于断言）---------------------------------------- #

    def identify_payload(self) -> dict[str, Any]:
        """OP 2 IDENTIFY 帧。

        ``properties`` 的三个字段 Discord 只用于统计，但**必须存在**，
        缺了会 4004（Authentication failed）——错误信息完全看不出是这个原因。
        ``compress: false``：不要 zlib 压缩流（我们要 ``encoding=json`` 的
        明文帧，自己解压只会多一层 bug）。
        """
        return {
            "op": 2,
            "d": {
                "token": self._token,
                "intents": self._intents,
                "properties": {
                    "os": "linux",
                    "browser": "Jarvis",
                    "device": "Jarvis",
                },
                "compress": False,
            },
        }

    def resume_payload(self) -> dict[str, Any]:
        """OP 6 RESUME 帧。``seq`` 为 ``None`` 时用 0（协议允许，等于「从头补」）。"""
        return {
            "op": 6,
            "d": {
                "token": self._token,
                "session_id": self._session_id,
                "seq": self._seq if self._seq is not None else 0,
            },
        }

    def heartbeat_payload(self) -> dict[str, Any]:
        """OP 1 HEARTBEAT 帧。``d`` 就是最后收到的 ``s``。"""
        return {"op": 1, "d": self._seq}

    # -- 连接 -------------------------------------------------------------- #

    async def _default_ws_factory(self, url: str) -> Any:
        session = self._api.session
        # max_msg_size=0：不设单帧上限。大公会的 READY 可能几 MB，
        # aiohttp 默认 4MB 会直接断连，而错误只是一句 "Message too large"。
        return await session.ws_connect(url, max_msg_size=0, heartbeat=None)

    async def _open_ws(self) -> Any:
        base = self._url_override or await self._api.get_gateway_url()
        url = build_ws_url(base)
        factory = self._ws_factory or self._default_ws_factory
        logger.debug("连接 Gateway %s", url)
        return await factory(url)

    async def connect(self) -> None:
        """建立一条连接：拿地址 → 开 WS → 等 HELLO → 发 IDENTIFY/RESUME。

        **不阻塞等待 READY**——READY 由 :meth:`run_forever` 的读循环处理，
        这样 ``start()`` 不会被大公会的 READY（可能几十 MB）拖住。

        失败直接抛异常：``start()`` 需要知道 token 是不是错的。
        """
        if self._closed:
            return

        ws = await self._open_ws()
        self._ws = ws
        self.connect_count += 1

        try:
            hello = await self._read_hello(ws)
        except BaseException:
            await self._drop_ws()
            raise

        interval_ms = hello.get("heartbeat_interval")
        if isinstance(interval_ms, (int, float)) and interval_ms > 0:
            self._heartbeat_interval = float(interval_ms) / 1000.0
        else:
            logger.warning(
                "HELLO 没给 heartbeat_interval（%r），用默认 %.2fs",
                interval_ms,
                DEFAULT_HEARTBEAT_INTERVAL,
            )
            self._heartbeat_interval = DEFAULT_HEARTBEAT_INTERVAL

        # 有 session + seq 就 RESUME，否则全新 IDENTIFY。
        if self._session_id and self._seq is not None:
            await self._send_json(self.resume_payload())
            self.resume_count += 1
            logger.info(
                "已发 RESUME（session=%s seq=%s）", self._session_id[:8], self._seq
            )
        else:
            await self._send_json(self.identify_payload())
            self.identify_count += 1
            logger.info("已发 IDENTIFY（intents=%d）", self._intents)

        self._start_heartbeat()

    async def _read_hello(self, ws: Any) -> Mapping[str, Any]:
        """读到 OP 10 为止。中间若有别的帧，先按普通帧处理（不丢）。

        为什么要循环而不是「读一帧必须是 HELLO」：Discord 正常只发 HELLO，
        但代理/中间层偶尔会插 ping 帧。硬要求第一帧是 HELLO 会把这些环境
        直接判死，而且错误信息毫无价值。
        """
        deadline = asyncio.get_running_loop().time() + self._hello_timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise RuntimeError(
                    f"{self._hello_timeout:.0f}s 内没收到 HELLO，Gateway 不可用"
                )
            try:
                message = await asyncio.wait_for(ws.receive(), timeout=remaining)
            except asyncio.TimeoutError as exc:
                raise RuntimeError("等待 HELLO 超时，Gateway 不可用") from exc

            kind = _frame_kind(message)
            if kind == "close":
                raise RuntimeError("Gateway 在 HELLO 之前就关闭了连接")
            if kind == "error":
                raise RuntimeError(f"Gateway 读取错误: {getattr(message, 'data', '')}")
            if kind in ("ping", "pong"):
                continue
            payload = self._decode(message)
            if payload is None:
                continue
            if payload.get("op") == 10:
                data = payload.get("d")
                return data if isinstance(data, Mapping) else {}
            # 非 HELLO 帧：记下来但继续等（HELLO 一定是第一帧，这里只是容错）。
            logger.debug("HELLO 之前收到 op=%s，跳过", payload.get("op"))

    @staticmethod
    def _decode(message: Any) -> Mapping[str, Any] | None:
        """WS 帧 → dict。非 JSON / 非对象一律 ``None``。"""
        raw = getattr(message, "data", None)
        if isinstance(raw, bytes):
            try:
                raw = raw.decode("utf-8")
            except UnicodeDecodeError:
                logger.warning("收到非 UTF-8 的 Gateway 帧，已丢弃")
                return None
        if not isinstance(raw, str):
            return None
        try:
            payload = json.loads(raw)
        except ValueError:
            logger.warning("收到非 JSON 的 Gateway 帧，已丢弃: %.200s", raw)
            return None
        if not isinstance(payload, Mapping):
            logger.warning("Gateway 帧不是对象，已丢弃: %.200s", raw)
            return None
        return payload

    async def _send_json(self, payload: Mapping[str, Any]) -> None:
        ws = self._ws
        if ws is None:
            raise RuntimeError("Gateway 未连接，无法发送")
        await ws.send_str(json.dumps(payload, ensure_ascii=False))

    # -- 心跳 -------------------------------------------------------------- #

    def _start_heartbeat(self) -> None:
        """起心跳任务（先停掉旧的，避免重连后有两个在跑）。"""
        self._stop_heartbeat()
        self._pending_acks = 0
        self._hb_stop = asyncio.Event()
        self._heartbeat_task = asyncio.create_task(
            self._heartbeat_loop(self._hb_stop), name="discord-gateway-heartbeat"
        )

    def _stop_heartbeat(self) -> None:
        stop = self._hb_stop
        task = self._heartbeat_task
        self._hb_stop = None
        self._heartbeat_task = None
        if stop is not None:
            stop.set()
        if task is not None and not task.done():
            task.cancel()

    async def _heartbeat_loop(self, stop: asyncio.Event) -> None:
        """周期发 OP 1；连续 ``max_missed_acks`` 次没有 OP 11 就断开重连。

        第一发的等待是 ``interval * jitter``（jitter ∈ [0,1)）。之后固定
        ``interval``。用 ``Event`` 而不是 ``while True`` 是为了让
        ``stop()`` 立刻生效，而不是等一个完整周期。
        """
        interval = self._heartbeat_interval
        jitter = self._jitter
        if jitter is None:
            jitter = random.random()
        jitter = min(max(float(jitter), 0.0), 0.999)

        try:
            await asyncio.sleep(interval * jitter)
            while not stop.is_set():
                if self._pending_acks >= self._max_missed_acks:
                    logger.warning(
                        "连续 %d 次心跳未收到 ACK，判定连接已死，准备重连",
                        self._pending_acks,
                    )
                    await self._force_reconnect()
                    return
                self._pending_acks += 1
                try:
                    await self._send_json(self.heartbeat_payload())
                except Exception as exc:
                    logger.warning("发送心跳失败: %s", exc)
                    await self._force_reconnect()
                    return
                # 用 wait_for 而不是纯 sleep，让 stop() 能立刻打断等待。
                try:
                    await asyncio.wait_for(stop.wait(), timeout=interval)
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("心跳任务异常退出")
            await self._force_reconnect()

    async def _force_reconnect(self) -> None:
        """主动断掉当前连接，让读循环退出 → ``run_forever`` 重连。"""
        self._reconnect_now = True
        ws = self._ws
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                logger.debug("关闭 WS 时抛异常（忽略）", exc_info=True)

    # -- 帧处理 ------------------------------------------------------------ #

    async def _handle_payload(self, payload: Mapping[str, Any]) -> None:
        """按 ``op`` 分发。

        - ``s`` 非空就更新序列号（**每帧**都更新，不只是事件帧）
        - ``op 0``  事件：READY/RESUMED 先更新内部状态，再交给回调
        - ``op 1``  服务端要求立刻心跳
        - ``op 7``  RECONNECT：断开，保留 session
        - ``op 9``  INVALID_SESSION：``d=false`` 时清 session
        - ``op 11`` HEARTBEAT_ACK：清 ``pending_acks``
        """
        seq = payload.get("s")
        if isinstance(seq, int) and not isinstance(seq, bool):
            self._seq = seq

        op = payload.get("op")
        data = payload.get("d")

        if op == 0:
            event = payload.get("t")
            if not isinstance(event, str) or not isinstance(data, Mapping):
                return
            if event == "READY":
                self._apply_ready(data)
            elif event == "RESUMED":
                logger.info("Gateway 已恢复会话 session=%s", self._session_id[:8])
            if self._on_event is not None:
                try:
                    await self._on_event(event, data)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # 回调炸了不能带走连接：一条脏消息不该让 bot 下线。
                    logger.exception("事件回调处理 %s 时抛异常（连接保持）", event)
            return

        if op == 1:
            logger.debug("服务端要求立刻心跳")
            try:
                await self._send_json(self.heartbeat_payload())
            except Exception as exc:
                logger.warning("立即心跳发送失败: %s", exc)
            return

        if op == 7:
            logger.info("服务端要求 RECONNECT，保留 session 准备恢复")
            self._reconnect_now = True
            ws = self._ws
            if ws is not None:
                await ws.close()
            return

        if op == 9:
            resumable = data is True
            if resumable:
                logger.warning("INVALID_SESSION（可恢复），将走 RESUME")
            else:
                logger.warning("INVALID_SESSION（不可恢复），丢弃 session 重新 IDENTIFY")
                self._session_id = ""
                self._seq = None
                self._bot_id = ""
            self._reconnect_now = True
            ws = self._ws
            if ws is not None:
                await ws.close()
            return

        if op == 11:
            self._pending_acks = 0
            logger.debug("收到 HEARTBEAT_ACK seq=%s", self._seq)
            return

        if op == 10:
            logger.debug("重复收到 HELLO，忽略")
            return

        logger.debug("未知 op=%s，已忽略", op)

    def _apply_ready(self, data: Mapping[str, Any]) -> None:
        """READY：记下 bot 身份与 session。

        ``user.id`` 是后面判断「这条消息是不是我自己发的」「有没有 @ 我」
        的唯一依据，所以缺了要警告（而不是静默继续发空 id——
        那样 bot 会跟自己聊起来）。
        """
        user = data.get("user")
        if isinstance(user, Mapping):
            uid = user.get("id")
            self._bot_id = str(uid).strip() if uid is not None else ""
            name = user.get("username")
            self._bot_username = name if isinstance(name, str) else ""
        if not self._bot_id:
            logger.warning("READY 里没有 user.id，将无法过滤自己发的消息")

        session = data.get("session_id")
        if isinstance(session, str):
            self._session_id = session
        logger.info(
            "Gateway 就绪 bot=%s(%s) session=%s guilds=%s",
            self._bot_username or "?",
            self._bot_id or "?",
            self._session_id[:8] or "?",
            len(data.get("guilds") or []) if isinstance(data.get("guilds"), list) else "-",
        )

    # -- 主循环 ------------------------------------------------------------ #

    async def _drop_ws(self) -> None:
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                logger.debug("关闭 WS 时抛异常（忽略）", exc_info=True)

    async def run_forever(self) -> None:
        """主循环：读帧 → 处理 → 断了就重连。直到 :meth:`close` 被调用。

        错误处理是分层的：

        - **单帧解析错误**：记日志、丢掉这一帧，连接继续（在 ``_decode`` 里）
        - **连接级异常**（WS 关闭 / 网络断）：退出内层循环，进重连
        - **``CancelledError``**：向上抛，不做任何「优雅收尾」——
          取消是框架的收尾动作，我们照做就行
        """
        backoff = self._backoff_initial
        while not self._closed:
            if self._ws is None:
                try:
                    await self.connect()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if self._closed:
                        return
                    logger.warning(
                        "连接 Gateway 失败: %s；%.1fs 后重试", exc, backoff
                    )
                    await self._sleep(backoff)
                    backoff = min(backoff * 2 if backoff else 1.0, self._backoff_max)
                    self.reconnect_count += 1
                    continue
                # 连上了：退避归位，下次断线重新从 1s 起算。
                backoff = self._backoff_initial

            ws = self._ws
            if ws is None:  # pragma: no cover - connect() 成功必然有 ws
                continue

            self._reconnect_now = False
            reason = "closed"
            try:
                while not self._closed:
                    message = await ws.receive()
                    kind = _frame_kind(message)
                    if kind == "close":
                        reason = "closed"
                        break
                    if kind == "error":
                        reason = f"error: {getattr(message, 'data', '')}"
                        break
                    if kind in ("ping", "pong"):
                        continue
                    payload = self._decode(message)
                    if payload is None:
                        continue
                    await self._handle_payload(payload)
                    if self._reconnect_now:
                        reason = "reconnect"
                        break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                reason = f"{type(exc).__name__}: {exc}"
            finally:
                self._stop_heartbeat()
                await self._drop_ws()

            if self._closed:
                return

            self.reconnect_count += 1
            # op 7 / op 9 是「服务端让我们换连接」，立刻重连并重置退避。
            if self._reconnect_now:
                self._reconnect_now = False
                backoff = self._backoff_initial
                logger.info("按服务端要求重连（%s）", reason)
                continue

            logger.warning("Gateway 断开（%s），%.1fs 后重连", reason, backoff)
            await self._sleep(backoff)
            backoff = min(backoff * 2 if backoff else 1.0, self._backoff_max)

    async def _sleep(self, seconds: float) -> None:
        """可被 ``close()`` 打断的 sleep。

        为什么不用裸 ``asyncio.sleep``：``stop()`` 有 5 秒预算，而退避最长
        60 秒。裸睡会让关停卡满 60 秒然后被框架取消——日志里看起来像
        「插件 hang 住」。
        """
        if seconds <= 0:
            await asyncio.sleep(0)
            return
        deadline = asyncio.get_running_loop().time() + seconds
        while not self._closed:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return
            await asyncio.sleep(min(remaining, 0.05))

    async def close(self) -> None:
        """停掉心跳与连接。**幂等**。"""
        self._closed = True
        self._stop_heartbeat()
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                logger.debug("关闭 WS 时抛异常（忽略）", exc_info=True)


__all__ = [
    "BACKOFF_INITIAL",
    "BACKOFF_MAX",
    "DEFAULT_HEARTBEAT_INTERVAL",
    "DEFAULT_INTENTS",
    "GATEWAY_VERSION",
    "GatewayClient",
    "HELLO_TIMEOUT",
    "INTENT_BREAKDOWN",
    "INTENT_DIRECT_MESSAGES",
    "INTENT_GUILD_MESSAGES",
    "INTENT_GUILDS",
    "INTENT_MESSAGE_CONTENT",
    "MAX_MISSED_ACKS",
    "build_ws_url",
]
