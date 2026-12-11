"""钉钉 Open API 封装：token 缓存 + 机器人发消息。

# 为什么 token 必须缓存

``access_token`` 有效期 7200 秒，但**获取接口本身有频率限制**
（约 20 次/分钟）。每次发消息都去换，高频对话几轮就会撞上限流，
表现为「前几条能发，之后全部失败」——而且错误信息是「获取 token 失败」，
看起来像凭据问题。

所以这里缓存 token，并在**过期前提前刷新**：等到真正过期才换，
那一次请求必然失败。

# 为什么提前量是 5 分钟而不是 1 秒

时钟漂移。服务器时间与钉钉服务端差几十秒是常事，留 1 秒提前量等于
「经常用到一个已经过期的 token」。5 分钟足够覆盖正常漂移。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Mapping

import aiohttp

from jarvis_adapter.errors import AdapterError

__all__ = ["DingTalkAPIError", "DingTalkNetworkError", "DingTalkAPI"]

#: 提前刷新 token 的秒数。见模块文档。
TOKEN_REFRESH_MARGIN_SECONDS = 300


class DingTalkAPIError(AdapterError):
    """钉钉明确返回错误码（``errcode != 0``）。

    钉钉的 HTTP 状态码几乎总是 200，错误在 body 的 ``errcode`` / ``errmsg``
    里。只看状态码会把「token 无效」当成成功。
    """

    def __init__(self, errcode: int, errmsg: str, *, action: str = "") -> None:
        self.errcode = errcode
        self.errmsg = errmsg
        self.action = action
        super().__init__(f"钉钉 API 错误（{action}）errcode={errcode}: {errmsg}")


class DingTalkNetworkError(AdapterError):
    """网络层失败。"""


class DingTalkAPI:
    """钉钉 Open API 的最小封装。"""

    def __init__(
        self,
        app_key: str,
        app_secret: str,
        *,
        base_url: str = "https://oapi.dingtalk.com",
        timeout: float = 30.0,
        max_retries: int = 2,
        sleep: Any = None,
    ) -> None:
        self._app_key = app_key
        self._app_secret = app_secret
        self._base = base_url.rstrip("/")
        self._timeout = timeout
        self._max_retries = max(0, max_retries)
        self._sleep = sleep or asyncio.sleep
        self._session: aiohttp.ClientSession | None = None

        self._token = ""
        self._token_expires_at = 0.0
        """token 到期的 monotonic 时刻（已扣掉提前量）。"""

        self._token_lock = asyncio.Lock()
        """并发请求时只换一次 token。

        没有这把锁时，启动瞬间的并发请求会同时去换 token，
        白白消耗配额（而且可能触发限流）。
        """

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

    # -- 底层 ------------------------------------------------------------ #

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
        action: str = "",
    ) -> dict[str, Any]:
        last_error: Exception | None = None
        for attempt in range(self._max_retries + 1):
            try:
                session = self._get_session()
                url = f"{self._base}{path}"
                async with session.request(
                    method, url, params=dict(params or {}), json=json_body
                ) as resp:
                    if resp.status != 200:
                        last_error = DingTalkNetworkError(
                            f"HTTP {resp.status}（{action or path}）"
                        )
                        if attempt < self._max_retries:
                            await self._sleep(0.5 * (2**attempt))
                            continue
                        break

                    try:
                        body = await resp.json(content_type=None)
                    except Exception as exc:  # noqa: BLE001
                        raise DingTalkNetworkError(
                            f"钉钉响应不是合法 JSON（{action or path}）: {exc}"
                        ) from exc

                    if not isinstance(body, dict):
                        raise DingTalkNetworkError(
                            f"钉钉响应不是对象（{action or path}）"
                        )

                    errcode = body.get("errcode", 0)
                    if errcode not in (0, "0", None):
                        raise DingTalkAPIError(
                            int(errcode) if str(errcode).lstrip("-").isdigit() else -1,
                            str(body.get("errmsg") or ""),
                            action=action or path,
                        )
                    return body

            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_error = exc
                if attempt < self._max_retries:
                    await self._sleep(0.5 * (2**attempt))
                    continue
                break

        raise DingTalkNetworkError(
            f"钉钉请求失败（{action or path}）: {last_error}"
        ) from last_error

    # -- token ----------------------------------------------------------- #

    async def access_token(self) -> str:
        """取 access_token，必要时刷新。"""
        now = time.monotonic()
        if self._token and now < self._token_expires_at:
            return self._token

        async with self._token_lock:
            # 双检：等锁期间别人可能已经换好了
            now = time.monotonic()
            if self._token and now < self._token_expires_at:
                return self._token

            body = await self._request(
                "GET",
                "/gettoken",
                params={
                    "appkey": self._app_key,
                    "appsecret": self._app_secret,
                },
                action="gettoken",
            )
            token = str(body.get("access_token") or "")
            if not token:
                raise DingTalkAPIError(-1, "gettoken 未返回 access_token", action="gettoken")

            try:
                expires_in = int(body.get("expires_in") or 7200)
            except (TypeError, ValueError):
                expires_in = 7200

            self._token = token
            # 提前量取「5 分钟」与「有效期一半」中较小的那个，
            # 再从有效期里扣掉。
            #
            # 为什么用 min 而不是固定 5 分钟：有效期若只有 60 秒，
            # 扣 5 分钟会得到负数，max(1.0, ...) 把它拉回 1 秒 ——
            # 那等于「刚换完就快过期」，每条消息都重新换 token，
            # 反而把 gettoken 的配额打满。
            margin = min(TOKEN_REFRESH_MARGIN_SECONDS, expires_in / 2)
            ttl = max(0.5, expires_in - margin)
            self._token_expires_at = now + ttl
            return token

    def _invalidate_token(self) -> None:
        """让下次调用重新换 token。

        钉钉可能在 token 到期前就失效（改密码、踢下线）。
        收到 40014 / 42001 这类错误码时清掉缓存重试一次。
        """
        self._token = ""
        self._token_expires_at = 0.0

    # -- 业务 ------------------------------------------------------------ #

    async def send_robot_message(
        self,
        *,
        robot_code: str,
        user_ids: list[str] | None = None,
        open_conversation_id: str = "",
        text: str,
    ) -> dict[str, Any]:
        """机器人发消息。

        两种目标二选一：
        - ``user_ids``：单聊（钉钉会开一个与机器人的会话）
        - ``open_conversation_id``：群聊（群里 @ 机器人后拿到）
        """
        if not user_ids and not open_conversation_id:
            raise AdapterError("发消息需要 user_ids 或 open_conversation_id")

        msgparam: dict[str, Any] = {"content": text}
        payload: dict[str, Any] = {
            "robotCode": robot_code,
            "msgKey": "sampleText",
            "msgParam": _json_dumps(msgparam),
        }
        if user_ids:
            payload["userIds"] = ",".join(user_ids)
        else:
            payload["openConversationId"] = open_conversation_id

        token = await self.access_token()
        try:
            return await self._request(
                "POST",
                "/v1.0/robot/oToMessages/batchSend",
                params={"access_token": token},
                json_body=payload,
                action="batchSend",
            )
        except DingTalkAPIError as exc:
            # token 失效：清缓存重试一次
            if exc.errcode in (40014, 42001, 40001):
                self._invalidate_token()
                token = await self.access_token()
                return await self._request(
                    "POST",
                    "/v1.0/robot/oToMessages/batchSend",
                    params={"access_token": token},
                    json_body=payload,
                    action="batchSend(retry)",
                )
            raise

    async def send_group_message(
        self, *, robot_code: str, open_conversation_id: str, text: str
    ) -> dict[str, Any]:
        """群聊发消息。"""
        return await self.send_robot_message(
            robot_code=robot_code,
            open_conversation_id=open_conversation_id,
            text=text,
        )


def _json_dumps(value: Any) -> str:
    """紧凑 JSON。钉钉要求 ``msgParam`` 是**字符串**，不是对象。"""
    import json

    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
