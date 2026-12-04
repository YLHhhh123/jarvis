"""企业微信服务端 API 封装：access_token 缓存 + 发消息 + 群机器人 webhook。

只包三件事
----------
1. ``gettoken``：拿 ``access_token``，**带缓存**（有效期 7200s）。
2. ``message/send``：给某个 userid 发文本（应用消息，能收能发）。
3. ``webhook/send``：群机器人（只能发，不能收）。

不管的事
--------
回调服务（``adapter.py``）、加解密（``crypto.py``）、消息语义（``convert.py``）。
它们各自独立成文件，这样"发消息失败"和"解密失败"在测试里可以分开定位。

token 缓存为什么这么写
----------------------
企业微信的 ``access_token`` 有效期 7200 秒，但**调用次数是有配额的**，
而且同一个 corpid+secret 反复 gettoken 会让**旧的 token 立即失效**。
真实事故是这样发生的：

- 一个进程每发一条消息就 gettoken 一次 → 配额烧光，返回 45009；
- 或者两个进程（或两个线程）同时 gettoken → 先拿到的那个立刻失效，
  于是"刚拿到 token 就 40014"。

所以这里的缓存做三件事：

1. **提前 300 秒过期**。7200 秒的 token 在 6900 秒时刷新，避免"缓存里还有
   3 秒、请求在路上走了 5 秒"这种边界失败。
2. **``asyncio.Lock`` 串行化刷新**。并发时只有第一个请求真的去 gettoken，
   其余 await 同一个锁后复用结果。
3. **收到 40014/42001 时强制刷新并重试一次**。缓存时间戳是本地算的，
   对不上服务端真实过期时间（企业可能在其他地方调用了 gettoken 让我们的
   失效）。这是**兜底**，不是常规路径。

为什么不用 aiohttp 的 ``TCPConnector(limit=...)`` 压并发
-------------------------------------------------------
调用频率由调用方决定（框架的 Pipeline 已有 ``max_concurrency``）。
这里再压一层会让"消息发出去了但卡在适配器里"变得难解释。只设超时。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Awaitable, Callable, Mapping

import aiohttp

from jarvis_adapter.errors import AdapterError

logger = logging.getLogger(__name__)

#: 企业微信 API 根地址。测试通过 ``base_url`` 覆盖成 mock server。
DEFAULT_BASE_URL = "https://qyapi.weixin.qq.com"

#: access_token 名义有效期（秒）。企业微信文档写的是 7200。
TOKEN_TTL_SECONDS = 7200

#: 提前刷新的余量（秒）。见模块注释第 1 条。
TOKEN_REFRESH_MARGIN_SECONDS = 300

#: token 失效相关错误码：收到就强制刷新再试一次。
TOKEN_INVALID_CODES = frozenset({40014, 42001})

#: 频率超限错误码。
RATE_LIMIT_CODE = 45009

#: 单次 HTTP 请求超时（秒）。企业微信服务端一般 < 1s，给 10s 足够。
DEFAULT_TIMEOUT_SECONDS = 10.0


class WeComApiError(AdapterError):
    """调用企业微信 API 失败。

    带 ``errcode`` / ``errmsg``：框架只记日志，但运维看到
    ``errcode=40013 errmsg=invalid corpid`` 能立刻知道是配置问题，
    看到 ``-1 system busy`` 知道是对方的问题。
    """

    def __init__(
        self,
        message: str,
        *,
        errcode: int | None = None,
        errmsg: str = "",
    ) -> None:
        super().__init__(message)
        self.errcode = errcode
        self.errmsg = errmsg


class WeComRateLimited(WeComApiError):
    """``errcode=45009``：接口调用超过限制。退避后仍失败就抛这个。"""


class TokenError(WeComApiError):
    """拿不到 access_token（corpid/secret 错、网络不通、配额耗尽）。"""


def _mask(secret: str) -> str:
    """日志里给密钥打码，保留头 4 位便于人工核对。"""
    if not secret:
        return "(空)"
    if len(secret) <= 8:
        return "***"
    return f"{secret[:4]}***"


class WeComApi:
    """企业微信 API 客户端。

    参数
    ----
    corp_id / corp_secret:
        自建应用的 corpid 与 Secret（「应用管理 → 应用 → Secret」）。
    agent_id:
        应用 AgentId。发消息时必填；``0`` 表示未配置（发消息会立刻报错）。
    webhook_key:
        群机器人 key（``webhook/send?key=xxx`` 里那段）。空串表示不用 webhook。
    base_url:
        覆盖 API 根地址，测试用。生产保持默认。
    session:
        外部传入的 ``aiohttp.ClientSession``。框架不共享 session，
        插件自己建；测试传 mock 的。
    """

    def __init__(
        self,
        *,
        corp_id: str,
        corp_secret: str,
        agent_id: int = 0,
        webhook_key: str = "",
        base_url: str = DEFAULT_BASE_URL,
        session: aiohttp.ClientSession | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        clock: Callable[[], float] | None = None,
        max_rate_limit_retries: int = 1,
    ) -> None:
        if not corp_id or not corp_secret:
            raise WeComApiError("corp_id / corp_secret 不能为空")
        self._corp_id = corp_id
        self._corp_secret = corp_secret
        self._agent_id = int(agent_id or 0)
        self._webhook_key = webhook_key or ""
        self._base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self._session = session
        self._owns_session = session is None
        self._timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        self._sleep = sleep or asyncio.sleep
        # 用 monotonic 而不是 time.time()：系统时钟被 NTP 往前跳时，
        # 用墙钟算的"还有多少秒过期"会突然变成负数或变得很大。
        self._clock = clock or time.monotonic
        self._max_rate_retries = max_rate_limit_retries

        self._token: str = ""
        self._token_expires_at: float = 0.0
        self._token_lock = asyncio.Lock()
        #: 统计用：真正打出去的 gettoken 次数。测试靠它断言"缓存生效"。
        self.token_fetches: int = 0

    # ------------------------------------------------------------------ #
    # 底层 HTTP
    # ------------------------------------------------------------------ #

    @property
    def session(self) -> aiohttp.ClientSession:
        """懒建 session。``start()`` 之前也可能被调用（比如自检）。"""
        if self._session is None or self._session.closed:
            # **必须带 trust_env** —— aiohttp 的 ClientSession 默认不读 HTTP_PROXY。
            # 在必须走代理才能出网的环境里（WSL 走宿主代理、企业内网），
            # 默认行为只会得到语焉不详的 TimeoutError。
            self._session = aiohttp.ClientSession(
                timeout=self._timeout,
                trust_env=True,
            )
            self._owns_session = True
        return self._session

    async def close(self) -> None:
        """关掉自己建的 session。外部传进来的不动（谁建谁关）。"""
        if self._session is not None and not self._session.closed and self._owns_session:
            await self._session.close()
        self._session = None
        self._owns_session = False

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """发一次请求并解析 JSON。网络层错误统一转 :class:`WeComApiError`。

        为什么网络错误要包成 AdapterError：框架 ``send()`` 失败会重试一次，
        它 ``except Exception`` 都能接住；但运维看日志时需要一眼区分
        "网络不通"和"企业微信拒绝"——所以这里把 ``aiohttp.ClientError``
        / 超时 全部翻译成带上下文的 ``WeComApiError``。
        """
        url = f"{self._base_url}{path}"
        # 状态码与 body 必须在 ``async with`` **内部**取出来：退出上下文时
        # 响应对象会被释放，之后再读 ``resp.status`` 属于未定义行为
        # （aiohttp 会抛 "Connection closed" 或返回脏值）。
        status: int = 0
        text: str = ""
        try:
            async with self.session.request(
                method, url, params=params, json=json_body
            ) as resp:
                status = resp.status
                text = await resp.text()
        except asyncio.TimeoutError as exc:
            raise WeComApiError(
                f"请求企业微信超时（{self._timeout.total}s）: {method} {path}"
            ) from exc
        except aiohttp.ClientError as exc:
            raise WeComApiError(
                f"请求企业微信失败（网络层）: {method} {path}: {exc}"
            ) from exc

        if status != 200:
            raise WeComApiError(
                f"企业微信返回 HTTP {status}: {method} {path}: {text[:200]}"
            )

        try:
            payload = json.loads(text)
        except ValueError as exc:
            raise WeComApiError(
                f"企业微信返回的不是 JSON: {method} {path}: {text[:200]}"
            ) from exc
        if not isinstance(payload, dict):
            raise WeComApiError(
                f"企业微信返回的 JSON 不是对象: {method} {path}: {text[:200]}"
            )
        return payload

    @staticmethod
    def _check(payload: Mapping[str, Any], where: str) -> None:
        """把 ``errcode != 0`` 翻成异常；45009 单独一类。"""
        errcode = int(payload.get("errcode", 0) or 0)
        if errcode == 0:
            return
        errmsg = str(payload.get("errmsg", ""))
        if errcode == RATE_LIMIT_CODE:
            raise WeComRateLimited(
                f"{where} 触发频率限制（45009）: {errmsg}",
                errcode=errcode,
                errmsg=errmsg,
            )
        raise WeComApiError(
            f"{where} 失败: errcode={errcode} errmsg={errmsg}",
            errcode=errcode,
            errmsg=errmsg,
        )

    # ------------------------------------------------------------------ #
    # access_token
    # ------------------------------------------------------------------ #

    async def get_token(self, *, force: bool = False) -> str:
        """取 access_token（带缓存）。``force=True`` 时无条件重新拉取。"""
        now = self._clock()
        if not force and self._token and now < self._token_expires_at:
            return self._token

        async with self._token_lock:
            # 双重检查：并发进来的一批请求里，只有第一个真的去拉。
            # 这里必须重新读一次时钟和 token——等在锁上的这段时间里，
            # 前一个持有者可能已经刷新完了。
            now = self._clock()
            if not force and self._token and now < self._token_expires_at:
                return self._token
            return await self._fetch_token_locked()

    async def _fetch_token_locked(self) -> str:
        """真正发 gettoken 的那一步。**调用方必须持有 ``_token_lock``**。"""
        payload = await self._request_json(
            "GET",
            "/cgi-bin/gettoken",
            params={"corpid": self._corp_id, "corpsecret": self._corp_secret},
        )
        try:
            self._check(payload, "gettoken")
        except WeComApiError as exc:
            # 拿不到 token 时，后续所有调用都没戏。清掉旧缓存，
            # 避免"抱着一个已经失效的 token 一直重试"。
            self._token = ""
            self._token_expires_at = 0.0
            raise TokenError(
                f"获取 access_token 失败（corpid={_mask(self._corp_id)}，"
                f"secret={_mask(self._corp_secret)}）: {exc}",
                errcode=exc.errcode,
                errmsg=exc.errmsg,
            ) from exc

        token = str(payload.get("access_token", "") or "")
        if not token:
            raise TokenError(f"gettoken 返回里没有 access_token: {payload}")

        expires_in = int(payload.get("expires_in", TOKEN_TTL_SECONDS) or TOKEN_TTL_SECONDS)
        # 提前量不能吃掉整个有效期：企业微信若返回 200 秒（异常值），
        # 直接减 300 会变成"每次都刷新"，把配额烧光。
        margin = min(TOKEN_REFRESH_MARGIN_SECONDS, max(0, expires_in // 2))
        self._token = token
        self._token_expires_at = self._clock() + max(0, expires_in - margin)
        self.token_fetches += 1
        logger.debug(
            "已刷新 access_token（有效期 %ss，提前 %ss 过期，本次进程第 %d 次）",
            expires_in,
            margin,
            self.token_fetches,
        )
        return token

    def invalidate_token(self) -> None:
        """让缓存立即失效（收到 40014/42001 时用）。"""
        self._token = ""
        self._token_expires_at = 0.0

    # ------------------------------------------------------------------ #
    # 发消息（应用消息）
    # ------------------------------------------------------------------ #

    async def send_text(
        self,
        to_user: str,
        content: str,
        *,
        agent_id: int | None = None,
        duplicate_check_interval: int | None = None,
    ) -> dict[str, Any]:
        """给一个或多个 userid 发文本消息。

        ``to_user`` 用 ``|`` 分隔多人（企业微信语法）。``@all`` 表示全员——
        本插件不主动用它（那是运维决定，不是聊天回复该干的事）。

        返回原始响应 dict（含 ``msgid``），调用方可记日志。

        错误处理
        --------
        - 40014 / 42001：token 失效 → 刷新后**重试一次**。
        - 45009：频率超限 → 指数退避后重试，仍失败抛 :class:`WeComRateLimited`。
        - 其它：直接抛 :class:`WeComApiError`。
        """
        target_agent = self._agent_id if agent_id is None else int(agent_id)
        if target_agent <= 0:
            raise WeComApiError(
                "agent_id 未配置或非法：应用消息必须带 AgentId。"
                "请在 [adapters.wecom] 里填 agent_id"
            )
        if not to_user:
            raise WeComApiError("send_text 的 to_user 为空")
        if not isinstance(content, str):
            raise WeComApiError(
                f"send_text 的 content 必须是字符串，收到 {type(content).__name__}"
            )

        body: dict[str, Any] = {
            "touser": to_user,
            "msgtype": "text",
            "agentid": target_agent,
            "text": {"content": content},
        }
        if duplicate_check_interval:
            # 企业微信的去重窗口（秒）。同一内容在此窗口内重复发送会被丢弃。
            # 适配器用不到它，留给需要"防抖通知"的调用方。
            body["duplicate_check_interval"] = int(duplicate_check_interval)

        return await self._call_with_token(
            "POST", "/cgi-bin/message/send", json_body=body, where="message/send"
        )

    async def _call_with_token(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
        where: str,
    ) -> dict[str, Any]:
        """带 token 的调用：token 失效重试一次，45009 退避重试。

        两个**独立的**计数：

        - ``token_retries``：token 失效只重试 1 次。第二次还 40014 说明不是
          token 的问题（权限、IP 白名单、应用未授权），继续重试只会刷屏。
        - ``rate_retries``：45009 用指数退避（1s/2s/4s…），上限由
          ``max_rate_limit_retries`` 决定。既然后者是配置项，两个计数就不能
          共用一个变量——共用会出现"退避重试把 token 重试额度也烧了"。
        """
        token = await self.get_token()
        token_retries = 0
        rate_retries = 0

        while True:
            merged = dict(params or {})
            merged["access_token"] = token
            payload = await self._request_json(
                method, path, params=merged, json_body=json_body
            )
            errcode = int(payload.get("errcode", 0) or 0)
            errmsg = str(payload.get("errmsg", ""))

            if errcode in TOKEN_INVALID_CODES:
                self.invalidate_token()
                if token_retries >= 1:
                    raise WeComApiError(
                        f"{where} 刷新 token 后仍返回 errcode={errcode}：{errmsg}"
                        f"（检查应用是否有该接口权限、IP 白名单是否包含本机）",
                        errcode=errcode,
                        errmsg=errmsg,
                    )
                token_retries += 1
                logger.warning(
                    "%s 返回 %s（token 已失效），强制刷新后重试一次", where, errcode
                )
                token = await self.get_token(force=True)
                continue

            if errcode == RATE_LIMIT_CODE:
                if rate_retries >= self._max_rate_retries:
                    raise WeComRateLimited(
                        f"{where} 触发频率限制（45009），已退避 {rate_retries} 次仍失败: "
                        f"{errmsg}",
                        errcode=errcode,
                        errmsg=errmsg,
                    )
                delay = float(2**rate_retries)  # 1s, 2s, 4s...
                rate_retries += 1
                logger.warning(
                    "%s 触发频率限制（45009），%.0fs 后重试（第 %d 次）",
                    where,
                    delay,
                    rate_retries,
                )
                await self._sleep(delay)
                continue

            self._check(payload, where)
            return payload

    # ------------------------------------------------------------------ #
    # 群机器人 webhook（只发不收）
    # ------------------------------------------------------------------ #

    async def send_webhook_text(self, content: str) -> dict[str, Any]:
        """通过群机器人 webhook 发一条文本。

        为什么单独一条路：webhook 的 key 是**每个群**独立的，不需要 access_token，
        也不需要 agentid。它和「应用消息」是两套完全不同的发送通道，
        硬塞进一个方法只会长出一堆 ``if webhook_key``。
        """
        if not self._webhook_key:
            raise WeComApiError("未配置 webhook_key，无法使用群机器人发送")
        if not isinstance(content, str) or not content:
            raise WeComApiError("webhook 文本内容不能为空")

        payload = await self._request_json(
            "POST",
            "/cgi-bin/webhook/send",
            params={"key": self._webhook_key},
            json_body={"msgtype": "text", "text": {"content": content}},
        )
        self._check(payload, "webhook/send")
        return payload


__all__ = [
    "DEFAULT_BASE_URL",
    "DEFAULT_TIMEOUT_SECONDS",
    "RATE_LIMIT_CODE",
    "TOKEN_INVALID_CODES",
    "TOKEN_REFRESH_MARGIN_SECONDS",
    "TOKEN_TTL_SECONDS",
    "TokenError",
    "WeComApi",
    "WeComApiError",
    "WeComRateLimited",
]
