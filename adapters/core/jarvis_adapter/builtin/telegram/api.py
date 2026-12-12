"""Telegram Bot API 的 HTTP 封装：一处重试、一处限流、一处错误翻译。

**为什么单独一层**
``adapter.py`` 要写的是「什么时候轮询、什么时候发、什么时候停」，
不该被 ``aiohttp.ClientTimeout``、``retry_after`` 解析、``ok: false`` 判定
这些线格式细节淹没。这一层只做三件事：

1. 把 ``POST /bot<token>/<method>`` 的**三种失败**翻译成异常或重试；
2. 把「发太快」这件事限住（Telegram 对单聊 1 msg/s、群 20 msg/min 有硬限）；
3. 把 ``chat_id`` / ``thread_id`` 这类**必须保持原样**的参数送进 URL/body。

三种失败，三种处理
------------------
=====================  ============================================
现象                   处理
=====================  ============================================
HTTP 200 但 ok=false    抛 :class:`TelegramAPIError`，带 description
HTTP 429 + retry_after  **等 retry_after 秒**再重试（不是指数退避）
网络错误 / 超时          重试 2 次，指数退避 0.5s、1.0s
=====================  ============================================

**为什么 429 不能用指数退避**

Telegram 的 429 语义是「你被限流了，``retry_after`` 秒后再来」，这个数字是
服务端算好的（可能是 1 秒，也可能是 30 秒）。用 0.5/1/2 秒退避去打，
结果是一串注定失败的请求，还额外消耗配额；退避太短会拖长封禁，
退避太长又会白白多等。只有照着 ``retry_after`` 等才是对的。

**为什么 ``ok: false`` 必须抛异常而不是返回空**

Bot API 的「业务失败」（比如 ``chat not found``、``bot was blocked by the user``）
走的是 HTTP 200 + ``ok: false``。如果这里静默返回 ``{}``，上层会以为发成功了，
用户看到的是「模型不回话」——最典型的静默失败。

**为什么 ``chat_id`` 一律用字符串传**

Telegram 的 id 是 64 位有符号整数，群与超级群是**负数**（超级群 ``-100`` 开头）。
某些 HTTP 中间层会把 JSON 里的负数当无符号处理，症状是「消息发到了一个
不存在的正数会话」。Bot API 本身接受字符串形式的 ``chat_id``，
用字符串传就绕开了整条链路上的符号问题。
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, Mapping

import aiohttp

from jarvis_adapter.errors import AdapterError

logger = logging.getLogger(__name__)

#: 默认的 Bot API 根地址。可替换成自建 server（国内中转常用）。
DEFAULT_BASE_URL = "https://api.telegram.org"

#: 网络错误的重试次数。1 = 总共两次尝试。
DEFAULT_NETWORK_RETRIES = 2

#: 指数退避的基数（秒）。第 n 次重试等 ``0.5 * 2**n``。
BACKOFF_BASE = 0.5

#: 单次 429 最多重试几次。Telegram 的 retry_after 一般 1~30 秒，
#: 连续 429 三次基本等于「配额被别的实例用光了」，再等也没用。
DEFAULT_429_RETRIES = 2

#: 客户端 HTTP 超时要比长轮询的 ``timeout`` 多出这么多秒。
#:
#: 长轮询是「服务端挂住最多 timeout 秒」——HTTP 超时必须**大于**它，
#: 否则我们会在服务端还正常等待的时候主动掐断连接，表现为
#: 「每隔 timeout 秒断一次」，日志里全是 TimeoutError 但 Telegram 一切正常。
#: 多留 10 秒给网络抖动与 TLS 握手。
LONG_POLL_HTTP_MARGIN = 10.0

#: 普通请求（非长轮询）的 HTTP 超时。
DEFAULT_REQUEST_TIMEOUT = 30.0


class TelegramAPIError(AdapterError):
    """Bot API 返回了业务失败（``ok: false`` 或非 2xx）。

    属性
    ----
    description:
        Telegram 给的英文说明（``"Bad Request: chat not found"``）。
        **原样保留**：这串文字是排障时唯一能直接搜到答案的东西，
        自己翻译成中文反而丢了检索价值。
    error_code:
        HTTP 状态码或 body 里的 ``error_code``。0 表示不知道。
    method:
        出错的方法名（``sendMessage`` / ``getUpdates`` …）。
    retry_after:
        429 时的等待秒数；其它情况为 0。
    """

    def __init__(
        self,
        description: str,
        *,
        error_code: int = 0,
        method: str = "",
        retry_after: int = 0,
    ) -> None:
        self.description = description
        self.error_code = error_code
        self.method = method
        self.retry_after = retry_after
        where = f"{method} " if method else ""
        super().__init__(
            f"Telegram Bot API {where}失败"
            f"（code={error_code or '?'}）: {description or '无描述'}"
        )


class TelegramNetworkError(AdapterError):
    """重试用尽仍然是网络错误 / 超时。"""


def _int_or_zero(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _retry_after_of(payload: Mapping[str, Any], status: int) -> int:
    """从 429 响应里取 ``retry_after``。

    两个位置都要看：标准 Bot API 放在 ``parameters.retry_after``，
    少数实现（以及我们自己写的测试桩）直接放在顶层。都没有时按
    ``Retry-After`` 头的常见值 1 秒兜底——**不能返回 0**，
    0 会变成「立刻重试」，那就是在限流里打转。
    """
    params = payload.get("parameters")
    if isinstance(params, Mapping):
        value = _int_or_zero(params.get("retry_after"))
        if value > 0:
            return value
    value = _int_or_zero(payload.get("retry_after"))
    if value > 0:
        return value
    return 1


class TelegramAPI:
    """一个 bot token 对应一个实例。

    参数
    ----
    token:
        ``123456:ABC-DEF...``。会原样拼进 URL 路径，
        日志里**绝不打印**（见 :meth:`_masked_url`）。
    base_url:
        默认官方地址。自建 Bot API server（``http://127.0.0.1:8081``）或
        中转服务把这里换掉即可，其它逻辑一行不用改。
    session:
        可注入的 ``aiohttp.ClientSession``（测试用）。不传则自己建，
        :meth:`close` 时一起关。
    sleep:
        可注入的 sleep（测试用假时钟）。默认 ``asyncio.sleep``。
    min_interval:
        两次请求之间的最小间隔（秒），用来做客户端侧限流。
        默认 0.05（≈20 req/s），比 Telegram 的 30 msg/s 略保守。
        设为 0 关闭。**注意这只防「自己把自己打限流」**，
        真正的配额仍然由服务端决定（429 照旧处理）。
    """

    def __init__(
        self,
        token: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        session: aiohttp.ClientSession | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        min_interval: float = 0.05,
        network_retries: int = DEFAULT_NETWORK_RETRIES,
        max_429_retries: int = DEFAULT_429_RETRIES,
    ) -> None:
        if not token or not token.strip():
            raise ValueError("Telegram bot_token 不能为空")
        self._token = token.strip()
        # 去掉尾部斜杠：否则拼出来是 ``.../bot<token>//getMe``，
        # 官方 server 容忍，自建 server 有的不容忍。
        self._base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self._session = session
        self._owns_session = session is None
        self._sleep = sleep or asyncio.sleep
        self._min_interval = max(0.0, float(min_interval))
        self._network_retries = max(0, int(network_retries))
        self._max_429_retries = max(0, int(max_429_retries))
        self._pace_lock = asyncio.Lock()
        self._last_call = 0.0
        self._closed = False

    # ------------------------------------------------------------------ #
    # 基础设施
    # ------------------------------------------------------------------ #

    def _masked_url(self, method: str) -> str:
        """日志/异常里用的 URL：token 换成 ``***``。

        token 泄露等于别人能冒充这个 bot 收发所有消息。异常信息会进日志、
        进告警、进 issue——这里不打码，迟早出现在某个公开的地方。
        """
        return f"{self._base_url}/bot***/{method}"

    def _url(self, method: str) -> str:
        return f"{self._base_url}/bot{self._token}/{method}"

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            if self._closed:
                raise TelegramNetworkError("TelegramAPI 已关闭，无法再发请求")
            # trust_env=True：`ClientSession()` 默认**不读** HTTP_PROXY 环境变量。
            # 在必须走代理才能访问 api.telegram.org 的环境里（WSL 走宿主代理、
            # 企业内网），默认行为会得到语焉不详的 TimeoutError。
            self._session = aiohttp.ClientSession(trust_env=True)
            self._owns_session = True
        return self._session

    async def _pace(self) -> None:
        """两次请求之间至少隔 ``min_interval`` 秒。

        为什么客户端也要限：Telegram 对**同一 chat** 是 1 msg/s、对群是
        20 msg/min。框架分段后一次回复可能连发三四条，正好踩线。
        在客户端抹平比事后处理 429 便宜得多。
        """
        if self._min_interval <= 0:
            return
        async with self._pace_lock:
            now = time.monotonic()
            wait = self._min_interval - (now - self._last_call)
            if wait > 0:
                await self._sleep(wait)
            self._last_call = time.monotonic()

    async def _post(
        self,
        method: str,
        payload: Mapping[str, Any] | None = None,
        *,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
    ) -> Any:
        """POST 一次 ``/bot<token>/<method>``，返回 ``result`` 字段。

        **这是本模块唯一发请求的地方**，所有重试与错误翻译都在这里。
        上层方法只负责拼参数、取 result 里想要的字段。
        """
        body = dict(payload or {})
        url = self._url(method)
        session = self._get_session()

        net_attempt = 0
        rate_attempt = 0
        last_error: Exception | None = None

        while True:
            await self._pace()
            try:
                async with session.post(
                    url,
                    json=body,
                    timeout=aiohttp.ClientTimeout(total=timeout),
                ) as resp:
                    status = resp.status
                    # Telegram 一定是 JSON；不是的话下面 json() 会抛，
                    # 那种情况按网络错误处理（多半是被网关/中间人拦了）。
                    try:
                        data = await resp.json(content_type=None)
                    except Exception as exc:
                        last_error = TelegramAPIError(
                            f"响应不是合法 JSON: {exc}",
                            error_code=status,
                            method=method,
                        )
                        data = None

                    if isinstance(data, Mapping):
                        # 429 可能以 429 状态码返回，也可能以 200 + ok:false 返回，
                        # 两种都要认。
                        code = _int_or_zero(data.get("error_code")) or status
                        if code == 429:
                            retry_after = _retry_after_of(data, status)
                            if rate_attempt < self._max_429_retries:
                                rate_attempt += 1
                                logger.warning(
                                    "Telegram 限流 %s（第 %d/%d 次），等待 %ds 后重试",
                                    method,
                                    rate_attempt,
                                    self._max_429_retries,
                                    retry_after,
                                )
                                # **照着服务端给的秒数等**，不做指数退避。
                                await self._sleep(float(retry_after))
                                continue
                            raise TelegramAPIError(
                                str(data.get("description") or "Too Many Requests"),
                                error_code=429,
                                method=method,
                                retry_after=retry_after,
                            )

                        if data.get("ok") is True:
                            return data.get("result")

                        # HTTP 200 但 ok:false / 或者非 2xx 带 description。
                        description = str(data.get("description") or "").strip()
                        if not description:
                            description = f"HTTP {status} 且响应缺少 description"
                        raise TelegramAPIError(
                            description,
                            error_code=code or status,
                            method=method,
                        )

                    if 200 <= status < 300:
                        # 2xx 但不是 JSON 对象：协议坏了，重试也不会变好。
                        raise TelegramAPIError(
                            f"响应不是 JSON 对象（{type(data).__name__}）",
                            error_code=status,
                            method=method,
                        )
                    if last_error is not None:
                        raise last_error
                    raise TelegramAPIError(
                        f"HTTP {status}", error_code=status, method=method
                    )

            except TelegramAPIError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                last_error = exc
                if net_attempt >= self._network_retries:
                    raise TelegramNetworkError(
                        f"调用 {method} 连续 {net_attempt + 1} 次网络失败: {exc}"
                    ) from exc
                delay = BACKOFF_BASE * (2**net_attempt)
                net_attempt += 1
                logger.warning(
                    "Telegram 网络错误 %s（第 %d/%d 次），%.1fs 后重试: %s",
                    method,
                    net_attempt,
                    self._network_retries,
                    delay,
                    exc,
                )
                await self._sleep(delay)

    # ------------------------------------------------------------------ #
    # 高层方法
    # ------------------------------------------------------------------ #

    async def get_me(self) -> dict[str, Any]:
        """``getMe``。**启动时必调**：既验证 token，又拿到 bot id 与 username。

        username 是判断 ``/cmd@bot`` 与 ``@bot`` 实体的唯一依据，
        id 是判断「回复的是不是 bot」的依据。两个都拿不到，
        ``convert`` 就只能把所有点名判成 False——群聊里将完全不响应。
        """
        result = await self._post("getMe", timeout=DEFAULT_REQUEST_TIMEOUT)
        if not isinstance(result, Mapping):
            raise TelegramAPIError("getMe 返回的 result 不是对象", method="getMe")
        return dict(result)

    async def get_updates(
        self,
        offset: int = 0,
        *,
        timeout: int = 30,
        allowed_updates: list[str] | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """``getUpdates`` 长轮询。

        ``timeout`` 是**服务端**挂住的秒数（0 = 立即返回）。HTTP 超时自动
        设成 ``timeout + 10``，见 :data:`LONG_POLL_HTTP_MARGIN`。

        ``offset`` 的语义是「我要 id >= offset 的更新」，也就是说
        ``offset = last_update_id + 1`` 同时完成了「确认已处理」——
        Telegram 收到它会丢掉之前的所有积压。**offset 不发就等于没确认**，
        下次还会拿到同一批（表现为同一条消息被回很多次）。
        """
        payload: dict[str, Any] = {
            "offset": int(offset),
            "timeout": max(0, int(timeout)),
            "limit": max(1, min(100, int(limit))),
            # 只要 message：edited_message / callback_query / channel_post
            # 我们本来就不处理，让服务端别发能省一半带宽。
            "allowed_updates": allowed_updates or ["message"],
        }
        http_timeout = max(0, int(timeout)) + LONG_POLL_HTTP_MARGIN
        result = await self._post("getUpdates", payload, timeout=http_timeout)
        if result is None:
            return []
        if not isinstance(result, (list, tuple)):
            raise TelegramAPIError(
                f"getUpdates 返回的 result 不是数组（{type(result).__name__}）",
                method="getUpdates",
            )
        return [dict(item) for item in result if isinstance(item, Mapping)]

    async def send_message(
        self,
        chat_id: str | int,
        text: str,
        *,
        reply_to: int | str | None = None,
        thread_id: int | str | None = None,
        disable_notification: bool = False,
    ) -> dict[str, Any]:
        """``sendMessage``。

        ``chat_id`` 用字符串传（理由见模块注释）。``thread_id`` 非空时作为
        ``message_thread_id`` 发出——**话题消息不带它就会被发到「General」
        主话题**，用户在自己的话题里根本看不到回复。

        **不发 ``parse_mode``**：模型输出的 Markdown 经常不平衡（``**`` 只出现
        一次），带 ``parse_mode=Markdown`` 会让整条消息以
        ``can't parse entities`` 失败。宁可让用户看到 ``**粗体**`` 的字面量，
        也不要一条都发不出去。
        """
        chat = str(chat_id).strip()
        if not chat:
            raise ValueError("sendMessage 的 chat_id 不能为空")
        if not isinstance(text, str):
            raise ValueError(f"sendMessage 的 text 必须是字符串，收到 {type(text).__name__}")

        payload: dict[str, Any] = {"chat_id": chat, "text": text}
        if reply_to not in (None, "", 0, "0"):
            payload["reply_parameters"] = {
                "message_id": _int_or_zero(reply_to),
                "allow_sending_without_reply": True,
            }
        if thread_id not in (None, "", 0, "0"):
            payload["message_thread_id"] = _int_or_zero(thread_id)
        if disable_notification:
            payload["disable_notification"] = True

        result = await self._post("sendMessage", payload)
        return dict(result) if isinstance(result, Mapping) else {}

    async def set_webhook(
        self,
        url: str,
        *,
        secret_token: str = "",
        drop_pending_updates: bool = False,
        allowed_updates: list[str] | None = None,
    ) -> bool:
        """``setWebhook``。

        ``secret_token`` 会出现在每条 webhook 请求的
        ``X-Telegram-Bot-Api-Secret-Token`` 头里，用来验证「这条 POST 真的是
        Telegram 发的」。**不设它等于把「往你端口发任意 JSON」的权限公开**
        （虽然 update 结构不对会被丢掉，但那是靠运气）。
        """
        payload: dict[str, Any] = {
            "url": url,
            "drop_pending_updates": bool(drop_pending_updates),
            "allowed_updates": allowed_updates or ["message"],
        }
        if secret_token:
            payload["secret_token"] = secret_token
        result = await self._post("setWebhook", payload)
        return bool(result)

    async def delete_webhook(self, *, drop_pending_updates: bool = False) -> bool:
        """``deleteWebhook``。**切回长轮询前必须调**。

        webhook 与 getUpdates 互斥：webhook 还挂着的时候调 getUpdates 会
        一直返回 ``409 Conflict: can't use getUpdates method while webhook
        is active``。这个错误在日志里非常不直观（看起来像"被墙了"），
        所以启动时先无条件删一次。
        """
        result = await self._post(
            "deleteWebhook", {"drop_pending_updates": bool(drop_pending_updates)}
        )
        return bool(result)

    async def call(
        self, method: str, payload: Mapping[str, Any] | None = None
    ) -> Any:
        """**通用** Bot API 调用：``POST /bot<token>/<method>``，返回 ``result``。

        # 为什么需要它

        框架层（``actions.TELEGRAM_ACTIONS``）已经把平台动作翻译成
        「Bot API 方法名 + 参数对象」。Telegram 的每个方法都是同一台
        endpoint、同一套重试/限流/错误翻译 —— 所以适配器不需要为
        ``sendPoll`` / ``setMessageReaction`` 各写一个方法，
        一个通用入口就够了。这与 OneBot 的 ``call_action`` 是同一种形状。

        # 为什么不直接用 ``_post``

        ``_post`` 是内部实现（下划线开头）。动作通道是**外部契约**，
        依赖私有名会在某次重构里静默断掉；这个方法是公开的薄包装，
        语义明确（「发一个具名 Bot API 方法」）。

        空 ``method`` 会立刻报错：那多半是框架映射表写错了，早炸比
        发一个 ``/bot<token>/`` 请求（Telegram 会回 404）清楚。
        """
        name = (method or "").strip()
        if not name:
            raise ValueError("Telegram Bot API 方法名不能为空")
        return await self._post(name, payload)

    async def send_media_message(
        self,
        chat_id: str | int,
        *,
        kind: str,
        source: str,
        caption: str = "",
        thread_id: int | str | None = None,
    ) -> dict[str, Any]:
        """``sendPhoto`` / ``sendDocument`` / ``sendVideo`` / ``sendAudio``。

        ``source`` 是 **URL 或平台侧 file_id**（Telegram 两种都接受）。
        本方法**不做 multipart 上传** —— 见 ``ILinkAdapter``/``TelegramAdapter``
        的 ``send_media``：本地文件与字节会得到一条明确的「缺什么」错误，
        而不是一个静默失败的上传。
        """
        method = {
            "image": "sendPhoto",
            "file": "sendDocument",
            "video": "sendVideo",
            "audio": "sendAudio",
        }.get(kind)
        if method is None:
            raise ValueError(f"不支持的媒体类型 {kind!r}")
        payload: dict[str, Any] = {
            "chat_id": str(chat_id).strip(),
            "photo" if kind == "image" else
            ("document" if kind == "file" else
             ("video" if kind == "video" else "audio")): source,
        }
        if caption:
            payload["caption"] = caption
        if thread_id not in (None, "", 0, "0"):
            payload["message_thread_id"] = _int_or_zero(thread_id)
        result = await self._post(method, payload)
        return dict(result) if isinstance(result, Mapping) else {}

    async def close(self) -> None:
        """关掉自建的 session。注入的 session 不关（谁建谁关）。"""
        self._closed = True
        if self._owns_session and self._session is not None:
            if not self._session.closed:
                await self._session.close()
            self._session = None


__all__ = [
    "BACKOFF_BASE",
    "DEFAULT_429_RETRIES",
    "DEFAULT_BASE_URL",
    "DEFAULT_NETWORK_RETRIES",
    "DEFAULT_REQUEST_TIMEOUT",
    "LONG_POLL_HTTP_MARGIN",
    "TelegramAPI",
    "TelegramAPIError",
    "TelegramNetworkError",
]

