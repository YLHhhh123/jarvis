"""WebSocket 服务端：基于 ``aiocqhttp`` 的反向 WS（NapCat 主动连过来）。

为什么不自建 WebSocket 服务端
-----------------------------
反向 WS 的坑不在「怎么接一个 websocket」，而在这些地方：

1. **echo 匹配**：每个 action 请求要带 ``echo``，回包靠它找回对应的 Future。
   自己写一遍就是把 aiocqhttp 的 ``ResultStore`` 再实现一次。
2. **连接身份**：NapCat 在 header 里带 ``X-Self-ID`` 和 ``X-Client-Role``；
   ``role=universal`` 时同一条连接既收事件又收 action 回包，不同账号要按
   ``self_id`` 分开存，否则给 A 号发的消息会从 B 号的连接吐出去。
3. **超时与断线**：action 发出后连接断了，必须让等待中的 Future 失败而不是
   永远挂着。
4. **Quart/ASGI 生命周期**：handler 抛异常会把连接带崩。

这些 ``aiocqhttp`` 都处理好了，而且 AstrBot 生产环境跑的就是它。所以这里
**继承并覆盖，不重写**：

- ``_handle_wsr``：接管 accessToken 校验，支持
  ``Authorization: Bearer/Token <token>`` 与 ``?access_token=<token>``；
  原生实现只认前者的 header。
- ``_stream``：收包循环。非法 JSON / 非对象 payload **记日志但不断连接**
  （原生是静默 continue，排障时看不到任何痕迹）。
- ``_handle_event``：把事件直接交给 dispatcher，不走 EventBus——我们只有
  一个消费者，Bus 的订阅/钩子机制在这里是纯开销。
- 心跳看门狗：某条连接超过 ``heartbeat_timeout_seconds`` 没有任何数据就主动
  关闭，避免「TCP 还连着但消息再也不来」的假死。

路径
----
``CQHttp`` 在 ``__init__`` 里注册 ``/ws``、``/ws/event``、``/ws/api`` 三个
websocket 端点。NapCat 配的是 ``ws://127.0.0.1:6221/ws``，正好命中 ``/ws``。
配置里的 ``path`` 只用于启动时校验与日志——换路径需要在 ``server_app`` 上
额外加路由，不为一个罕见需求增加复杂度；配成非 ``/ws`` 会告警。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping

from aiocqhttp import CQHttp
from aiocqhttp.api_impl import ResultStore
from quart import abort, websocket

from .config import AppConfig
from .dispatcher import MessageSender
from .onebot import describe_event

logger = logging.getLogger(__name__)

#: 与 OneBot v11 规范一致的 Authorization 头格式（Bearer 与 Token 都认）
_AUTH_RE = re.compile(r"(?:[Tt]oken|[Bb]earer)\s+(?P<token>\S+)")


@dataclass(slots=True)
class ConnectionState:
    """一条 NapCat 连接的运行时状态。"""

    self_id: str
    role: str
    peer: str
    connected_at: float
    last_seen_at: float
    events: int = 0
    results: int = 0
    garbage: int = 0

    def touch(self) -> None:
        self.last_seen_at = time.monotonic()

    def idle_seconds(self) -> float:
        return time.monotonic() - self.last_seen_at

    def alive_seconds(self) -> float:
        return time.monotonic() - self.connected_at


class QQServer(CQHttp, MessageSender):
    """反向 WS 服务端 + 发送实现。

    同时实现 :class:`~jarvis_qq_adapter.dispatcher.MessageSender`，这样
    dispatcher 只依赖一个对象就能把消息发回去。
    """

    def __init__(
        self,
        config: AppConfig,
        on_event: Callable[[Mapping[str, Any]], Awaitable[Any]],
    ) -> None:
        # 先设自己的字段：父类 __init__ 会注册路由，路由在被调用时才读 _config，
        # 但保险起见先准备好。
        self._config = config
        self._on_event = on_event
        self._connections: dict[int, ConnectionState] = {}
        self._watchdog: asyncio.Task[None] | None = None
        self._exception_handler: Any = None
        self._previous_handler: Any = None

        super().__init__(
            import_name="jarvis_qq_adapter",
            access_token=None,  # 校验自己接管，见 _check_token
            api_timeout_sec=config.jarvis.timeout_seconds,
        )

        if config.server.path != "/ws":
            logger.warning(
                "配置的 server.path=%r，但 aiocqhttp 只注册 /ws、/ws/event、/ws/api；"
                "NapCat 请连 ws://<host>:<port>/ws",
                config.server.path,
            )

        self.server_app.before_serving(self._start_watchdog)
        # 压下 hypercorn 在拒绝握手时打的已知无害 traceback（见 _quiet_handshake_reject）
        self.server_app.after_serving(self._restore_asyncio_handler)

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #

    async def _start_watchdog(self) -> None:
        self._watchdog = asyncio.create_task(self._watchdog_loop())
        self._quiet_handshake_reject()
        logger.info(
            "心跳看门狗已启动 timeout=%.0fs",
            self._config.behavior.heartbeat_timeout_seconds,
        )

    # -- 压下 hypercorn 的无害 traceback ----------------------------------- #

    _HYPERCORN_H11_NOISE = "can't handle event type Response"

    def _quiet_handshake_reject(self) -> None:
        """过滤 hypercorn 在「abort 后重复发错误响应」时抛的 h11 异常。

        复现路径：WS 握手阶段 ``abort(403)`` → hypercorn 发出 403 → h11 进入
        DONE 状态 → hypercorn 又走一次 ``_send_error_response`` →
        ``h11.LocalProtocolError: can't handle event type Response when
        role=SERVER and state=DONE`` → asyncio 的默认 handler 打一整屏 traceback。

        这是 hypercorn 的实现缺陷（同一错误响应发两次），对功能无影响：客户端
        确实收到了 403。但每次错误 token 都刷几十行 traceback，会把有效日志埋掉。
        所以在 event loop 层挂一个只过滤这一个异常的处理器，其它异常照常记录。
        """
        loop = asyncio.get_running_loop()
        self._previous_handler = loop.get_exception_handler()
        previous = self._previous_handler

        def handler(loop_: asyncio.AbstractEventLoop, context: dict) -> None:
            exc = context.get("exception")
            if exc is not None and self._HYPERCORN_H11_NOISE in str(exc):
                logger.debug("已过滤 hypercorn 握手拒绝时的重复响应异常")
                return
            if previous is not None:
                previous(loop_, context)
            else:
                loop_.default_exception_handler(context)

        self._exception_handler = handler
        loop.set_exception_handler(handler)

    async def _restore_asyncio_handler(self) -> None:
        loop = asyncio.get_running_loop()
        current = getattr(self, "_exception_handler", None)
        if current is not None and loop.get_exception_handler() is current:
            loop.set_exception_handler(getattr(self, "_previous_handler", None))

    async def shutdown(self) -> None:
        if self._watchdog is not None:
            self._watchdog.cancel()
            try:
                await self._watchdog
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("看门狗退出时异常")
            self._watchdog = None

    # ------------------------------------------------------------------ #
    # 鉴权
    # ------------------------------------------------------------------ #

    def _peer(self) -> str:
        try:
            addr = websocket.remote_addr
            return f"{addr[0]}:{addr[1]}" if addr else "?"
        except Exception:
            return "?"

    def _check_token(self) -> bool:
        """校验 accessToken。

        顺序：先 header（NapCat 默认走这个），再 query。query 传 token 会进
        访问日志，只在 header 缺失时才接受并告警。
        """
        expected = self._config.server.access_token
        if not expected:
            return True  # 没配 token = 不校验（本机回环 / 测试场景）

        header = (websocket.headers.get("Authorization") or "").strip()
        m = _AUTH_RE.fullmatch(header)
        if m is not None:
            if m.group("token") == expected:
                return True
            logger.warning("WebSocket 鉴权失败：header token 不匹配 peer=%s", self._peer())
            return False

        query_token = websocket.args.get("access_token")
        if query_token is not None:
            if query_token == expected:
                logger.warning(
                    "WebSocket 用 query 传 token（会进访问日志，建议改 header）peer=%s",
                    self._peer(),
                )
                return True
            logger.warning("WebSocket 鉴权失败：query token 不匹配 peer=%s", self._peer())
            return False

        logger.warning(
            "WebSocket 鉴权失败：缺少 Authorization header peer=%s", self._peer()
        )
        return False

    # ------------------------------------------------------------------ #
    # 连接处理（覆盖父类）
    # ------------------------------------------------------------------ #

    async def _handle_wsr(self) -> None:  # type: ignore[override]
        if not self._check_token():
            # 403 而非 401：token 错了属于「禁止」。401 会诱发部分客户端的
            # 自动重试，403 更容易让它停下来等人工修配置。
            abort(403)

        role = (websocket.headers.get("X-Client-Role") or "").lower()
        self_id = websocket.headers.get("X-Self-ID") or "unknown"

        if role == "event":
            await self._stream(role, self_id, event_only=True)
        elif role in ("api", "universal"):
            await self._stream(role, self_id, event_only=False)
        else:
            logger.warning(
                "未知的 X-Client-Role=%r peer=%s（NapCat 应为 universal）",
                role,
                self._peer(),
            )
            abort(400)

    async def _stream(self, role: str, self_id: str, *, event_only: bool) -> None:
        """统一的收包循环。

        ``event_only=True``（role=event）时只处理事件；否则一条连接同时收
        事件和 action 回包（role=universal / api）。
        """
        conn = ConnectionState(
            self_id=self_id,
            role=role,
            peer=self._peer(),
            connected_at=time.monotonic(),
            last_seen_at=time.monotonic(),
        )
        self._connections[id(websocket._get_current_object())] = conn

        if event_only:
            self._add_wsr_event_client()
        else:
            self._add_wsr_api_client()
            self._add_wsr_event_client()

        logger.info(
            "NapCat 已连接 self_id=%s role=%s peer=%s（当前 %d 条连接）",
            self_id,
            role,
            conn.peer,
            len(self._connections),
        )

        try:
            while True:
                try:
                    raw = await websocket.receive()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.info("连接读取结束 self_id=%s: %s", self_id, exc)
                    return

                conn.touch()

                if isinstance(raw, bytes):
                    try:
                        raw = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        conn.garbage += 1
                        logger.warning("收到非 UTF-8 字节帧，已丢弃 self_id=%s", self_id)
                        continue

                try:
                    payload = json.loads(raw)
                except (ValueError, TypeError):
                    # 关键：**不断连接**。一条脏数据不该把整个账号踢下线。
                    conn.garbage += 1
                    logger.warning(
                        "收到非法 JSON，已丢弃（连接保持）self_id=%s head=%r",
                        self_id,
                        raw[:120],
                    )
                    continue

                if not isinstance(payload, dict):
                    conn.garbage += 1
                    logger.warning(
                        "收到非对象 payload（%s），已丢弃 self_id=%s",
                        type(payload).__name__,
                        self_id,
                    )
                    continue

                if "post_type" in payload:
                    conn.events += 1
                    self._spawn_event(payload)
                elif event_only:
                    conn.garbage += 1
                    logger.warning(
                        "event 连接收到非事件 payload，已丢弃 self_id=%s keys=%s",
                        self_id,
                        list(payload)[:8],
                    )
                else:
                    conn.results += 1
                    ResultStore.add(payload)
        finally:
            self._remove_wsr_event_client()
            if not event_only:
                self._remove_wsr_api_client()
            self._connections.pop(id(websocket._get_current_object()), None)
            logger.info(
                "NapCat 断开 self_id=%s peer=%s 存活=%.0fs 事件=%d 回包=%d 脏帧=%d",
                self_id,
                conn.peer,
                conn.alive_seconds(),
                conn.events,
                conn.results,
                conn.garbage,
            )

    # ------------------------------------------------------------------ #
    # 事件下发
    # ------------------------------------------------------------------ #

    async def _handle_event(self, payload: dict[str, Any]) -> Any:  # type: ignore[override]
        """覆盖父类：事件直接交给 dispatcher，不走 EventBus。

        父类会构造 ``Event`` 对象并 emit 到 bus。我们只有一个消费者，直接
        调回调少一层间接；而且可以保留原始 dict（dispatcher 只认 dict）。
        返回 ``None`` 表示不给 NapCat 回任何东西（我们从不做「快速操作」）。
        """
        await self._on_event(payload)
        return None

    def _spawn_event(self, payload: Mapping[str, Any]) -> None:
        """每个事件一个 task，避免慢事件阻塞收包。

        注意：并发安全由 dispatcher 的 per-session 锁保证，这里只管别堵住
        收包循环。
        """

        async def runner() -> None:
            try:
                await self._on_event(payload)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("事件处理未捕获异常 event=%s", describe_event(payload))

        asyncio.create_task(runner())

    # ------------------------------------------------------------------ #
    # 看门狗
    # ------------------------------------------------------------------ #

    @property
    def connection_count(self) -> int:
        return len(self._connections)

    def connection_summary(self) -> str:
        if not self._connections:
            return "无连接"
        return ", ".join(
            f"self_id={c.self_id}({c.role}) idle={c.idle_seconds():.0f}s"
            for c in self._connections.values()
        )

    async def _watchdog_loop(self) -> None:
        """周期性检查连接是否假死。

        NapCat 每 30s 发一次 ``meta_event.heartbeat``（可配）。超过阈值（默认
        300s）一个字节都没收到，说明连接已不可用（TCP 没 FIN 但对端不干活），
        主动 close 让 NapCat 重连。**不主动 ping**：OneBot v11 没有标准 ping，
        发未知 action 会让部分实现报错。
        """
        timeout = self._config.behavior.heartbeat_timeout_seconds
        interval = max(5.0, min(30.0, timeout / 4))

        while True:
            await asyncio.sleep(interval)
            try:
                stale = [
                    (key, conn)
                    for key, conn in list(self._connections.items())
                    if conn.idle_seconds() > timeout
                ]
                if not stale:
                    continue
                for key, conn in stale:
                    logger.warning(
                        "连接 self_id=%s 已 %.0fs 无数据，判定假死，主动关闭",
                        conn.self_id,
                        conn.idle_seconds(),
                    )
                    self._connections.pop(key, None)
                await self._close_stale([c for _, c in stale])
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("心跳看门狗异常（继续运行）")

    async def _close_stale(self, stale: list[ConnectionState]) -> None:
        """关闭假死连接。

        aiocqhttp 没暴露「按 self_id 关闭」的接口，这里从它内部的
        ``_wsr_event_clients`` / ``_wsr_api_clients`` 里按 ``X-Self-ID``
        找到对应 ws 再关。找不到就算了——下一轮看门狗会重试。
        """
        stale_ids = {c.self_id for c in stale}
        event_clients = getattr(self, "_wsr_event_clients", set())
        api_clients = getattr(self, "_wsr_api_clients", {})

        for ws in list(event_clients):
            sid = self._ws_self_id(ws)
            if sid in stale_ids:
                await self._close_ws(ws, sid)

        for sid, ws in list(api_clients.items()):
            if str(sid) in stale_ids:
                await self._close_ws(ws, str(sid))

    @staticmethod
    def _ws_self_id(ws: Any) -> str:
        try:
            return str(ws.headers.get("X-Self-ID", ""))
        except Exception:
            return ""

    @staticmethod
    async def _close_ws(ws: Any, sid: str) -> None:
        try:
            await ws.close(code=1001, reason="heartbeat timeout")
            logger.info("已关闭假死连接 self_id=%s", sid)
        except Exception as exc:
            logger.warning("关闭假死连接失败 self_id=%s: %s", sid, exc)

    # ------------------------------------------------------------------ #
    # MessageSender 实现
    # ------------------------------------------------------------------ #

    async def send_group(
        self, group_id: int, text: str, self_id: int | None = None
    ) -> None:
        params: dict[str, Any] = {
            "message_type": "group",
            "group_id": int(group_id),
            "message": [{"type": "text", "data": {"text": text}}],
        }
        # 多账号时必须有 self_id，否则 aiocqhttp 无法在多条 API 连接中做选择
        if self_id is not None:
            params["self_id"] = int(self_id)
        await self.send_msg(**params)

    async def send_private(
        self, user_id: int, text: str, self_id: int | None = None
    ) -> None:
        params: dict[str, Any] = {
            "message_type": "private",
            "user_id": int(user_id),
            "message": [{"type": "text", "data": {"text": text}}],
        }
        if self_id is not None:
            params["self_id"] = int(self_id)
        await self.send_msg(**params)

    # ------------------------------------------------------------------ #
    # 元事件日志
    # ------------------------------------------------------------------ #

    def log_meta(self, payload: Mapping[str, Any]) -> None:
        """meta_event 只记日志：``lifecycle.connect`` 打「已连接」。"""
        meta_type = payload.get("meta_event_type")
        if meta_type == "lifecycle":
            if payload.get("sub_type") == "connect":
                logger.info(
                    "已连接（lifecycle.connect）self_id=%s", payload.get("self_id")
                )
            else:
                logger.info(
                    "生命周期事件 sub_type=%s self_id=%s",
                    payload.get("sub_type"),
                    payload.get("self_id"),
                )
        elif meta_type == "heartbeat":
            logger.debug(
                "心跳 self_id=%s interval=%sms status=%r",
                payload.get("self_id"),
                payload.get("interval"),
                payload.get("status"),
            )
        else:
            logger.info("元事件 %s", describe_event(payload))
