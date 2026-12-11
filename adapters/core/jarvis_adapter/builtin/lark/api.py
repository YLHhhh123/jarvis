"""飞书/Lark Open API 封装：``tenant_access_token`` 缓存 + 发消息。

只包两件事
----------
1. ``auth/v3/tenant_access_token/internal``：拿 ``tenant_access_token``，
   **必须缓存**（有效期 2 小时）。
2. ``im/v1/messages``：往某个 ``chat_id`` 发一条消息。

不管的事
--------
回调服务（``adapter.py``）、加解密（``crypto.py``）、事件语义（``convert.py``）。
分开的好处是"发消息失败"和"解密失败"在测试里可以各自定位。

token 缓存为什么这么写（这不是优化，是硬要求）
----------------------------------------------
飞书的 ``tenant_access_token`` 有效期 **7200 秒**，而 ``tenant_access_token``
接口有**每分钟 100 次**的限流。每发一条消息就换一次 token 的写法：

- 消息量稍大（> 100 条/分钟）立刻撞限流，接口开始返回 99991400，
  表现是"bot 时好时坏"；
- 并发时多个协程同时换 token，飞书会**作废旧 token**（新 token 生效），
  于是"刚拿到就 401"，日志里全是没有规律的失败。

所以缓存做四件事：

1. **提前 300 秒过期**。7200 秒的 token 在 6900 秒时刷新，避免"缓存里还有
   3 秒、请求在路上走了 5 秒"这种边界失败。
2. **``asyncio.Lock`` 串行化刷新**。并发时只有第一个请求真的去打接口，
   其余 await 同一把锁后复用结果。
3. **收到 token 失效码时强制刷新并重试一次**。缓存时间戳是本地算的，对不上
   服务端真实过期时间（其他进程/其他实例换过 token）。这是**兜底**，
   不是常规路径。
4. **提前量不能吃掉整个有效期**。万一飞书返回 ``expire=200``（异常值），
   直接减 300 会变成"每次调用都刷新"，把限流额度烧光。

为什么用 ``time.monotonic`` 而不是 ``time.time``
------------------------------------------------
系统时钟被 NTP 往前跳时，用墙钟算的"还有多少秒过期"会突然变成负数或变得
很大。monotonic 不受影响。测试通过 ``clock=`` 注入假时钟。

为什么 ``content`` 是字符串
---------------------------
飞书 ``im/v1/messages`` 的 ``content`` 字段是 **JSON 字符串**
（``"{\\"text\\":\\"你好\\"}"``），不是对象。传对象会被拒（230001 / 参数错误），
而且错误信息完全看不出是类型问题。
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

#: 飞书开放平台 API 根地址（国际版 Lark 是 ``https://open.larksuite.com``）。
#: 两者 API 完全一致，只有域名不同，所以做成配置项。
DEFAULT_BASE_URL = "https://open.feishu.cn"

#: ``tenant_access_token`` 名义有效期（秒）。飞书文档写的是 7200。
TOKEN_TTL_SECONDS = 7200

#: 提前刷新的余量（秒）。见模块注释第 1 条。
TOKEN_REFRESH_MARGIN_SECONDS = 300

#: token 失效相关错误码：收到就强制刷新再重试一次。
#:
#: - 99991661 / 99991663 / 99991668 / 99991677：token 缺失 / 无效 / 过期
#: - 99991664：app 被停用（也归到这里，重试一次拿不到就报错）
TOKEN_INVALID_CODES = frozenset({99991661, 99991663, 99991664, 99991668, 99991677})

#: 频率超限错误码。
RATE_LIMIT_CODE = 99991400

#: ``receive_id_type``：我们统一按 ``chat_id`` 发（群和私聊都是 chat_id）。
RECEIVE_ID_TYPE = "chat_id"

#: 单次 HTTP 请求超时（秒）。飞书服务端一般 < 1s，给 10s 足够。
DEFAULT_TIMEOUT_SECONDS = 10.0


class LarkApiError(AdapterError):
    """调用飞书 API 失败。

    带 ``code`` / ``msg``：框架只记日志，但运维看到
    ``code=10003 msg=invalid param`` 能立刻知道是配置/参数问题，
    看到 ``code=99991400`` 知道是限流。
    """

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        msg: str = "",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.msg = msg


class LarkRateLimited(LarkApiError):
    """``code=99991400``：接口调用超过频率限制。退避后仍失败就抛这个。"""


class TokenError(LarkApiError):
    """拿不到 tenant_access_token（app_id/app_secret 错、网络不通、被限流）。"""


def _mask(secret: str) -> str:
    """日志里给密钥打码，保留头 4 位便于人工核对。"""
    if not secret:
        return "(空)"
    if len(secret) <= 8:
        return "***"
    return f"{secret[:4]}***"


class LarkApi:
    """飞书 Open API 客户端。

    参数
    ----
    app_id / app_secret:
        飞书开发者后台「凭证与基础信息」里的 App ID / App Secret。
    base_url:
        覆盖 API 根地址（国际版 Lark 用 ``https://open.larksuite.com``），
        测试时指向本地 mock。
    session:
        外部传入的 ``aiohttp.ClientSession``。框架不共享 session，插件自己建；
        测试传 mock 的。
    sleep / clock:
        注入点。测试用假时钟断言"缓存真的生效"，不必真的等 2 小时。
    """

    def __init__(
        self,
        *,
        app_id: str,
        app_secret: str,
        base_url: str = DEFAULT_BASE_URL,
        session: aiohttp.ClientSession | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        clock: Callable[[], float] | None = None,
        max_rate_limit_retries: int = 1,
    ) -> None:
        if not app_id or not app_secret:
            raise LarkApiError("app_id / app_secret 不能为空")
        self._app_id = app_id
        self._app_secret = app_secret
        self._base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self._session = session
        self._owns_session = session is None
        self._timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        self._sleep = sleep or asyncio.sleep
        self._clock = clock or time.monotonic
        self._max_rate_retries = max_rate_limit_retries

        self._token: str = ""
        self._token_expires_at: float = 0.0
        self._token_lock = asyncio.Lock()
        #: 统计用：真正打出去的换 token 次数。测试靠它断言"缓存生效"。
        self.token_fetches: int = 0

    # ------------------------------------------------------------------ #
    # 底层 HTTP
    # ------------------------------------------------------------------ #

    @property
    def session(self) -> aiohttp.ClientSession:
        """懒建 session。``start()`` 之前也可能被调用（比如自检）。"""
        if self._session is None or self._session.closed:
            # **必须带 trust_env** —— aiohttp 的 ClientSession 默认不读
            # HTTP_PROXY。在必须走代理才能出网的环境里，默认行为只会得到
            # 语焉不详的 TimeoutError。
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
        headers: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """发一次请求并解析 JSON。网络层错误统一转 :class:`LarkApiError`。

        为什么网络错误要包成 AdapterError：框架 ``send()`` 失败会重试一次，
        它 ``except Exception`` 都能接住；但运维看日志时需要一眼区分
        "网络不通"和"飞书拒绝"。
        """
        url = f"{self._base_url}{path}"
        # 状态码与 body 必须在 ``async with`` **内部**取出来：退出上下文时
        # 响应对象会被释放，之后再读 ``resp.status`` 属于未定义行为。
        status: int = 0
        text: str = ""
        try:
            async with self.session.request(
                method, url, params=params, json=json_body, headers=headers
            ) as resp:
                status = resp.status
                text = await resp.text()
        except asyncio.TimeoutError as exc:
            raise LarkApiError(
                f"请求飞书超时（{self._timeout.total}s）: {method} {path}"
            ) from exc
        except aiohttp.ClientError as exc:
            raise LarkApiError(
                f"请求飞书失败（网络层）: {method} {path}: {exc}"
            ) from exc

        # 飞书的业务错误也可能是 4xx/5xx，body 里仍然有 code/msg。
        # 所以先尝试解析 JSON，解析不了再按 HTTP 状态报错。
        try:
            payload = json.loads(text) if text else {}
        except ValueError:
            payload = None

        if not isinstance(payload, dict):
            if status != 200:
                raise LarkApiError(
                    f"飞书返回 HTTP {status}: {method} {path}: {text[:200]}"
                )
            raise LarkApiError(
                f"飞书返回的不是 JSON 对象: {method} {path}: {text[:200]}"
            )

        if status != 200 and "code" not in payload:
            raise LarkApiError(
                f"飞书返回 HTTP {status}: {method} {path}: {text[:200]}"
            )
        return payload

    @staticmethod
    def _check(payload: Mapping[str, Any], where: str) -> None:
        """把 ``code != 0`` 翻成异常；限流单独一类。"""
        code = int(payload.get("code", 0) or 0)
        if code == 0:
            return
        msg = str(payload.get("msg", "") or "")
        if code == RATE_LIMIT_CODE:
            raise LarkRateLimited(
                f"{where} 触发频率限制（99991400）: {msg}",
                code=code,
                msg=msg,
            )
        raise LarkApiError(
            f"{where} 失败: code={code} msg={msg}",
            code=code,
            msg=msg,
        )

    # ------------------------------------------------------------------ #
    # tenant_access_token
    # ------------------------------------------------------------------ #

    async def get_token(self, *, force: bool = False) -> str:
        """取 ``tenant_access_token``（带缓存）。``force=True`` 时无条件重拉。"""
        now = self._clock()
        if not force and self._token and now < self._token_expires_at:
            return self._token

        async with self._token_lock:
            # 双重检查：并发进来的一批请求里，只有第一个真的去打接口。
            # 这里必须重新读一次时钟和 token——等在锁上的这段时间里，
            # 前一个持有者可能已经刷新完了。
            now = self._clock()
            if not force and self._token and now < self._token_expires_at:
                return self._token
            return await self._fetch_token_locked()

    async def _fetch_token_locked(self) -> str:
        """真正打 ``tenant_access_token`` 的那一步。**调用方必须持有锁**。"""
        payload = await self._request_json(
            "POST",
            "/open-apis/auth/v3/tenant_access_token/internal",
            json_body={"app_id": self._app_id, "app_secret": self._app_secret},
        )
        try:
            self._check(payload, "tenant_access_token")
        except LarkApiError as exc:
            # 拿不到 token 时后续所有调用都没戏。清掉旧缓存，避免
            # "抱着一个已经失效的 token 一直重试"。
            self._token = ""
            self._token_expires_at = 0.0
            raise TokenError(
                f"获取 tenant_access_token 失败（app_id={_mask(self._app_id)}，"
                f"app_secret={_mask(self._app_secret)}）: {exc}",
                code=exc.code,
                msg=exc.msg,
            ) from exc

        token = str(payload.get("tenant_access_token", "") or "")
        if not token:
            raise TokenError(f"tenant_access_token 响应里没有 token: {payload}")

        # 飞书的字段名是 ``expire``（不是 expires_in），单位秒。
        expires_in = int(payload.get("expire", TOKEN_TTL_SECONDS) or TOKEN_TTL_SECONDS)
        margin = min(TOKEN_REFRESH_MARGIN_SECONDS, max(0, expires_in // 2))
        self._token = token
        self._token_expires_at = self._clock() + max(0, expires_in - margin)
        self.token_fetches += 1
        logger.debug(
            "已刷新 tenant_access_token（有效期 %ss，提前 %ss 过期，本次进程第 %d 次）",
            expires_in,
            margin,
            self.token_fetches,
        )
        return token

    def invalidate_token(self) -> None:
        """让缓存立即失效（收到 token 失效码时用）。"""
        self._token = ""
        self._token_expires_at = 0.0

    # ------------------------------------------------------------------ #
    # 发消息
    # ------------------------------------------------------------------ #

    async def send_text(
        self,
        receive_id: str,
        content: str,
        *,
        receive_id_type: str = RECEIVE_ID_TYPE,
        reply_to: str = "",
    ) -> dict[str, Any]:
        """给 ``receive_id``（默认当 ``chat_id``）发一条文本。

        参数
        ----
        receive_id:
            ``chat_id``（``oc_xxx``）。群和私聊都用它——飞书的私聊也有 chat_id，
            不需要区分 open_id/chat_id 两套发送路径。
        content:
            纯文本。内部会包成 ``{"text": ...}`` 再序列化成**字符串**。
        reply_to:
            要引用回复的 ``message_id``。空表示普通发送。

        返回原始响应 dict（含 ``data.message_id``），调用方可记日志。

        错误处理
        --------
        - token 失效码：刷新后**重试一次**。
        - 99991400：指数退避后重试，仍失败抛 :class:`LarkRateLimited`。
        - 其它：直接抛 :class:`LarkApiError`。
        """
        if not receive_id:
            raise LarkApiError("send_text 的 receive_id 为空")
        if not isinstance(content, str):
            raise LarkApiError(
                f"send_text 的 content 必须是字符串，收到 {type(content).__name__}"
            )
        if not content.strip():
            # 飞书会以 230001（参数错误）拒掉空文本，而那条错误信息完全
            # 看不出"是内容为空"。这里提前挡住，报错更直白。
            raise LarkApiError("send_text 的内容为空，飞书不接受空消息")

        # 见模块注释：content 必须是 JSON **字符串**。
        body: dict[str, Any] = {
            "receive_id": receive_id,
            "msg_type": "text",
            "content": json.dumps({"text": content}, ensure_ascii=False),
        }
        if reply_to:
            body["reply_message_id"] = reply_to

        return await self._call_with_token(
            "POST",
            "/open-apis/im/v1/messages",
            params={"receive_id_type": receive_id_type},
            json_body=body,
            where="im/v1/messages",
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
        """带 token 的调用：token 失效重试一次，限流退避重试。

        两个**独立的**计数：

        - ``token_retries``：token 失效只重试 1 次。第二次还失效说明不是
          token 的问题（权限、应用未发布、IP 白名单），继续重试只会刷屏。
        - ``rate_retries``：限流用指数退避（1s/2s/4s…），上限由
          ``max_rate_limit_retries`` 决定。两个计数不能共用——共用会出现
          "退避重试把 token 重试额度也烧了"。
        """
        token = await self.get_token()
        token_retries = 0
        rate_retries = 0

        while True:
            payload = await self._request_json(
                method,
                path,
                params=params,
                json_body=json_body,
                headers={"Authorization": f"Bearer {token}"},
            )
            code = int(payload.get("code", 0) or 0)
            msg = str(payload.get("msg", "") or "")

            if code in TOKEN_INVALID_CODES:
                self.invalidate_token()
                if token_retries >= 1:
                    raise LarkApiError(
                        f"{where} 刷新 token 后仍返回 code={code}：{msg}"
                        f"（检查应用是否已发布、是否开通 im:message 权限）",
                        code=code,
                        msg=msg,
                    )
                token_retries += 1
                logger.warning(
                    "%s 返回 %s（tenant_access_token 已失效），强制刷新后重试一次",
                    where,
                    code,
                )
                token = await self.get_token(force=True)
                continue

            if code == RATE_LIMIT_CODE:
                if rate_retries >= self._max_rate_retries:
                    raise LarkRateLimited(
                        f"{where} 触发频率限制（99991400），已退避 {rate_retries} 次"
                        f"仍失败: {msg}",
                        code=code,
                        msg=msg,
                    )
                delay = float(2**rate_retries)  # 1s, 2s, 4s...
                rate_retries += 1
                logger.warning(
                    "%s 触发频率限制（99991400），%.0fs 后重试（第 %d 次）",
                    where,
                    delay,
                    rate_retries,
                )
                await self._sleep(delay)
                continue

            self._check(payload, where)
            return payload


__all__ = [
    "DEFAULT_BASE_URL",
    "DEFAULT_TIMEOUT_SECONDS",
    "RATE_LIMIT_CODE",
    "RECEIVE_ID_TYPE",
    "TOKEN_INVALID_CODES",
    "TOKEN_REFRESH_MARGIN_SECONDS",
    "TOKEN_TTL_SECONDS",
    "LarkApi",
    "LarkApiError",
    "LarkRateLimited",
    "TokenError",
]
