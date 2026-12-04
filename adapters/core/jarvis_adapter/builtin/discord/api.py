"""Discord REST API 封装（只包本插件用到的两个端点）。

为什么只包两个端点
------------------
``discord.py`` 有 200+ 个端点，我们只需要：

1. ``GET /gateway/bot`` —— 拿 Gateway 的 WSS 地址（可能带 ``?v=10&encoding=json``）。
2. ``POST /channels/{id}/messages`` —— 发消息。

其余（拉历史、加 reaction、改昵称、建线程）全都不需要。包一层薄壳的好处是
**限流逻辑只写一遍**，而且可以脱离 Gateway 单独测。

Header
------
``Authorization: Bot <token>`` —— 注意 ``Bot `` 前缀，不是 ``Bearer``。
Discord 用这个前缀区分「bot 身份」与「OAuth2 用户身份」。少了它一律 401。

限流（Discord 很严）
--------------------
三个层级同时存在：

- **全局**：50 req/s（2024 年后对 bot 收紧过，按 IP + client 计）
- **每路由**（``X-RateLimit-Bucket`` 标识）：常见是 5 msg / 5 s
- **每频道**：发消息额外限速

本实现的策略：

1. 每个频道一个**令牌桶**（默认 5 个 / 5 秒，可配）——把「正常发送」压在
   限速之下，尽量不触发 429。
2. 收到 429 时读 ``retry_after``（秒，浮点），``await asyncio.sleep()`` 后
   **重试**。429 是「等一会儿就能成功」，不算失败。
3. 401 / 403 直接抛异常：token 错、没权限，重试一万次也不会好。框架会给
   ``send()`` 重试一次，那是它的事；这里不吞。

为什么不读 ``X-RateLimit-Remaining`` 做精确控制
----------------------------------------------
那些 header 是**响应后**才知道的，拿到时这一个请求已经发出去了。用它们做
「下一发等多久」是可行的，但需要维护 per-bucket 状态并与令牌桶竞争，
复杂度高、收益小。令牌桶 + 429 兜底已经能把 429 频率压到接近零：
Discord 允许 5 msg/5s，桶也是 5/5s，正常流量根本碰不到上限。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Mapping

import aiohttp

logger = logging.getLogger(__name__)

#: Discord 官方 REST 前缀。注意版本号在路径里，改版本要整串换掉。
DEFAULT_API_BASE = "https://discord.com/api/v10"

#: 单次 REST 调用的超时（秒）。Discord 正常在 100-300ms 内回包，
#: 10 秒还没回基本就是网络问题，不必等更久（框架的发送重试会再来一次）。
DEFAULT_TIMEOUT = 10.0

#: 429 最多重试几次。Discord 的 ``retry_after`` 通常是 0.x~5 秒，
#: 3 次足够覆盖「刚好和别的实例撞在同一个 bucket 上」的情况。
MAX_RATE_LIMIT_RETRIES = 3

#: 兜底等待：429 但响应里没有 ``retry_after`` 时等多久（秒）。
DEFAULT_RETRY_AFTER = 1.0


class DiscordAPIError(RuntimeError):
    """REST 调用失败（非 429 的 4xx/5xx）。

    ``status`` 与 ``body`` 都保留，方便调用方区分「token 错（401）」与
    「没权限（403）」——这两者给运维的处理动作完全不同。
    """

    def __init__(self, status: int, body: str, *, what: str = "") -> None:
        self.status = status
        self.body = body
        self.what = what
        prefix = f"{what}: " if what else ""
        super().__init__(f"{prefix}Discord API 返回 {status}: {body[:300]}")


class DiscordAuthError(DiscordAPIError):
    """401：token 无效或格式错（忘了 ``Bot `` 前缀是最常见的原因）。"""


class DiscordForbiddenError(DiscordAPIError):
    """403：token 有效，但没有这个频道/动作的权限。"""


class ChannelRateLimiter:
    """每频道令牌桶。

    参数 ``capacity`` / ``window`` 直接对应 Discord 的「5 msg / 5 s」。
    实现是「滑动窗口时间戳队列」而不是经典令牌桶：

    - 队列里存最近 ``capacity`` 次发送的时间戳；
    - 要发时看最早那次是否还在窗口内，在就睡到它过期。

    为什么不用「每 ``window/capacity`` 秒放一个令牌」的经典实现：
    那样突发能力只有 1，而 Discord 实际允许一次连发 5 条。滑动窗口既精确
    贴合官方口径，又保留了突发——用户看到「模型回了一长段被切成 4 段」
    时能一次性收到，而不是每 1 秒收一段。
    """

    def __init__(self, capacity: int = 5, window: float = 5.0) -> None:
        self._capacity = max(1, int(capacity))
        self._window = max(0.0, float(window))
        self._stamps: dict[str, list[float]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    async def acquire(self, key: str) -> None:
        """拿到一次发送许可；必要时 sleep 到窗口腾出空位。"""
        if self._window <= 0:
            return
        async with self._lock(key):
            loop = asyncio.get_running_loop()
            stamps = self._stamps.setdefault(key, [])
            while True:
                now = loop.time()
                # 丢掉已经滑出窗口的记录。
                while stamps and now - stamps[0] >= self._window:
                    stamps.pop(0)
                if len(stamps) < self._capacity:
                    stamps.append(now)
                    return
                wait = self._window - (now - stamps[0])
                # 加一点余量：服务端与我们本地时钟总有偏差，
                # 精确睡到边界上容易「刚好还是超限」。
                await asyncio.sleep(max(wait, 0.0) + 0.01)

    def forget(self, key: str) -> None:
        """清掉某个频道的记录（``stop()`` 时调用，避免长跑进程攒字典）。"""
        self._stamps.pop(key, None)
        self._locks.pop(key, None)

    def clear(self) -> None:
        self._stamps.clear()
        self._locks.clear()


class DiscordAPI:
    """Discord REST 客户端。

    生命周期：``start()`` 建 session，``close()`` 关掉。也可以由外部传一个
    共享的 ``aiohttp.ClientSession``（测试里就是这么做的）。
    """

    def __init__(
        self,
        token: str,
        *,
        base_url: str = DEFAULT_API_BASE,
        timeout: float = DEFAULT_TIMEOUT,
        session: aiohttp.ClientSession | None = None,
        rate_limiter: ChannelRateLimiter | None = None,
    ) -> None:
        if not token or not token.strip():
            raise ValueError("Discord bot token 不能为空")
        self._token = token.strip()
        self._base_url = (base_url or DEFAULT_API_BASE).rstrip("/")
        self._timeout = timeout
        #: 外部传进来的 session 归外部管，``close()`` 不关它。
        self._own_session = session is None
        self._session: aiohttp.ClientSession | None = session
        self._limiter = rate_limiter or ChannelRateLimiter()

    # -- 生命周期 ---------------------------------------------------------- #

    @property
    def session(self) -> aiohttp.ClientSession:
        if self._session is None:
            raise RuntimeError("DiscordAPI 未启动：请先 await api.start()")
        return self._session

    async def start(self) -> None:
        """建 HTTP session。重复调用幂等。"""
        if self._session is not None:
            return
        timeout = aiohttp.ClientTimeout(total=self._timeout)
        # **必须带 trust_env** —— aiohttp 的 ClientSession 默认不读 HTTP_PROXY。
        # 在必须走代理才能出网的环境里（WSL 走宿主代理、企业内网），
        # 默认行为只会得到语焉不详的 TimeoutError（discord.com 根本连不上）。
        self._session = aiohttp.ClientSession(timeout=timeout, trust_env=True)
        self._own_session = True

    async def close(self) -> None:
        """关掉自己建的 session。幂等；外部传入的 session 不动。"""
        session = self._session
        owned = self._own_session
        self._session = None
        self._own_session = False
        self._limiter.clear()
        if session is not None and owned and not session.closed:
            await session.close()

    # -- 内部 -------------------------------------------------------------- #

    @property
    def headers(self) -> dict[str, str]:
        """Discord 要求的两个 header。

        ``Authorization: Bot <token>`` 是 bot 身份的关键；``User-Agent``
        是 Discord 的硬性要求（缺了会被 Cloudflare 挡成 403，且错误信息
        只有一句 "You are being blocked"，非常难查）。
        """
        return {
            "Authorization": f"Bot {self._token}",
            "User-Agent": "DiscordBot (https://github.com/jarvis-adapter, 1.0.0)",
            "Content-Type": "application/json",
        }

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        what: str = "",
    ) -> Any:
        """发一次请求，处理 429 重试与非 2xx 错误。

        ``path`` 以 ``/`` 开头，拼在 ``base_url`` 后面。
        """
        url = f"{self._base_url}{path}"
        attempt = 0
        while True:
            try:
                async with self.session.request(
                    method, url, headers=self.headers, json=json_body
                ) as resp:
                    if resp.status == 429:
                        payload = await self._read_json(resp)
                        retry_after = self._retry_after(payload, resp)
                        attempt += 1
                        if attempt > MAX_RATE_LIMIT_RETRIES:
                            raise DiscordAPIError(
                                429,
                                f"限流重试 {MAX_RATE_LIMIT_RETRIES} 次仍被拒",
                                what=what,
                            )
                        logger.warning(
                            "Discord 限流 %s %s，%.2fs 后重试（第 %d 次）",
                            method,
                            path,
                            retry_after,
                            attempt,
                        )
                        # retry_after 是秒（浮点），官方文档明确。
                        await asyncio.sleep(retry_after)
                        continue

                    if resp.status in (401,):
                        raise DiscordAuthError(
                            401, await self._read_text(resp), what=what or "鉴权"
                        )
                    if resp.status == 403:
                        raise DiscordForbiddenError(
                            403, await self._read_text(resp), what=what or "权限"
                        )
                    if resp.status >= 400:
                        raise DiscordAPIError(
                            resp.status, await self._read_text(resp), what=what
                        )
                    if resp.status == 204:
                        return None
                    return await self._read_json(resp)
            except aiohttp.ClientError as exc:
                # 网络层错误（DNS / 连接重置 / TLS）。429 的重试逻辑不覆盖这里：
                # 那是「服务端让我慢点」，这是「根本没到服务端」，
                # 混在一起会让重试次数互相吞掉。
                raise DiscordAPIError(
                    0, f"{type(exc).__name__}: {exc}", what=what or "网络"
                ) from exc

    @staticmethod
    async def _read_text(resp: aiohttp.ClientResponse) -> str:
        try:
            return await resp.text()
        except Exception:  # pragma: no cover - 极少数编码问题
            return "<无法读取响应体>"

    @staticmethod
    async def _read_json(resp: aiohttp.ClientResponse) -> Any:
        """读 JSON，读不出来就回空 dict（204 与空体都会走到这）。"""
        text = await DiscordAPI._read_text(resp)
        if not text.strip():
            return {}
        import json

        try:
            return json.loads(text)
        except ValueError:
            return {"raw": text}

    @staticmethod
    def _retry_after(payload: Any, resp: aiohttp.ClientResponse) -> float:
        """从 429 响应里取等待秒数。

        三个来源，按可靠性排序：

        1. JSON 体里的 ``retry_after``（浮点秒）——最准
        2. ``Retry-After`` header（整数秒，HTTP 标准字段）
        3. ``X-RateLimit-Reset-After`` header（浮点秒）
        4. 兜底 1 秒

        取到负数或非数字一律走兜底：睡负数等于忙等。
        """
        if isinstance(payload, Mapping):
            value = payload.get("retry_after")
            seconds = _as_seconds(value)
            if seconds is not None:
                return seconds
        for header in ("Retry-After", "X-RateLimit-Reset-After"):
            raw = resp.headers.get(header)
            seconds = _as_seconds(raw)
            if seconds is not None:
                return seconds
        return DEFAULT_RETRY_AFTER

    # -- 公开 API ---------------------------------------------------------- #

    async def get_gateway_url(self) -> str:
        """``GET /gateway/bot`` → WSS 地址。

        返回的地址可能已经带 ``?v=10&encoding=json``（Discord 会这么给），
        也可能只有一个裸 ``wss://gateway.discord.gg``。**这里不拼参数**：
        拼接逻辑在 ``gateway.py``，因为「要不要加 ``?``」取决于原串里有没有
        query——两处各拼一次迟早会拼出 ``?...?``。
        """
        payload = await self._request("GET", "/gateway/bot", what="获取 Gateway 地址")
        if not isinstance(payload, Mapping):
            raise DiscordAPIError(0, f"gateway/bot 返回非对象: {payload!r}")
        url = payload.get("url")
        if not isinstance(url, str) or not url.startswith("wss://"):
            raise DiscordAPIError(0, f"gateway/bot 返回的 url 非法: {url!r}")
        shards = payload.get("shards")
        if isinstance(shards, int) and shards > 1:
            # 本插件不实现分片（sharding 要大公会才需要，且必须自己算
            # guild_id % shards 的分配）。说清楚，别让人以为是 bug。
            logger.warning(
                "该 bot 建议 %d 个分片；本插件未实现分片，将只连一个连接"
                "（超过 2500 个服务器时部分事件会缺失）",
                shards,
            )
        return url

    async def send_message(
        self,
        channel_id: str,
        content: str,
        reply_to: str | None = None,
        *,
        respect_rate_limit: bool = True,
    ) -> dict[str, Any]:
        """``POST /channels/{id}/messages``。

        参数
        ----
        channel_id:
            目标频道 / 私信频道 id。
        content:
            正文。Discord 上限 2000 字符，框架分段默认 1500，所以正常不会超；
            万一超了仍照发——服务端会 400，让错误显式暴露比静默截断好。
        reply_to:
            要引用回复的消息 id；``None`` 表示普通发送。
        respect_rate_limit:
            是否先过令牌桶。测试里关掉它可以让 429 分支不被本地限速干扰。
        """
        if not channel_id:
            raise ValueError("channel_id 不能为空")
        if respect_rate_limit:
            await self._limiter.acquire(channel_id)

        body: dict[str, Any] = {"content": content}
        if reply_to:
            # Discord 的引用回复：既要 message_reference，也要 allowed_mentions。
            # 不给 allowed_mentions 时，引用里重新出现的 @ 会被当成新提及
            # 再通知一次对方——那是很烦人的行为，所以显式关掉。
            body["message_reference"] = {"message_id": reply_to}
            body["allowed_mentions"] = {"replied_user": False}

        payload = await self._request(
            "POST",
            f"/channels/{channel_id}/messages",
            json_body=body,
            what="发送消息",
        )
        return payload if isinstance(payload, dict) else {"raw": payload}


def _as_seconds(value: Any) -> float | None:
    """把 ``retry_after`` 的各种形态转成非负浮点秒；不可用返回 ``None``。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        seconds = float(value)
    elif isinstance(value, str):
        try:
            seconds = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    if seconds < 0 or seconds != seconds:  # 负数 / NaN
        return None
    return seconds


__all__ = [
    "DEFAULT_API_BASE",
    "DEFAULT_RETRY_AFTER",
    "DEFAULT_TIMEOUT",
    "MAX_RATE_LIMIT_RETRIES",
    "ChannelRateLimiter",
    "DiscordAPI",
    "DiscordAPIError",
    "DiscordAuthError",
    "DiscordForbiddenError",
]

