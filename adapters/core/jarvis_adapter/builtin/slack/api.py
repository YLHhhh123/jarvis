"""Slack Web API 封装。

只包这一个适配器用得到的接口：发消息、取历史、开 Socket Mode 连接。
不做「通用 Slack SDK」—— 那会把限流、重试、错误翻译的语义绑在一个
我们控制不了的抽象上。

# 为什么所有请求都走 ``POST``

Slack 的 Web API 接受 GET 和 POST，但 GET 会把 token 放进 query string，
那会出现在代理日志、浏览器历史、错误堆栈里。统一 POST + ``Authorization``
头，token 只在一个地方出现。

# 429 的处理

Slack 在超限时返回 429 并带 ``Retry-After``（**秒**，整数）。
它与 Telegram 的 ``retry_after``（在 JSON body 里）位置不同 ——
照抄 Telegram 的实现会永远读不到这个头，表现为「一限流就永久失败」。
"""

from __future__ import annotations

import asyncio
from typing import Any, Mapping

import aiohttp

from jarvis_adapter.errors import AdapterError

__all__ = [
    "SlackAPIError",
    "SlackNetworkError",
    "SlackAPI",
]


class SlackAPIError(AdapterError):
    """Slack 明确返回 ``ok: false``。

    注意 Slack 的 HTTP 状态码经常是 200，错误在 body 的 ``ok`` / ``error``
    字段里。只看状态码会把「channel_not_found」当成成功。
    """

    def __init__(self, error: str, *, method: str = "", status: int = 200) -> None:
        self.error = error
        self.method = method
        self.status = status
        super().__init__(f"Slack API 错误（{method}）: {error}")


class SlackNetworkError(AdapterError):
    """网络层失败（连不上、超时、读不到响应）。"""


def _retry_after_of(headers: Mapping[str, str], status: int) -> float:
    """从响应里取重试等待秒数。

    Slack 用 ``Retry-After`` **响应头**。取不到时给一个保守默认值 ——
    立刻重试只会让限流窗口更久。
    """
    if status != 429:
        return 0.0
    raw = headers.get("Retry-After") or headers.get("retry-after") or ""
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 1.0


class SlackAPI:
    """Slack Web API 的最小封装。"""

    def __init__(
        self,
        token: str,
        *,
        base_url: str = "https://slack.com/api",
        app_token: str = "",
        timeout: float = 30.0,
        max_retries: int = 3,
        sleep: Any = None,
    ) -> None:
        self._token = token
        self._app_token = app_token
        self._base = base_url.rstrip("/")
        self._timeout = timeout
        self._max_retries = max(0, max_retries)
        self._sleep = sleep or asyncio.sleep
        self._session: aiohttp.ClientSession | None = None

    # -- 生命周期 -------------------------------------------------------- #

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self._timeout)
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    # -- 底层请求 -------------------------------------------------------- #

    def _url(self, method: str) -> str:
        return f"{self._base}/{method}"

    async def _post(
        self,
        method: str,
        payload: Mapping[str, Any] | None = None,
        *,
        token: str | None = None,
    ) -> dict[str, Any]:
        """发一次 POST，处理 429 重试与 ``ok:false``。"""
        use_token = token if token is not None else self._token
        headers = {
            "Authorization": f"Bearer {use_token}",
            "Content-Type": "application/json; charset=utf-8",
        }
        last_error: Exception | None = None

        for attempt in range(self._max_retries + 1):
            try:
                session = self._get_session()
                async with session.post(
                    self._url(method), json=dict(payload or {}), headers=headers
                ) as resp:
                    status = resp.status
                    wait = _retry_after_of(dict(resp.headers), status)
                    if wait > 0 and attempt < self._max_retries:
                        # 限流不是错误，是「等一会儿」。等完重试。
                        await self._sleep(wait)
                        continue

                    try:
                        body = await resp.json(content_type=None)
                    except Exception as exc:  # noqa: BLE001
                        raise SlackNetworkError(
                            f"Slack 响应不是合法 JSON（{method}）: {exc}"
                        ) from exc

                    if not isinstance(body, dict):
                        raise SlackNetworkError(
                            f"Slack 响应不是对象（{method}）: {type(body).__name__}"
                        )

                    if body.get("ok"):
                        return body

                    error = str(body.get("error") or "unknown_error")
                    # 429 且还有重试机会时继续等
                    if error == "ratelimited" and attempt < self._max_retries:
                        await self._sleep(wait or 1.0)
                        continue
                    raise SlackAPIError(error, method=method, status=status)

            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_error = exc
                if attempt >= self._max_retries:
                    break
                # 指数退避：0.5s, 1s, 2s
                await self._sleep(0.5 * (2**attempt))

        raise SlackNetworkError(
            f"Slack 请求失败（{method}）: {last_error}"
        ) from last_error

    # -- 业务接口 -------------------------------------------------------- #

    async def auth_test(self) -> dict[str, Any]:
        """验证 bot_token 并拿到自己的 user_id / bot_id。

        启动时调一次：既能确认凭据有效，也能拿到 ``bot_user_id`` 用来
        忽略自己发的消息（不忽略会自问自答）。
        """
        return await self._post("auth.test")

    async def open_connection(self) -> str:
        """Socket Mode：换取 wss URL。

        这一步用的是 **app_token**（``xapp-``），不是 bot_token。
        两者混用会得到 ``not_allowed_token_type``。
        """
        body = await self._post("apps.connections.open", token=self._app_token)
        url = body.get("url")
        if not isinstance(url, str) or not url:
            raise SlackAPIError("apps.connections.open 未返回 url", method="apps.connections.open")
        return url

    async def send_message(
        self,
        channel: str,
        text: str,
        *,
        thread_ts: str = "",
    ) -> dict[str, Any]:
        """发一条消息。

        ``thread_ts`` 非空时发到该线程下 —— 群聊里保持对话不散。
        """
        payload: dict[str, Any] = {"channel": channel, "text": text}
        if thread_ts:
            payload["thread_ts"] = thread_ts
        return await self._post("chat.postMessage", payload)

    async def post_ephemeral(
        self, channel: str, user: str, text: str
    ) -> dict[str, Any]:
        """只对某个用户可见的消息。用于「正在处理」这类临时反馈。"""
        return await self._post(
            "chat.postEphemeral",
            {"channel": channel, "user": user, "text": text},
        )

    async def conversations_history(
        self, channel: str, *, limit: int = 20
    ) -> dict[str, Any]:
        """取最近的频道消息。调试与补上下文用。"""
        return await self._post(
            "conversations.history", {"channel": channel, "limit": limit}
        )
