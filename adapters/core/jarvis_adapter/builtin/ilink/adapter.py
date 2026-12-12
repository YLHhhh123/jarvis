"""ILinkAdapter：微信 iLink（ClawBot）适配器插件。

职责边界（框架 vs 插件）
----------------------
框架负责：要不要回（Router）、session_id（Session）、调 Jarvis（Brain）、
长回复分段。**插件只管四件事**：

1. 登录（扫码或直接用已保存的 token）；
2. 长轮询 ``getupdates`` 收消息，游标持久化；
3. 把 iLink 消息结构转成 :class:`IncomingMessage`（在 ``convert.py``）；
4. 把 :class:`OutgoingMessage` 通过 ``sendmessage`` 发出去（回带 context_token）。

所以本文件里没有任何「要不要回」的判断——那些已经在 ``convert.py``
算成布尔标记了。

连接模型
--------
iLink 是**纯 HTTP 长轮询**，不是 WebSocket：

::

    while not stopped:
        POST /ilink/bot/getupdates  {get_updates_buf: <游标>}
        ← 服务端 hold 住 35 秒，有消息就立刻回
        ← {ret:0, msgs:[...], get_updates_buf:<新游标>}

所以 ``start()`` 里把循环丢进 ``asyncio.create_task``，自己立刻返回；
``stop()`` 置 stop 事件 + cancel task。

三个必须持久化的东西
--------------------
1. **``get_updates_buf``（游标）**：服务端只给增量。没有游标 = 每次从
   「现在」开始 = 掉线期间的消息全丢。
2. **``context_token``（按对方 id）**：回复时必须原样带回，否则服务端
   不知道你在回哪条会话。官方文档原话：*"contextToken is issued
   per-message by the Weixin getupdates API and must be echoed verbatim
   in every outbound send"*。
3. **token + base_url**：``base_url`` 是登录时服务端下发的，**不是常量**。

三个都写在同一个 JSON 状态文件里（``state_file``），原子写 + 0600。
为什么合成一个文件而不是三个：token 失效时运维要手动清掉「整套登录态」，
三个文件容易出现「清了 token 忘了游标」的半残状态。

关于 ``base_url`` 覆盖（最容易漏的一条）
--------------------------------------
``confirmed`` 响应里的 ``baseurl`` **必须覆盖**配置里的默认值。漏了的表现是
「登录成功、getUpdates 一直空返回」——账号被调度到了别的集群，请求打到了
不认识的 host。这里的实现：

1. ``login_flow`` 就地改 ``api.base_url`` 并写进状态文件；
2. ``start()`` 里 **再**用状态文件的 ``base_url`` 覆盖一次（防止「配置里
   写了默认值，把状态文件里正确的值盖掉」）；
3. ``_effective_base_url()`` 是所有拼 URL 的必经之路。

只有私聊，没有群聊
------------------
iLink 协议层硬限制：官方客户端 ``chatTypes: ["direct"]``、
``groupPolicy: "disabled"``、``group_id`` 零处读取。``is_group`` 恒
``False`` 是**协议事实**，不是没实现（见 README「已知限制」）。

发送侧只有文本
--------------
框架的 ``OutgoingMessage`` 只有 ``text``（没有媒体字段），所以 ``send()``
只发文本。图片/文件/语音的**上传能力**在 ``api.py`` 里是完整实现并测试过的
（``upload_and_build_item``），等框架的消息契约支持媒体时直接接上即可——
这不是缺口，而是「上层目前还没有表达媒体的字段」。
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any, Mapping

from jarvis_adapter.errors import AdapterError
from jarvis_adapter.message import OutgoingMessage
from jarvis_adapter.plugin import AdapterPlugin

from .api import (
    DEFAULT_BASE_URL,
    DEFAULT_BOT_TYPE,
    DEFAULT_CDN_BASE_URL,
    DEFAULT_LONGPOLL_MS,
    ILinkAPI,
    ILinkAPIError,
    ILinkNetworkError,
    ILinkTokenStale,
)
from .convert import PLATFORM, message_to_incoming
from .login import (
    DEFAULT_QR_POLL_INTERVAL,
    DEFAULT_QR_POLL_TIMEOUT_SECONDS,
    DEFAULT_STATE_FILE,
    LoginState,
    _state_from_confirmed,
    get_qrcode,
    login_flow,
    poll_qrcode_status,
    read_state_raw,
    render_qrcode,
    resolve_state_path,
    write_json_atomic,
)

logger = logging.getLogger(__name__)

#: 连续失败多少次之后进入长退避。对齐 AstrBot ``MAX_CONSECUTIVE_FAILURES=3``。
MAX_CONSECUTIVE_FAILURES = 3

#: 普通失败后的重试间隔（秒）。对齐 AstrBot ``RETRY_DELAY_MS=2000``。
RETRY_DELAY_SECONDS = 2.0

#: 连续失败达到上限后的退避（秒）。对齐 AstrBot ``BACKOFF_DELAY_MS=30000``。
BACKOFF_DELAY_SECONDS = 30.0

#: token 失效（-14）后的轮询间隔（秒）。
#:
#: AstrBot 的做法是「整个账号暂停 1 小时再试」（``SESSION_PAUSE_DURATION_MS``）。
#: 这里取 10 分钟：既不刷服务端日志，也不至于让「运维刚重扫完码」等一小时
#: 才恢复。**没有 refresh 接口**，所以这段时间里无论怎么试都不会成功。
STALE_TOKEN_PAUSE_SECONDS = 600.0

#: 去重窗口大小。iLink 在「没及时收到 200」时可能重推同一条消息。
DEDUPE_WINDOW = 2048

#: 空轮之后的极小间隔（秒）。见 ``_poll_loop`` 里「防自旋」的注释。
EMPTY_ROUND_DELAY_SECONDS = 0.05

#: 默认单条文本上限（字符）。协议侧 ``textChunkLimit`` 是 4000，
#: 但服务端硬限制未知；保守取 2000（研究文档 §发消息 的建议）。
DEFAULT_MAX_TEXT_CHARS = 2000

#: ``stop()`` 等轮询任务收尾的上限（秒）。框架总预算 5 秒，这里留余量。
_SHUTDOWN_GRACE_SECONDS = 3.0


class ILinkAdapter(AdapterPlugin):
    """微信 iLink 适配器（实验性，仅私聊）。"""

    name = "ilink"
    version = "0.1.0"
    description = "微信 iLink 适配器（实验性，仅私聊）"

    def __init__(self) -> None:
        super().__init__()
        self._api: ILinkAPI | None = None
        self._poll_task: asyncio.Task[Any] | None = None
        self._stop_event: asyncio.Event | None = None
        self._started = False

        self._state_path: Path | None = None
        """状态文件绝对路径。``start()`` 里算出来，之后一直用它。"""

        self._login: LoginState = LoginState()
        """当前登录产物（token / base_url / bot_id / user_id）。"""

        self._cursor: str = ""
        """``get_updates_buf``。空串表示「从头开始」（首次启动的正确值）。"""

        self._context_tokens: dict[str, str] = {}
        """对方 id → context_token。回复时必须带回。"""

        self._longpoll_ms: int = DEFAULT_LONGPOLL_MS
        """下次长轮询的时长（毫秒）。服务端可在响应里下发改它。"""

        self._seen_ids: dict[str, None] = {}
        """最近见过的 message_id，用于挡重推。dict 保序，超额时按比例丢最老的。"""

        self._consecutive_failures = 0
        self._max_text_chars = DEFAULT_MAX_TEXT_CHARS
        self._command_prefix = "/"

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #

    async def start(self) -> None:
        """登录 + 起长轮询。**不阻塞**（框架 ``await`` 它）。"""
        if self._started:
            self.ctx.logger.debug("已启动，忽略重复 start")
            return

        cfg = self.ctx.config
        self._command_prefix = str(cfg.get("command_prefix", "/") or "")
        self._max_text_chars = _positive_int(
            cfg.get("max_text_chars", DEFAULT_MAX_TEXT_CHARS),
            DEFAULT_MAX_TEXT_CHARS,
        )

        state_dir = Path(str(cfg.get("state_dir", "") or "") or ".")
        state_file = str(cfg.get("state_file", DEFAULT_STATE_FILE) or DEFAULT_STATE_FILE)
        self._state_path = resolve_state_path(state_dir, state_file)

        configured_base = str(cfg.get("base_url", DEFAULT_BASE_URL) or DEFAULT_BASE_URL)
        cdn_base = str(cfg.get("cdn_base_url", "") or "") or DEFAULT_CDN_BASE_URL
        login_mode = str(cfg.get("login_mode", "qrcode") or "qrcode").strip().lower()

        # 1) 先读状态文件：里面有 token / base_url / 游标 / context_token。
        runtime = read_state_raw(self._state_path)
        self._login = LoginState.from_dict(runtime)
        self._cursor = str(runtime.get("get_updates_buf", "") or "")
        self._context_tokens = _normalize_context_tokens(
            runtime.get("context_tokens")
        )
        # 长轮询时长：以配置的 poll_timeout（秒）为准。状态文件里存的
        # ``longpolling_timeout_ms`` 是上次服务端建议的值，仅作调试参考——
        # 如果拿它盖掉配置，运维改配置会「看起来不生效」。
        self._longpoll_ms = int(
            _positive_float(
                cfg.get("poll_timeout", DEFAULT_LONGPOLL_MS / 1000),
                DEFAULT_LONGPOLL_MS / 1000,
            )
            * 1000
        )

        api = ILinkAPI(
            token=self._login.token,
            base_url=self._login.effective_base_url(configured_base),
            cdn_base_url=cdn_base,
            timeout_seconds=_positive_float(cfg.get("request_timeout", 20.0), 20.0),
            app_id=str(cfg.get("app_id", "") or ""),
            client_version=str(cfg.get("client_version", "") or ""),
        )
        self._api = api

        # 2) 决定登录方式。
        if login_mode == "token":
            # token 模式：完全信任配置。**注意 base_url 依然要被覆盖**：
            # 配置里那一个可能是默认值，而状态文件里存着服务端下发的真实值。
            token = str(cfg.get("bot_token", "") or "").strip()
            if not token:
                raise AdapterError(
                    "login_mode=token 但 bot_token 为空。"
                    "请在 [adapters.ilink] 里填 bot_token，或把 login_mode 改回 qrcode"
                )
            self._login = LoginState(
                token=token,
                base_url=self._login.base_url or configured_base,
                bot_id=self._login.bot_id or str(cfg.get("bot_id", "") or ""),
                user_id=self._login.user_id,
                saved_at=self._login.saved_at or int(time.time()),
            )
            api.token = token
            api.base_url = self._login.effective_base_url(configured_base)
            # 配置里有 token 时也落盘一次：下次不填 bot_token 也能起来。
            self._persist()
            self.ctx.logger.info(
                "iLink 使用配置里的 token 启动（%s）", self._login.describe()
            )
        elif self._login.ready:
            # qrcode 模式但已经有可用 token：直接复用，不再打扰用户扫码。
            # 这是常态（只有第一次启动需要扫）。
            api.token = self._login.token
            api.base_url = self._login.effective_base_url(configured_base)
            self.ctx.logger.info(
                "iLink 复用已保存的登录态（%s）", self._login.describe()
            )
        else:
            await self._do_qrcode_login(api, cfg)

        # ★ 最后再覆盖一次 base_url：登录流程可能改了 api.base_url，
        #   而状态文件里的是权威值（服务端下发）。两处一致才安全。
        api.base_url = self._login.effective_base_url(configured_base)
        self.ctx.logger.info(
            "iLink 就绪：base_url=%s cdn=%s bot=%s",
            api.base_url,
            api.cdn_base_url,
            self._login.bot_id or "?",
        )

        # 3) 起长轮询。
        self._stop_event = asyncio.Event()
        self._poll_task = asyncio.create_task(
            self._poll_loop(), name=f"ilink-poll-{self._login.bot_id or 'x'}"
        )
        self._poll_task.add_done_callback(self._on_poll_done)
        self._started = True

        # 4) 上线心跳。失败只 warn（官方文档：「不阻断启动」）。
        await api.notify(start=True)

    async def _do_qrcode_login(self, api: ILinkAPI, cfg: dict[str, Any]) -> None:
        """扫码登录。二维码呈现方式由 ``qrcode_output`` 决定。"""
        output = str(cfg.get("qrcode_output", "terminal") or "terminal").strip()
        qr_file = Path(str(cfg.get("qrcode_file", "") or "ilink-qrcode.json"))
        bot_type = str(cfg.get("bot_type", DEFAULT_BOT_TYPE) or DEFAULT_BOT_TYPE)

        # 带上本地已有的 token：服务端靠它识别「这号已经绑过本客户端」，
        # 避免重复绑定（防重复绑定的官方机制）。
        local_tokens = [self._login.token] if self._login.token else []

        def show_qr(content: str) -> str:
            return render_qrcode(content, output=output, target=qr_file)

        self.ctx.logger.info("iLink 开始扫码登录（bot_type=%s）", bot_type)
        try:
            state = await login_flow(
                api,
                bot_type=bot_type,
                local_tokens=local_tokens,
                show_qr=show_qr,
                state_path=self._state_path,
            )
        except ILinkAPIError as exc:
            raise AdapterError(f"iLink 扫码登录失败: {exc}") from exc

        # 登录把状态文件重写了（只剩凭证字段）。把之前读到的运行时字段
        # 合并回去——否则游标会被清零，掉线期间的消息全丢。
        previous_cursor = self._cursor
        previous_contexts = dict(self._context_tokens)
        self._login = state
        self._cursor = previous_cursor
        self._context_tokens = previous_contexts
        self._persist()

    async def stop(self) -> None:
        """停轮询 + 下线通知。**幂等**。"""
        # 先把状态摘下来：即使下面 await 被 cancel，实例也已经是「未启动」。
        task = self._poll_task
        stop_event = self._stop_event
        api = self._api
        self._poll_task = None
        self._stop_event = None
        self._api = None
        self._started = False

        if stop_event is not None:
            stop_event.set()

        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(task, _SHUTDOWN_GRACE_SECONDS)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
            except Exception:
                logger.debug("轮询任务退出时抛异常（已忽略）", exc_info=True)

        if api is not None:
            # 下线通知：失败只 warn（官方文档：「不阻断停止」）。
            if self._login.ready:
                try:
                    await api.notify(start=False)
                except Exception:  # noqa: BLE001 - notify 内部已吞，这里双保险
                    logger.debug("notifystop 失败（已忽略）", exc_info=True)
            try:
                await api.close()
            except Exception:
                logger.debug("关闭 iLink session 失败（已忽略）", exc_info=True)

        self._seen_ids.clear()

    # ------------------------------------------------------------------ #
    # 持久化
    # ------------------------------------------------------------------ #

    def _persist(self) -> None:
        """把「凭证 + 游标 + context_token」合并写盘。

        为什么要读盘再合并而不是直接写内存里的字段：状态文件里有别人
        （``login_flow``）写的凭证。只写自己知道的字段会把对方写的抹掉，
        反过来也一样。合并是最省心的做法，代价是每次多一次小文件读。

        **写入失败不抛**：持久化失败只意味着「下次启动要重新扫码/可能漏消息」，
        不该让一条正在处理的回复直接失败。
        """
        path = self._state_path
        if path is None:
            return
        payload = read_state_raw(path)
        payload.update(self._login.to_dict())
        payload["get_updates_buf"] = self._cursor
        payload["context_tokens"] = dict(self._context_tokens)
        payload["longpolling_timeout_ms"] = int(self._longpoll_ms)
        try:
            write_json_atomic(path, payload)
        except OSError:
            try:
                self.ctx.logger.warning(
                    "iLink 状态写盘失败（游标/context_token 可能丢失）: %s", path
                )
            except RuntimeError:
                logger.warning("iLink 状态写盘失败: %s", path)

    def _save_cursor(self) -> None:
        """只更新游标。高频路径（每轮长轮询都可能变），单独一个入口便于节流。"""
        self._persist()

    # ------------------------------------------------------------------ #
    # 收消息
    # ------------------------------------------------------------------ #

    def _effective_base_url(self) -> str:
        """当前**实际在用**的 API 根地址（``api.base_url`` 优先）。

        为什么要有这个方法而不是到处读 ``api.base_url``：``api`` 在
        ``stop()`` 之后是 ``None``（收尾阶段仍可能有代码路径要拼 URL 打日志）。
        统一从这里取，避免 ``None.base_url`` 那种 AttributeError。
        """
        api = self._api
        if api is not None and api.base_url:
            return api.base_url.rstrip("/")
        return self._login.effective_base_url()

    async def _poll_loop(self) -> None:
        """长轮询主循环。

        失败策略（对齐 AstrBot ``monitor.ts``）：

        - 超时 / 网络错 / 业务错 → 睡 2 秒重试，连续 3 次后改成睡 30 秒；
        - 成功一次就把计数清零；
        - ``-14``（token 失效）→ 睡 10 分钟。**这是唯一需要人工介入的失败**，
          日志里必须说清楚「去重新扫码」，否则运维只会看到一堆重试。
        """
        stop = self._stop_event
        assert stop is not None  # start() 保证

        while not stop.is_set():
            api = self._api
            if api is None:
                return
            try:
                data = await api.get_updates(
                    self._cursor,
                    timeout_seconds=self._longpoll_ms / 1000 + 10,
                )
            except asyncio.CancelledError:
                raise
            except ILinkTokenStale as exc:
                self._consecutive_failures = 0
                self.ctx.logger.error(
                    "iLink token 失效（-14）：%s。没有 refresh 接口，"
                    "需要重新扫码登录（删掉 %s 后重启，或把 login_mode=qrcode "
                    "并清空 bot_token）",
                    exc,
                    self._state_path,
                )
                await _sleep_or_stop(stop, STALE_TOKEN_PAUSE_SECONDS)
                continue
            except ILinkNetworkError as exc:
                self._consecutive_failures += 1
                delay = self._backoff_delay()
                self.ctx.logger.warning(
                    "iLink 长轮询失败（第 %d 次，%.0fs 后重试）: %s",
                    self._consecutive_failures,
                    delay,
                    exc,
                )
                await _sleep_or_stop(stop, delay)
                continue
            except ILinkAPIError as exc:
                self._consecutive_failures += 1
                delay = self._backoff_delay()
                self.ctx.logger.warning(
                    "iLink getupdates 返回业务错误（第 %d 次，%.0fs 后重试）: %s",
                    self._consecutive_failures,
                    delay,
                    exc,
                )
                await _sleep_or_stop(stop, delay)
                continue
            except Exception:  # noqa: BLE001 - 循环不能因为一条脏数据退出
                self._consecutive_failures += 1
                delay = self._backoff_delay()
                self.ctx.logger.exception(
                    "iLink 长轮询未预期异常（第 %d 次，%.0fs 后重试）",
                    self._consecutive_failures,
                    delay,
                )
                await _sleep_or_stop(stop, delay)
                continue

            # ---- 成功一轮 ----
            self._consecutive_failures = 0
            self._apply_longpoll_hint(data)

            new_cursor = data.get("get_updates_buf")
            cursor_changed = False
            if isinstance(new_cursor, str) and new_cursor:
                # 官方文档：「只有返回的 get_updates_buf 非空时，才保存并更新游标」。
                if new_cursor != self._cursor:
                    self._cursor = new_cursor
                    cursor_changed = True

            msgs = data.get("msgs")
            handled = 0
            if isinstance(msgs, list):
                for raw_msg in msgs:
                    if stop.is_set():
                        break
                    if not isinstance(raw_msg, dict):
                        continue
                    handled += await self._handle_one(raw_msg)

            if cursor_changed:
                self._save_cursor()

            # 防自旋：正常情况下服务端会 hold 住 35 秒才回空轮，
            # 所以「空轮」等于「刚超时」。但**坏掉的服务端/代理**可能立刻回
            # 一个空 msgs，此时这个 while 会烧满一个核并打出几千条请求。
            # 睡 50ms 的代价在真机上完全看不出来（35s 之后多 0.05s），
            # 却把最坏情况从「无限」压到 20 req/s。
            if not handled:
                await _sleep_or_stop(stop, EMPTY_ROUND_DELAY_SECONDS)

            if handled:
                self.ctx.logger.debug(
                    "本轮收到 %d 条，上交 %d 条（游标长度 %d）",
                    len(msgs) if isinstance(msgs, list) else 0,
                    handled,
                    len(self._cursor),
                )

    def _backoff_delay(self) -> float:
        """失败后的等待时长。连续 3 次以内 2 秒，之后 30 秒。"""
        if self._consecutive_failures < MAX_CONSECUTIVE_FAILURES:
            return RETRY_DELAY_SECONDS
        return BACKOFF_DELAY_SECONDS

    def _apply_longpoll_hint(self, data: dict[str, Any]) -> None:
        """服务端下发 ``longpolling_timeout_ms`` 时用它，否则保持默认。

        官方文档：这个字段是「服务端建议的下次超时时间」。用它能让客户端与
        服务端的 hold 时长对齐，减少「客户端先超时、服务端还在等」的空转。
        值不合理（<=0、>10 分钟）时忽略，避免被一个坏值卡死。
        """
        hint = data.get("longpolling_timeout_ms")
        if isinstance(hint, bool) or not isinstance(hint, int):
            return
        if 1000 <= hint <= 600_000 and hint != self._longpoll_ms:
            self._longpoll_ms = hint
            self.ctx.logger.debug("iLink 长轮询时长调整为 %d ms", hint)

    async def _handle_one(self, raw_msg: dict[str, Any]) -> int:
        """处理一条消息。返回 1 表示上交了，0 表示跳过。"""
        # 1) context_token 必须先存：即使这条消息最终被丢弃（空文本、自己发的），
        #    它的 context_token 依然可以用来回「最近一次会话」。AstrBot 也是
        #    在读 item 之前就先更新 context_token。
        from_user_id = str(raw_msg.get("from_user_id", "") or "").strip()
        context_token = str(raw_msg.get("context_token", "") or "").strip()
        if from_user_id and context_token:
            if self._context_tokens.get(from_user_id) != context_token:
                self._context_tokens[from_user_id] = context_token
                self._persist()

        # 2) 去重：服务端在「没及时收到响应」时可能重推同一条。
        message_id = str(raw_msg.get("message_id") or raw_msg.get("msg_id") or "")
        if message_id:
            if message_id in self._seen_ids:
                self.ctx.logger.debug("重复消息 message_id=%s，已忽略", message_id)
                return 0
            self._seen_ids[message_id] = None
            if len(self._seen_ids) > DEDUPE_WINDOW:
                for key in list(self._seen_ids)[: DEDUPE_WINDOW // 4]:
                    self._seen_ids.pop(key, None)

        # 3) 转换 + 上交。
        msg = message_to_incoming(
            raw_msg,
            bot_id=self._login.bot_id,
            command_prefix=self._command_prefix,
        )
        if msg is None:
            return 0

        try:
            await self.emit(msg)
        except asyncio.CancelledError:
            raise
        except Exception:
            # 上交失败（比如 Jarvis 挂了）不该让长轮询退出：消息留在游标之前
            # 已经被消费掉了，这里只能记日志。**不重试**——重试会把同一条消息
            # 反复送进 Router，表现为「bot 重复回答」。
            self.ctx.logger.exception(
                "上交消息失败 user=%s id=%s", msg.user_id, msg.message_id
            )
            return 0
        return 1

    def _on_poll_done(self, task: asyncio.Task[Any]) -> None:
        """轮询任务结束时的日志。意外退出必须能被看见。"""
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            return
        if self._started:
            try:
                self.ctx.logger.error("iLink 长轮询意外退出: %s", exc)
            except RuntimeError:
                logger.error("iLink 长轮询意外退出（插件已停止）: %s", exc)

    # ------------------------------------------------------------------ #
    # 发消息
    # ------------------------------------------------------------------ #

    async def send(self, msg: OutgoingMessage) -> None:
        """把一段回复发给 ``msg.channel_id``（= 对方的 ``xxx@im.wechat``）。

        失败**必须抛异常**：框架会重试一次，两次都失败才放弃这一段。

        为什么按 ``max_text_chars`` 再切一次：框架按 ``max_reply_chars`` 切过，
        但那个值面向「人类可读」（默认 1500），与 iLink 的协议上限无关。
        协议侧 ``textChunkLimit`` 是 4000，服务端硬限制未知，所以这里用
        更保守的 2000 再兜一层。**短回复不会被切**（长度小于阈值时原样发一个请求）。
        """
        api = self._api
        if api is None:
            raise AdapterError("iLink 适配器未启动或已停止，无法发送")

        if msg.is_group:
            # 协议层不支持群聊（chatTypes: ["direct"]）。明确报错而不是
            # 「当成私聊发出去」——后者会让消息发到一个不存在的会话里。
            raise AdapterError(
                "iLink 协议不支持群聊（官方客户端 chatTypes=['direct']，"
                "groupPolicy=disabled）。这条回复的 is_group=True，无法发送"
            )

        target = (msg.channel_id or "").strip()
        if not target:
            raise AdapterError(f"OutgoingMessage.channel_id 非法: {msg.channel_id!r}")

        text = msg.text
        if not text.strip():
            # 空文本没有意义（服务端也不接受空 item_list）。直接当成功：
            # 抛异常会让框架重试一次，仍然空，纯属浪费。
            self.ctx.logger.debug("空回复，跳过发送 to=%s", target)
            return

        context_token = self._context_tokens.get(target, "")
        if not context_token:
            # 不阻断（AstrBot 在这个分支是直接 return False，等于丢弃；
            # 这里选择继续发 + 警告：服务端可能接受，试一次比静默丢弃好）。
            self.ctx.logger.warning(
                "没有 %s 的 context_token（本次会话首次回复？）。"
                "服务端可能不接受这条消息；让对方再发一条即可刷新",
                target,
            )

        chunks = split_text(text, self._max_text_chars)
        for index, chunk in enumerate(chunks):
            try:
                result = await api.send_text(
                    target, chunk, context_token=context_token
                )
            except ILinkTokenStale as exc:
                raise AdapterError(
                    f"iLink token 已失效，发送失败（需要重新扫码登录）: {exc}"
                ) from exc
            except ILinkAPIError as exc:
                raise AdapterError(f"iLink 发送失败: {exc}") from exc

            self.ctx.logger.debug(
                "已发送 to=%s 第 %d/%d 段 len=%d message_id=%s",
                target,
                index + 1,
                len(chunks),
                len(chunk),
                result.get("message_id", "-"),
            )

    # ------------------------------------------------------------------ #
    # 平台原生 action：微信扫码登录三段
    # ------------------------------------------------------------------ #

    async def call_action(self, name: str, params: Any) -> Any:
        """实现 ``weixin.*`` 三个动作。

        # 为什么是「一个方法 + 三支分支」

        框架层（``actions.WEIXIN_ACTIONS``）把这三个动作原样交给这里 ——
        它们的「方法名」就是动作名。用同一个入口，与 QQ/Telegram 的
        ``call_action`` 保持同一形状（框架不用为每个平台记一套调用约定）。

        # 三个动作分别对应 iLink 登录协议的哪一段

        - ``request_login_qr`` → ``POST ilink/bot/get_bot_qrcode?bot_type=N``
          （``login.get_qrcode``）
        - ``poll_login`` → ``GET ilink/bot/get_qrcode_status?qrcode=...``
          （``login.poll_qrcode_status``，长轮询；超时/网络错误按官方文档当 ``wait``）
        - ``create_bot`` → **协议层没有「创建 bot」这个动作**。iLink 的模型是
          「扫码 → 拿到 token → bot 就是这个 token 代表的号」。所以这个动作
          的真实语义是「把凭证装进当前适配器并热生效」，而唯一合法的凭证
          来源就是 ``poll_login`` 的 ``confirmed`` 结果。编一个 config 是
          没法让微信 bot 跑起来的 —— 缺 token 就是没有凭证。

        失败一律抛异常（``ValueError`` 参数错 / ``ILinkAuthError`` 认证错），
        由框架层翻译成 ``PlatformActionError`` 并保留原始原因。
        """
        api = self._api
        if api is None:
            raise RuntimeError("iLink 适配器未启动或已停止，无法调用平台 action")

        payload = dict(params or {})
        if name == "weixin.request_login_qr":
            data = await get_qrcode(
                api,
                bot_type=str(payload.get("bot_type") or DEFAULT_BOT_TYPE),
                local_tokens=self._local_tokens(),
            )
            return {
                "qrcode": str(data.get("qrcode", "") or "").strip(),
                "qrcode_img_content": str(data.get("qrcode_img_content", "") or "").strip(),
                # 官方文档的 interval 是「再轮一次之前等几秒」。服务端没给就用
                # 本适配器自己那套保守值。
                "interval": float(data.get("interval") or DEFAULT_QR_POLL_INTERVAL),
            }

        if name == "weixin.poll_login":
            qrcode = str(payload.get("qrcode") or "").strip()
            if not qrcode:
                raise ValueError("weixin.poll_login 需要 qrcode")
            raw = await poll_qrcode_status(
                api,
                qrcode,
                verify_code=str(payload.get("verify_code") or ""),
                base_url=api.base_url,
                timeout_seconds=float(
                    payload.get("timeout_seconds") or DEFAULT_QR_POLL_TIMEOUT_SECONDS
                ),
            )
            status = str(raw.get("status", "") or "wait").strip() or "wait"
            # 「已确认」时**顺手装进适配器**：调用方（插件）拿到凭证之后本来
            # 就该让 bot 能用。多一步「再调 create_bot」只会多一个忘调的坑。
            if status == "confirmed":
                state = _state_from_confirmed(raw, default_base_url=api.base_url)
                self._apply_login(state)
                return {
                    "status": status,
                    "token": state.token,
                    "account_id": state.bot_id,
                    "base_url": state.base_url,
                    "user_id": state.user_id,
                }
            return {"status": status}

        if name == "weixin.create_bot":
            config = payload.get("config")
            if not isinstance(config, Mapping):
                raise ValueError(
                    "weixin.create_bot 需要 config（weixin.poll_login 的 confirmed 结果）"
                )
            token = str(
                config.get("weixin_oc_token") or config.get("token") or ""
            ).strip()
            if not token:
                raise ValueError(
                    "weixin.create_bot 的 config 缺少 weixin_oc_token：iLink 的 bot 凭证"
                    "只能来自扫码（weixin.poll_login 的 confirmed 结果），没有凭证就没有 bot 可建"
                )
            state = LoginState(
                token=token,
                base_url=str(
                    config.get("weixin_oc_base_url") or config.get("base_url") or ""
                ).strip(),
                bot_id=str(
                    config.get("weixin_oc_account_id") or config.get("account_id") or ""
                ).strip(),
                user_id=str(config.get("user_id") or "").strip(),
            )
            self._apply_login(state)
            return {
                "bot_id": state.bot_id,
                "user_id": state.user_id,
                "base_url": state.effective_base_url(),
                "hot_loaded": True,
            }

        raise ValueError(f"ILinkAdapter 不认识的平台 action: {name!r}")

    def _local_tokens(self) -> list[str]:
        """本地已有的 token（``get_qrcode`` 的防重复绑定用）。本进程只持一个。"""
        token = self._login.token.strip()
        return [token] if token else []

    def _apply_login(self, state: LoginState) -> None:
        """把一份新凭证装进适配器并落盘（热生效，不重启）。

        # 为什么必须同时改 api 的两个字段

        ``ILinkAPI`` 的 ``token`` 与 ``base_url`` 都是**可变的**：``base_url``
        在扫码成功后由服务端下发（见 ``LoginState.effective_base_url`` 的注释
        ——「收不到消息的头号原因」就是忘了覆盖它）。

        只改自己的 ``_login`` 而漏掉 api，会让适配器「日志显示已登录、
        请求却仍打到默认 host」—— 那是最难查的一类状态不一致。
        """
        self._login = state
        api = self._api
        if api is not None:
            api.token = state.token
            api.base_url = state.effective_base_url()
        self._persist()
        if self.is_attached:
            self.ctx.logger.info("iLink 凭证已更新并落盘：%s", state.describe())


# --------------------------------------------------------------------------- #
# 工具函数
# --------------------------------------------------------------------------- #


def split_text(text: str, limit: int) -> list[str]:
    """按字符数切分长文本。**不切坏代理对**（emoji）。

    与框架 ``router.split_text`` 的分工：框架那段是「按语义/段落切」，
    这里只是「协议兜底」，所以规则更笨也更安全：

    - 优先在换行处切（离 ``limit`` 最近的换行）；
    - 没有换行就硬切，但退一步避开「切开一个 emoji 的代理对」的情况。

    为什么最后一步要留：Python 的 str 是码点序列，正常情况下按 len 切不会
    切坏字符；但如果上游给的是「已经用 surrogatepass 拼出来的 str」，
    硬切会产出孤立代理项，发出去服务端会拒。这里顺手挡一下。
    """
    if limit <= 0:
        raise ValueError(f"split_text 的 limit 必须为正数，收到 {limit}")
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    rest = text
    while len(rest) > limit:
        window = rest[:limit]
        cut = window.rfind("\n")
        if cut <= 0:
            cut = limit
            # 避开代理对：如果切点前一个是高位代理，往前挪一位。
            if 0 < cut < len(rest) and "\ud800" <= window[cut - 1] <= "\udbff":
                cut -= 1
        piece = rest[:cut]
        if piece:
            chunks.append(piece)
        rest = rest[cut:]
        # 吃掉紧跟的换行，避免下一段以空行开头。
        rest = rest.lstrip("\n")
    if rest:
        chunks.append(rest)
    return chunks or [text]


def _normalize_context_tokens(raw: Any) -> dict[str, str]:
    """规范化状态文件里的 ``context_tokens``。

    宽进：非 dict → 空；键值都转 str 并 strip；空键/空值丢掉。
    这个字段是「重启后能不能继续回复」的关键，不能因为一个坏值整段丢弃。
    """
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for key, value in raw.items():
        user_id = str(key).strip()
        token = str(value).strip() if isinstance(value, str) else ""
        if user_id and token:
            out[user_id] = token
    return out


def _positive_int(value: Any, default: int) -> int:
    """配置里的正整数。非法/<=0 用默认值（不抛：配置宽容比启动失败好）。"""
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _positive_float(value: Any, default: float) -> float:
    if isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


async def _sleep_or_stop(stop: asyncio.Event, seconds: float) -> None:
    """睡 ``seconds`` 秒，但 ``stop`` 一置位就立刻返回。

    为什么不用 ``asyncio.sleep``：``stop()`` 会把任务 cancel，正常路径下
    也会被打断；但 ``stop()`` 里 ``wait_for`` 只等 3 秒，如果这里在睡 30 秒
    且没被 cancel 到，收尾就会超时。用 ``wait_for(event.wait())`` 是最干净的。
    """
    if seconds <= 0 or stop.is_set():
        return
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass


__all__ = [
    "BACKOFF_DELAY_SECONDS",
    "DEDUPE_WINDOW",
    "DEFAULT_MAX_TEXT_CHARS",
    "EMPTY_ROUND_DELAY_SECONDS",
    "ILinkAdapter",
    "MAX_CONSECUTIVE_FAILURES",
    "PLATFORM",
    "RETRY_DELAY_SECONDS",
    "STALE_TOKEN_PAUSE_SECONDS",
    "split_text",
]
