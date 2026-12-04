"""Jarvis HTTP 客户端：``POST /v1/chat`` 与 ``GET /v1/health``。

为什么用 aiohttp 而不是 httpx
-----------------------------
``aiocqhttp`` 自己依赖 httpx，但那条链路只在 ``api_root``（HTTP 上报/HTTP API）
模式下才会用到，本适配器走反向 WS，永远不碰它。这里单独用 aiohttp 的理由：

1. ``aiohttp.ClientTimeout`` 能把 ``connect`` 和 ``sock_read`` 拆开，正好对应
   需求里的「连接超时 5s、读超时 180s」。httpx 也能拆，但 aiohttp 的
   ``sock_read`` 是「两次 socket 读之间」的超时，比 httpx 的 ``read`` 更贴近
   「Jarvis 在长任务里偶尔吐一点字节」这种真实场景。
2. 不想让 Jarvis 客户端和 aiocqhttp 的 HTTP API 共用同一个 httpx 版本/连接池
   配置——两个子系统的超时策略完全不同，混在一起排查问题会互相污染。
3. 连接池复用（``ClientSession``）在 aiohttp 里是显式的、可预期的。

超时策略
--------
- ``connect=5s``：Jarvis 在本机/内网，5 秒连不上就是真连不上。
- ``sock_read=180s``：Jarvis 可能跑长任务（工具调用、多轮思考），单个读不得
  低于这个值。**不能**用 ``total=``，因为 ``total`` 会把「连接+传输+处理」全部
  算进去，长任务必然被误杀。

重试策略
--------
- 只重试**传输层失败**（连不上、连接被掐、超时）和 **5xx**。
- **4xx 一律不重试**：4xx 说明请求本身不合契约（字段拼错、session_id 非法），
  再发 100 次也是同样的 400，只会把 Jarvis 的日志刷满。
- 退避序列 ``0.5s, 1s``（可配）。
- ``max_retries=2`` 意味着**总共最多 3 次尝试**。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Mapping

import aiohttp

from .config import JarvisConfig

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# 结果与异常
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class ChatResult:
    """``POST /v1/chat`` 的结构化响应。"""

    reply: str
    executed: bool = False
    task_id: str | None = None
    elapsed_ms: int | None = None

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "ChatResult":
        reply = payload.get("reply")
        if reply is None:
            raise JarvisProtocolError("响应缺少 reply 字段")
        if not isinstance(reply, str):
            # 宽容处理：有的实现会把 reply 塞成数字/数组
            reply = str(reply)
        executed = bool(payload.get("executed", False))
        task_id = payload.get("task_id")
        elapsed = payload.get("elapsed_ms")
        try:
            elapsed_ms = int(elapsed) if elapsed is not None else None
        except (TypeError, ValueError):
            elapsed_ms = None
        return cls(
            reply=reply,
            executed=executed,
            task_id=str(task_id) if task_id is not None else None,
            elapsed_ms=elapsed_ms,
        )


@dataclass(frozen=True, slots=True)
class HealthResult:
    """``GET /v1/health`` 的结构化响应。"""

    ok: bool
    version: str | None = None
    model: str | None = None
    persona: str | None = None

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "HealthResult":
        return cls(
            ok=bool(payload.get("ok", False)),
            version=_opt_str(payload.get("version")),
            model=_opt_str(payload.get("model")),
            persona=_opt_str(payload.get("persona")),
        )

    def describe(self) -> str:
        return (
            f"ok={self.ok} version={self.version or '?'} "
            f"model={self.model or '?'} persona={self.persona or '?'}"
        )


def _opt_str(value: Any) -> str | None:
    return None if value is None else str(value)


class JarvisError(Exception):
    """Jarvis 调用失败的基类。"""


class JarvisTimeoutError(JarvisError):
    """超时（连接或读）。可重试。"""


class JarvisUnavailableError(JarvisError):
    """连不上 / 连接中断。可重试。"""


class JarvisHTTPError(JarvisError):
    """收到了 HTTP 响应但状态码非 2xx。

    ``retriable`` 为 False 时（4xx）调用方应直接放弃，不要退避重试。
    """

    def __init__(self, status: int, body: str, retriable: bool) -> None:
        super().__init__(f"HTTP {status}: {body[:200]}")
        self.status = status
        self.body = body
        self.retriable = retriable


class JarvisProtocolError(JarvisError):
    """响应不是合法 JSON，或缺少必需字段。重试无意义。"""


# --------------------------------------------------------------------------- #
# 客户端
# --------------------------------------------------------------------------- #


class JarvisClient:
    """带重试与超时的 Jarvis 客户端。

    **生命周期**：用 ``async with`` 或显式 ``await client.close()``。
    ``ClientSession`` 内部持有连接池，不关会漏 socket。
    """

    def __init__(
        self,
        config: JarvisConfig,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self._config = config
        self._own_session = session is None
        self._session = session
        # aiohttp 的 ClientTimeout 是 per-request 可见的；这里给出统一默认值
        self._timeout = aiohttp.ClientTimeout(
            total=None,  # 不用 total：长任务不能被"总时长"误杀
            connect=config.connect_timeout_seconds,
            sock_read=config.timeout_seconds,
        )

    # -- session 管理 ------------------------------------------------------ #

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self._timeout)
            self._own_session = True
        return self._session

    async def close(self) -> None:
        if self._own_session and self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def __aenter__(self) -> "JarvisClient":
        self._get_session()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    # -- 公共 API ---------------------------------------------------------- #

    async def health(self) -> HealthResult:
        """探查 Jarvis 是否在线。不重试——这是探活，失败了调用方自然知道。"""
        url = f"{self._config.base_url}/v1/health"
        session = self._get_session()
        try:
            async with session.get(url) as resp:
                body = await resp.text()
                if resp.status >= 400:
                    raise JarvisHTTPError(resp.status, body, retriable=False)
                payload = _parse_json(body, url)
                return HealthResult.from_payload(payload)
        except asyncio.TimeoutError as exc:
            raise JarvisTimeoutError(f"探活超时: {url}") from exc
        except aiohttp.ClientError as exc:
            raise JarvisUnavailableError(f"探活失败: {exc}") from exc

    async def chat(
        self,
        session_id: str,
        text: str,
        user_id: str,
        platform: str = "qq",
    ) -> ChatResult:
        """调用 ``POST /v1/chat``，内部处理重试与退避。

        抛出：``JarvisHTTPError`` / ``JarvisTimeoutError`` / ``JarvisUnavailableError``
        / ``JarvisProtocolError``。调用方（dispatcher）负责把异常翻译成
        「不回消息」或「回一句人话」。
        """
        payload = {
            "session_id": session_id,
            "text": text,
            "user_id": str(user_id),
            "platform": platform,
        }
        url = f"{self._config.base_url}/v1/chat"

        attempts = self._config.max_retries + 1
        last_error: JarvisError | None = None

        for attempt in range(attempts):
            try:
                return await self._chat_once(url, payload)
            except JarvisHTTPError as exc:
                # 4xx：请求写错了，重试没有意义，立即上抛
                if not exc.retriable:
                    logger.error(
                        "Jarvis 拒绝请求（不重试）session=%s status=%s body=%s",
                        session_id,
                        exc.status,
                        exc.body[:200],
                    )
                    raise
                last_error = exc
            except (JarvisTimeoutError, JarvisUnavailableError) as exc:
                last_error = exc
            except JarvisProtocolError:
                # 响应格式不对：再发一次大概率还是不对
                logger.error("Jarvis 响应格式非法，不重试 session=%s", session_id)
                raise

            if attempt < attempts - 1:
                delay = self._config.backoff_for(attempt)
                logger.warning(
                    "Jarvis 调用失败（第 %d/%d 次），%.1fs 后重试: %s",
                    attempt + 1,
                    attempts - 1,
                    delay,
                    last_error,
                )
                await asyncio.sleep(delay)

        assert last_error is not None  # 循环必然赋过值
        logger.error(
            "Jarvis 调用最终失败 session=%s retries=%d err=%s",
            session_id,
            self._config.max_retries,
            last_error,
        )
        raise last_error

    # -- 内部 -------------------------------------------------------------- #

    async def _chat_once(
        self, url: str, payload: Mapping[str, Any]
    ) -> ChatResult:
        session = self._get_session()
        try:
            async with session.post(url, json=payload) as resp:
                body = await resp.text()
                if resp.status >= 400:
                    raise JarvisHTTPError(
                        resp.status,
                        body,
                        # 5xx 可重试；4xx 不可
                        retriable=resp.status >= 500,
                    )
                parsed = _parse_json(body, url)
                return ChatResult.from_payload(parsed)
        except asyncio.TimeoutError as exc:
            raise JarvisTimeoutError(f"请求超时: {url}") from exc
        except aiohttp.ServerTimeoutError as exc:
            # aiohttp 的 sock_read 超时抛的是它，且它**不**继承
            # asyncio.TimeoutError，必须单独接
            raise JarvisTimeoutError(f"读超时: {url}") from exc
        except aiohttp.ClientError as exc:
            raise JarvisUnavailableError(f"连接失败: {exc}") from exc


def _parse_json(body: str, url: str) -> Mapping[str, Any]:
    import json

    try:
        data = json.loads(body)
    except ValueError as exc:
        raise JarvisProtocolError(
            f"响应不是合法 JSON（{url}）: {body[:200]!r}"
        ) from exc
    if not isinstance(data, Mapping):
        raise JarvisProtocolError(f"响应顶层不是对象（{url}）: {type(data).__name__}")
    return data
