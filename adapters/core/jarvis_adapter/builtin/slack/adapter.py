"""Slack 适配器：Socket Mode / Events API。

# 两条收消息路径

**Socket Mode**（``mode = "socket"``，推荐）
    ``apps.connections.open`` 换一个 wss URL，连上后 Slack 主动推事件。
    不需要公网、不需要配 Request URL。适合自托管。

**Events API**（``mode = "http"``）
    Slack POST 到你的公网 URL，必须校验 ``X-Slack-Signature``。
    签名算错的表现不是报错，而是「Slack 后台一直提示 URL 验证失败」——
    因为它在等你返回 200 的 challenge，而你返回了 401。

两条路的 ``convert`` 完全相同：都拿到一个 ``event_callback`` 信封。

# 为什么 Socket Mode 也要发 ACK

Slack 对每条推送的事件都有 ACK 要求（回 ``{"envelope_id": ...}``）。
不 ACK 时 Slack 会重投，而重投在客户端看来就是「同一条消息被处理了三次」。
去重能兜住，但那是第二道防线 —— ACK 是第一道。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from typing import Any, Mapping

from jarvis_adapter.errors import AdapterError
from jarvis_adapter.message import IncomingMessage, OutgoingMessage
from jarvis_adapter.plugin import AdapterPlugin
from . import convert as cv
from .api import SlackAPI, SlackAPIError

__all__ = ["SlackAdapter", "PLATFORM"]

PLATFORM = "slack"

MODE_SOCKET = "socket"
MODE_HTTP = "http"
VALID_MODES = frozenset({MODE_SOCKET, MODE_HTTP})

DEFAULT_BASE_URL = "https://slack.com/api"
#: 签名校验允许的时间偏移（秒）。Slack 官方的建议值是 5 分钟。
#: 太小会把网络慢的正常请求判成重放；太大则给重放留了窗口。
SIGNATURE_TOLERANCE_SECONDS = 300


class SlackAdapter(AdapterPlugin):
    """Slack 适配器。"""

    name = PLATFORM
    version = "1.0.0"
    description = "Slack 适配器（Socket Mode / Events API）"

    def __init__(self) -> None:
        super().__init__()
        self._api: SlackAPI | None = None
        self._socket_task: asyncio.Task[Any] | None = None
        self._stopping = False
        self._started = False

        self._bot_user_id = ""
        """自己在 Slack 的 user id（``U...``）。``auth.test`` 拿到。

        没有它就无法判断「这条消息是不是我自己发的」，
        也就无法阻止自问自答。
        """
        self._bot_id = ""
        """bot id（``B...``）。判断 ``bot_id`` 字段用。"""

        self._seen: dict[str, float] = {}
        """去重表：``event_id``/``ts`` → 首次见到的时间戳。

        Slack 会重投（ACK 丢失、网络抖动）。没有这张表，一条消息可能被
        处理多次 —— 用户看到重复回复，且记忆里写进多份。
        """

        self._dedupe_window = 300.0

        self._webhook_runner: Any = None
        self._webhook_site: Any = None
        self._webhook_port: int = 0

    # ------------------------------------------------------------------ #
    # 构造（测试可覆盖）
    # ------------------------------------------------------------------ #

    def _make_api(
        self, token: str, base_url: str, app_token: str = "", sleep: Any = None
    ) -> SlackAPI:
        """造 ``SlackAPI``。单独一个方法让测试整段替换。"""
        kwargs: dict[str, Any] = {"base_url": base_url, "app_token": app_token}
        if sleep is not None:
            kwargs["sleep"] = sleep
        return SlackAPI(token, **kwargs)

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #

    async def start(self) -> None:
        """验证凭据、拿 bot 身份、起收消息通道。**不阻塞**。"""
        if self._started:
            self.ctx.logger.debug("已启动，忽略重复 start")
            return

        cfg = self.ctx.config
        token = str(cfg.get("bot_token", "") or "").strip()
        if not token:
            raise RuntimeError("配置缺少 bot_token，无法连接 Slack")

        base_url = str(cfg.get("base_url", DEFAULT_BASE_URL) or DEFAULT_BASE_URL)
        app_token = str(cfg.get("app_token", "") or "").strip()
        mode = str(cfg.get("mode", MODE_SOCKET) or MODE_SOCKET).strip().lower()
        if mode not in VALID_MODES:
            raise RuntimeError(
                f"mode={mode!r} 不支持，可选 {sorted(VALID_MODES)}（默认 socket）"
            )

        try:
            self._dedupe_window = float(
                cfg.get("dedupe_window_seconds", 300) or 300
            )
        except (TypeError, ValueError):
            self._dedupe_window = 300.0

        self._api = self._make_api(token, base_url, app_token)

        # auth.test 同时验证凭据与拿身份。失败就启动失败 ——
        # 让问题在启动时暴露，而不是等第一条消息。
        try:
            me = await self._api.auth_test()
        except SlackAPIError as exc:
            raise RuntimeError(f"Slack 凭据无效: {exc}") from exc

        self._bot_user_id = str(me.get("user_id") or "")
        self._bot_id = str(me.get("bot_id") or "")
        self.ctx.logger.info(
            "Slack 身份已确认 user=%s bot=%s team=%s",
            self._bot_user_id,
            self._bot_id,
            me.get("team"),
        )

        if mode == MODE_SOCKET:
            if not app_token:
                raise RuntimeError(
                    "socket 模式需要 app_token（xapp-...）："
                    "在 Slack 后台「Basic Information → App-Level Tokens」生成，"
                    "scope 至少要有 connections:write"
                )
            self._socket_task = asyncio.create_task(self._socket_loop())
            self._socket_task.add_done_callback(self._on_socket_done)
            self.ctx.logger.info("Slack Socket Mode 已启动")
        else:
            await self._start_http_mode(cfg)

        self._started = True

    async def stop(self) -> None:
        """收尾。**必须幂等** —— 框架可能在异常路径上再调一次。"""
        self._stopping = True

        task = self._socket_task
        self._socket_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

        if self._webhook_site is not None:
            try:
                await self._webhook_site.stop()
            except Exception:  # noqa: BLE001
                pass
            self._webhook_site = None
        if self._webhook_runner is not None:
            try:
                await self._webhook_runner.cleanup()
            except Exception:  # noqa: BLE001
                pass
            self._webhook_runner = None

        if self._api is not None:
            await self._api.close()
            self._api = None

        self._started = False

    # ------------------------------------------------------------------ #
    # Socket Mode
    # ------------------------------------------------------------------ #

    async def _socket_loop(self) -> None:
        """连 wss、收事件、ACK、断线重连。

        重连是必须的：Slack 的 wss 连接大约每小时会被服务端主动断开一次
        （换节点）。不重连的表现是「跑了一小时之后突然不说话了」。
        """
        backoff = 1.0
        while not self._stopping:
            try:
                await self._socket_once()
                backoff = 1.0  # 正常退出（服务端关闭）也重置退避
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                if self._stopping:
                    return
                self.ctx.logger.warning(
                    "Slack Socket 断开（%s），%.0f 秒后重连", exc, backoff
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60.0)

    async def _socket_once(self) -> None:
        """一次完整的 wss 会话。连接关闭即返回。"""
        assert self._api is not None
        url = await self._api.open_connection()

        import aiohttp

        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(url, heartbeat=30) as ws:
                self.ctx.logger.debug("Slack wss 已连接")
                async for raw in ws:
                    if self._stopping:
                        break
                    if raw.type == aiohttp.WSMsgType.TEXT:
                        await self._handle_socket_frame(ws, raw.data)
                    elif raw.type in (
                        aiohttp.WSMsgType.CLOSED,
                        aiohttp.WSMsgType.ERROR,
                    ):
                        break

    async def _handle_socket_frame(self, ws: Any, data: str) -> None:
        """处理一帧：先 ACK，再转消息。

        **ACK 必须最先发**：Slack 有 3 秒 ACK 期限，超时就重投。
        处理消息（含调用模型）可能要几十秒，等处理完再 ACK 一定超时。
        """
        try:
            payload = json.loads(data)
        except json.JSONDecodeError:
            self.ctx.logger.warning("Slack 帧不是合法 JSON，已丢弃")
            return
        if not isinstance(payload, Mapping):
            return

        envelope_id = payload.get("envelope_id")
        if isinstance(envelope_id, str) and envelope_id:
            try:
                await ws.send_json({"envelope_id": envelope_id})
            except Exception as exc:  # noqa: BLE001
                self.ctx.logger.warning("Slack ACK 发送失败: %s", exc)

        ptype = payload.get("type")
        if ptype == "hello":
            self.ctx.logger.debug("Slack hello 收到")
            return
        if ptype == "disconnect":
            # 服务端要求主动断开换节点。抛出让外层重连。
            raise ConnectionResetError("Slack 要求重连（disconnect 帧）")

        # event_callback 才带事件体
        await self._dispatch_payload(payload)

    def _on_socket_done(self, task: asyncio.Task[Any]) -> None:
        """循环意外结束时记录原因。

        不在这里重启 —— 重连逻辑在 ``_socket_loop`` 内部。
        这里只保证「异常不会被静默吞掉」。
        """
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None and not self._stopping:
            self.ctx.logger.error("Slack Socket 循环意外退出: %s", exc)

    # ------------------------------------------------------------------ #
    # Events API（HTTP）
    # ------------------------------------------------------------------ #

    async def _start_http_mode(self, cfg: Mapping[str, Any]) -> None:
        """起一个 aiohttp 服务接 Slack 回调。"""
        secret = str(cfg.get("signing_secret", "") or "").strip()
        if not secret:
            raise RuntimeError(
                "http 模式需要 signing_secret："
                "不填等于允许任何人往这个端口 POST 假消息"
            )

        import aiohttp.web as web

        bind = str(cfg.get("webhook_bind", "0.0.0.0") or "0.0.0.0")
        port = int(cfg.get("webhook_port", 8893) or 8893)
        path = str(cfg.get("webhook_path", "/slack/events") or "/slack/events")

        app = web.Application()
        app.router.add_post(path, self._handle_http_event)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, bind, port)
        await site.start()

        self._webhook_runner = runner
        self._webhook_site = site
        self._webhook_port = port
        self.ctx.logger.info("Slack Events API 监听 %s:%d%s", bind, port, path)

    def _verify_signature(
        self, secret: str, timestamp: str, body: bytes, signature: str
    ) -> bool:
        """校验 ``X-Slack-Signature``。

        算法：``v0=HMAC_SHA256(signing_secret, "v0:" + timestamp + ":" + body)``

        时间戳也要校验：只验签名不验时间，攻击者可以重放一年前的合法请求。
        """
        if not secret or not timestamp or not signature:
            return False
        try:
            ts = int(timestamp)
        except (TypeError, ValueError):
            return False
        if abs(time.time() - ts) > SIGNATURE_TOLERANCE_SECONDS:
            return False

        base = b"v0:" + timestamp.encode() + b":" + body
        expected = "v0=" + hmac.new(
            secret.encode(), base, hashlib.sha256
        ).hexdigest()
        # compare_digest 防时序侧信道
        return hmac.compare_digest(expected, signature)

    async def _handle_http_event(self, request: Any) -> Any:
        """处理一次回调。"""
        import aiohttp.web as web

        cfg = self.ctx.config
        secret = str(cfg.get("signing_secret", "") or "").strip()
        body = await request.read()
        ts = request.headers.get("X-Slack-Request-Timestamp", "")
        sig = request.headers.get("X-Slack-Signature", "")

        if not self._verify_signature(secret, ts, body, sig):
            # 401 而不是 403：Slack 后台把 401 显示成「签名校验失败」，
            # 比一个笼统的 403 更容易定位。
            return web.Response(status=401, text="invalid signature")

        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            return web.Response(status=400, text="bad json")
        if not isinstance(payload, Mapping):
            return web.Response(status=400, text="bad payload")

        # URL 验证挑战：必须原样回 challenge，否则后台存不下配置。
        if payload.get("type") == "url_verification":
            return web.json_response({"challenge": payload.get("challenge", "")})

        # 立刻回 200，再异步处理 —— Slack 要求 3 秒内响应。
        asyncio.create_task(self._dispatch_payload(payload))
        return web.Response(status=200, text="ok")

    # ------------------------------------------------------------------ #
    # 消息分发
    # ------------------------------------------------------------------ #

    async def _dispatch_payload(self, payload: Mapping[str, Any]) -> None:
        """把一条事件转成框架消息并发出去。"""
        key = cv.dedupe_key(payload)
        if key and self._is_duplicate(key):
            self.ctx.logger.debug("重复事件，已跳过 key=%s", key)
            return

        prefix = str(self.ctx.config.get("command_prefix", "/") or "/")
        msg = cv.event_to_message(
            payload, bot_user_id=self._bot_user_id, command_prefix=prefix
        )
        if msg is None:
            return

        try:
            await self.emit(msg)
        except Exception as exc:  # noqa: BLE001
            self.ctx.logger.error("消息交给框架失败: %s", exc)

    def _is_duplicate(self, key: str) -> bool:
        """去重。同时做一次过期清理（避免表无限增长）。"""
        now = time.monotonic()
        # 惰性清理：只在表变大时扫一遍，避免每条消息都 O(n)
        if len(self._seen) > 1024:
            cutoff = now - self._dedupe_window
            self._seen = {k: v for k, v in self._seen.items() if v >= cutoff}

        first = self._seen.get(key)
        if first is not None and now - first <= self._dedupe_window:
            return True
        self._seen[key] = now
        return False

    # ------------------------------------------------------------------ #
    # 发消息
    # ------------------------------------------------------------------ #

    async def send(self, msg: OutgoingMessage) -> None:
        """把回复发回 Slack。

        ``channel_id`` 已经是框架解析好的频道（可能带 ``:thread_ts`` 后缀，
        那是 ``convert`` 在生成 session_id 时编进去的，这里要拆回来）。
        """
        if self._api is None:
            raise AdapterError("Slack 适配器尚未启动，无法发送")

        channel, thread_ts = cv.parse_channel_id(msg.channel_id)
        if not channel:
            raise AdapterError(f"无法解析频道: {msg.channel_id!r}")

        # 引用回复优先用框架给的 reply_to_id（它就是原消息 ts）
        if not thread_ts and msg.reply_to_id:
            thread_ts = msg.reply_to_id

        text = msg.text or ""
        if not text.strip():
            # 空消息 Slack 会报 no_text。静默跳过而不是抛错 ——
            # 模型偶尔返回空串，那不该让整轮失败。
            self.ctx.logger.debug("空回复，跳过发送 channel=%s", msg.channel_id)
            return

        try:
            await self._api.send_message(channel, text, thread_ts=thread_ts)
        except SlackAPIError as exc:
            raise AdapterError(f"Slack 发送失败: {exc}") from exc
