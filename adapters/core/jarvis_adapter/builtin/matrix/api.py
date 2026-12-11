"""Matrix Client-Server API 封装（只包本插件用到的三个端点）。

为什么只包三个端点
------------------
Matrix 的 CS API 有上百个端点（``/_matrix/client/v3/*``），本插件只需要：

1. ``GET  /_matrix/client/v3/sync`` —— 收事件（长轮询）。
2. ``PUT  /rooms/{roomId}/send/m.room.message/{txnId}`` —— 发消息。
   **注意这个端点不带 ``/_matrix/client/v3`` 前缀**，见下面的路径说明。
3. ``POST /_matrix/client/v3/login`` —— 首次部署时用账号密码换 access_token。

其余（拉历史、上传媒体、改房间名、同步已读回执）全都不需要。包一层薄壳的
好处是 **``since`` 与 ``txnId`` 这两件最容易写错的事只写一遍**，而且可以脱离
``adapter`` 单独测。

路径前缀的坑
------------
Matrix 的规范里，发消息端点的完整路径是::

    PUT /_matrix/client/v3/rooms/{roomId}/send/{eventType}/{txnId}

**带** ``/_matrix/client/v3``。但很多老文档、以及 synapse 的某些错误信息里
会写成 ``/rooms/{roomId}/send/...``（那是 r0 时代省略前缀的简写）。
本实现统一走带前缀的规范路径；``api_base`` 里**不要**再写一遍 ``/_matrix``，
否则会拼成 ``.../_matrix/client/v3/_matrix/client/v3/sync`` 然后 404。

认证
----
``Authorization: Bearer <access_token>``。这是唯一的方式——Matrix 没有
``Bot `` 前缀（那是 Discord 的），也没有 query 参数传 token 的官方写法
（虽然 ``?access_token=`` 在 synapse 上能用，但那会把 token 写进访问日志，
不该用）。

房间 id 必须 URL-encode
-----------------------
房间 id 形如 ``!abc123:matrix.org``，里面有 ``!`` 和 ``:``。
``:`` 在路径段里是合法的（RFC 3986 允许），但 ``!`` 是保留字符，而且
不同服务端/反向代理对它的处理不一致（有的直接 400，有的把 ``!`` 之后
当成 fragment 截断）。**统一 encode 成 ``%21abc123%3Amatrix.org``** 最稳，
synapse、dendrite、conduit 都接受。这也是官方 SDK 的做法。

txnId 为什么必须唯一
--------------------
Matrix 的发送是**幂等**的：同一个 ``(roomId, txnId)`` 重复 PUT，服务端
只会真正发送一次，后续请求返回**同一个 event_id**。这是客户端在网络超时后
安全重试的基础。反过来说，如果两条不同的消息用了同一个 txnId，第二条会被
服务端当成「重试」直接吞掉——用户看到的是「模型少回了一段」。

所以 txnId 必须是**进程内单调递增 + 前缀**的形式：单进程内保证不重复，
前缀让排障时能从服务端日志里认出是谁发的。用 uuid 也行，但计数器在日志里
更容易看出「这是第几条」。
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Mapping
from urllib.parse import quote

import aiohttp
import yarl

logger = logging.getLogger(__name__)

#: Matrix CS API 的路径前缀。``homeserver`` 里不要再写 ``/_matrix``。
CLIENT_API_PREFIX = "/_matrix/client/v3"

#: 单次 REST 调用的默认超时（秒）。
#:
#: **不能套在 /sync 上**：``/sync`` 会挂起 ``timeout`` 毫秒才返回，
#: 用 10 秒的 total timeout 去等 30 秒的长轮询必然每次都超时。
#: 见 :data:`SYNC_TIMEOUT_MARGIN`。
DEFAULT_TIMEOUT = 10.0

#: ``/sync`` 的 total timeout 在 ``timeout`` 参数之上额外加的余量（秒）。
#:
#: 为什么要加：服务端会在 ``timeout`` 到点时返回，但「到点」到「响应真正
#: 写到 socket」之间还有排队、序列化、网络往返的时间。不留余量的话，
#: 每 30 秒就有一次客户端先超时、服务端随后返回一个没人读的响应——
#: 日志里全是假的 TimeoutError，而真正的故障会被淹掉。
SYNC_TIMEOUT_MARGIN = 15.0

#: 429 最多重试几次。Matrix 的 ``retry_after_ms`` 通常是几百毫秒到几秒，
#: 3 次足够覆盖「刚好和别的实例撞在同一个限流窗口」。
MAX_RATE_LIMIT_RETRIES = 3

#: 429 但响应里没有 ``retry_after_ms`` 时的兜底等待（秒）。
DEFAULT_RETRY_AFTER = 1.0


class MatrixAPIError(RuntimeError):
    """REST 调用失败（非 429 的 4xx/5xx）。

    ``status`` / ``errcode`` / ``body`` 都保留：Matrix 的错误体是
    ``{"errcode": "M_FORBIDDEN", "error": "..."}``，``errcode`` 比状态码
    更能说明问题（同样是 403，``M_FORBIDDEN`` 与 ``M_UNKNOWN_TOKEN``
    的处理动作完全不同）。
    """

    def __init__(
        self,
        status: int,
        body: str,
        *,
        errcode: str = "",
        what: str = "",
    ) -> None:
        self.status = status
        self.body = body
        self.errcode = errcode
        self.what = what
        prefix = f"{what}: " if what else ""
        code = f" {errcode}" if errcode else ""
        super().__init__(f"{prefix}Matrix API 返回 {status}{code}: {body[:300]}")


class MatrixAuthError(MatrixAPIError):
    """401 / ``M_UNKNOWN_TOKEN``：access_token 无效、过期或已被登出。"""


class MatrixForbiddenError(MatrixAPIError):
    """403 / ``M_FORBIDDEN``：token 有效，但没有这个房间/动作的权限。

    最常见的两种原因：机器人不在房间里（被踢了）、房间的 power_levels
    不允许它发消息。
    """


class TxnIdGenerator:
    """单调递增的事务 ID 生成器。

    格式 ``<prefix><毫秒时间戳>-<序号>``，例如 ``jarvis-1796464800123-7``。

    为什么不用纯 uuid：排障时看服务端日志，``jarvis-1796464800123-7``
    一眼能看出「谁发的、什么时候、第几条」，uuid 什么都看不出来。

    为什么还要带时间戳：进程重启后序号会从 0 重来。时间戳让「重启前后」
    的 txnId 也不会撞——Matrix 的幂等窗口按 ``(roomId, txnId)`` 算，
    如果重启后立刻用 ``jarvis-0`` 发一条，恰好与上次会话的第一条撞上，
    这条消息会被服务端当成重试**静默吞掉**。

    线程/协程安全性：``asyncio`` 单线程模型下自增不会被打断，不需要锁。
    """

    def __init__(self, prefix: str = "jarvis") -> None:
        self._prefix = prefix or "jarvis"
        self._counter = 0

    def next(self) -> str:
        self._counter += 1
        return f"{self._prefix}-{int(time.time() * 1000)}-{self._counter}"

    @property
    def issued(self) -> int:
        """已经发出多少个（测试与日志用）。"""
        return self._counter


def encode_path_segment(value: str) -> str:
    """把任意 id 编码成一个安全的 URL **路径段**。

    用 ``quote(..., safe="")`` 而不是默认的 ``quote``：默认 safe 是 ``/``，
    而房间 id / event id 里理论上不含 ``/``，但一旦含了就会把路径拆成两段，
    请求打到不存在的端点上。这里把 ``/`` 也编码掉，宁可多转义一个字符。

    注意 **不能** 用 ``quote_plus``：那会把空格变成 ``+``，而路径段里
    ``+`` 是字面量 ``+``，不是空格。
    """
    return quote(str(value), safe="")


def room_send_path(room_id: str, txn_id: str, event_type: str = "m.room.message") -> str:
    """拼出发消息的路径（含编码）。

    单独成函数是为了让测试能直接断言「房间 id 到底被编码成什么样」，
    而不必起一个 HTTP 服务。
    """
    return (
        f"{CLIENT_API_PREFIX}/rooms/{encode_path_segment(room_id)}"
        f"/send/{encode_path_segment(event_type)}/{encode_path_segment(txn_id)}"
    )


class MatrixAPI:
    """Matrix Client-Server API 客户端。

    生命周期：``start()`` 建 session，``close()`` 关掉。也可以由外部传一个
    共享的 ``aiohttp.ClientSession``（测试里就是这么做的）。
    """

    def __init__(
        self,
        access_token: str,
        *,
        homeserver: str = "https://matrix.org",
        timeout: float = DEFAULT_TIMEOUT,
        session: aiohttp.ClientSession | None = None,
        txn_ids: TxnIdGenerator | None = None,
    ) -> None:
        if not access_token or not access_token.strip():
            raise ValueError("Matrix access_token 不能为空")
        if not homeserver or not homeserver.strip():
            raise ValueError("Matrix homeserver 不能为空")
        self._token = access_token.strip()
        self._homeserver = homeserver.strip().rstrip("/")
        self._timeout = timeout
        #: 外部传进来的 session 归外部管，``close()`` 不关它。
        self._own_session = session is None
        self._session: aiohttp.ClientSession | None = session
        self._txn = txn_ids or TxnIdGenerator()

    # -- 生命周期 ---------------------------------------------------------- #

    @property
    def session(self) -> aiohttp.ClientSession:
        if self._session is None:
            raise RuntimeError("MatrixAPI 未启动：请先 await api.start()")
        return self._session

    @property
    def homeserver(self) -> str:
        return self._homeserver

    async def start(self) -> None:
        """建 HTTP session。重复调用幂等。"""
        if self._session is not None:
            return
        timeout = aiohttp.ClientTimeout(total=self._timeout)
        # **必须带 trust_env** —— aiohttp 的 ClientSession 默认不读 HTTP_PROXY。
        # 在必须走代理才能出网的环境里（国内访问 matrix.org），默认行为只会
        # 得到语焉不详的 TimeoutError，而 matrix.org 根本连不上。
        self._session = aiohttp.ClientSession(timeout=timeout, trust_env=True)
        self._own_session = True

    async def close(self) -> None:
        """关掉自己建的 session。幂等；外部传入的 session 不动。"""
        session = self._session
        owned = self._own_session
        self._session = None
        self._own_session = False
        if session is not None and owned and not session.closed:
            await session.close()

    # -- 内部 -------------------------------------------------------------- #

    @property
    def headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            # 明确写出 client 名字：synapse 的 admin 面板与速率限制策略会读它，
            # 出问题时运维能一眼认出流量来自谁。
            "User-Agent": "jarvis-adapter-matrix/1.0.0",
        }

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
        what: str = "",
        timeout: float | None = None,
    ) -> Any:
        """发一次请求，处理 429 重试与非 2xx 错误。

        ``path`` 以 ``/`` 开头，拼在 ``homeserver`` 后面。
        ``timeout`` 只对本次请求生效（``/sync`` 用更长的值）。

        为什么用 ``yarl.URL(..., encoded=True)``
        ----------------------------------------
        ``aiohttp`` 在把 str 转成 URL 时会经过 ``yarl``，而 ``yarl`` 认为
        ``!`` 和 ``:`` 在路径段里是**允许字符**，于是会把我们精心编码的
        ``%21abc%3Amatrix.org`` 还原成 ``!abc:matrix.org`` 再发出去。
        一旦明文发出，路径里就出现了 ``!``，某些反向代理/网关会把它之后
        当成 fragment 截断（请求打到 ``/rooms/`` 然后 404）。

        ``encoded=True`` 告诉 yarl「这个串已经是编码好的，别再动它」，
        请求行里就会原样出现 ``%21``。代价是**所有**编码责任都在我们这边
        （见 :func:`encode_path_segment`），所以这里只拼我们自己生成、
        或已校验过的片段。
        """
        url_text = f"{self._homeserver}{path}"
        url = yarl.URL(url_text, encoded=True)
        if params:
            # update_query 会对 key/value 做正确的百分号编码，
            # 并且不会动已经 encoded 的路径部分（实测 aiohttp 3.14 / yarl 1.x）。
            url = url.update_query(params)
        attempt = 0
        while True:
            try:
                request_timeout = (
                    aiohttp.ClientTimeout(total=timeout) if timeout is not None else None
                )
                async with self.session.request(
                    method,
                    url,
                    headers=self.headers,
                    json=json_body,
                    params=params,
                    timeout=request_timeout,
                ) as resp:
                    if resp.status == 429:
                        payload = await self._read_json(resp)
                        retry_after = self._retry_after(payload, resp)
                        attempt += 1
                        if attempt > MAX_RATE_LIMIT_RETRIES:
                            raise MatrixAPIError(
                                429,
                                f"限流重试 {MAX_RATE_LIMIT_RETRIES} 次仍被拒",
                                what=what,
                            )
                        logger.warning(
                            "Matrix 限流 %s %s，%.2fs 后重试（第 %d 次）",
                            method,
                            path,
                            retry_after,
                            attempt,
                        )
                        await asyncio.sleep(retry_after)
                        continue

                    if resp.status == 401:
                        text = await self._read_text(resp)
                        raise MatrixAuthError(
                            401, text, errcode=_errcode_of(text), what=what or "鉴权"
                        )
                    if resp.status == 403:
                        text = await self._read_text(resp)
                        raise MatrixForbiddenError(
                            403, text, errcode=_errcode_of(text), what=what or "权限"
                        )
                    if resp.status >= 400:
                        text = await self._read_text(resp)
                        raise MatrixAPIError(
                            resp.status, text, errcode=_errcode_of(text), what=what
                        )
                    return await self._read_json(resp)
            except aiohttp.ClientError as exc:
                # 网络层错误（DNS / 连接重置 / TLS）。429 的重试逻辑不覆盖这里：
                # 那是「服务端让我慢点」，这是「根本没到服务端」。
                raise MatrixAPIError(
                    0, f"{type(exc).__name__}: {exc}", what=what or "网络"
                ) from exc
            except asyncio.TimeoutError as exc:
                # aiohttp 的超时在部分版本里不包成 ClientError。
                # 单独翻译，否则调用方看到的是一个裸 TimeoutError，看不出
                # 是哪个端点超时。
                raise MatrixAPIError(
                    0, f"请求超时: {type(exc).__name__}", what=what or "网络"
                ) from exc

    @staticmethod
    async def _read_text(resp: aiohttp.ClientResponse) -> str:
        try:
            return await resp.text()
        except Exception:  # pragma: no cover - 极少数编码问题
            return "<无法读取响应体>"

    @staticmethod
    async def _read_json(resp: aiohttp.ClientResponse) -> Any:
        """读 JSON，读不出来就回空 dict。"""
        import json

        text = await MatrixAPI._read_text(resp)
        if not text.strip():
            return {}
        try:
            return json.loads(text)
        except ValueError:
            return {"raw": text}

    @staticmethod
    def _retry_after(payload: Any, resp: aiohttp.ClientResponse) -> float:
        """从 429 响应里取等待秒数。

        Matrix 用的是 ``retry_after_ms``（**毫秒**，注意单位与 Discord 不同）。
        顺序：

        1. JSON 体里的 ``retry_after_ms``（毫秒）
        2. ``Retry-After`` header（HTTP 标准的**秒**）
        3. 兜底 1 秒

        取到负数或非数字一律走兜底：睡负数等于忙等。
        """
        if isinstance(payload, Mapping):
            ms = payload.get("retry_after_ms")
            seconds = _as_seconds(ms, unit_ms=True)
            if seconds is not None:
                return seconds
        raw = resp.headers.get("Retry-After")
        seconds = _as_seconds(raw, unit_ms=False)
        if seconds is not None:
            return seconds
        return DEFAULT_RETRY_AFTER

    # -- 公开 API ---------------------------------------------------------- #

    async def whoami(self) -> dict[str, Any]:
        """``GET /account/whoami`` → 自己的 user_id / device_id。

        启动时用它拿 ``self_user_id``：没有它就没法挡掉自己发的消息，
        机器人会对自己刚才的回复再回一轮。
        """
        payload = await self._request(
            "GET", f"{CLIENT_API_PREFIX}/account/whoami", what="获取自身身份"
        )
        if not isinstance(payload, Mapping):
            raise MatrixAPIError(0, f"whoami 返回非对象: {payload!r}")
        return dict(payload)

    async def login(
        self,
        user: str,
        password: str,
        *,
        device_name: str = "jarvis-adapter",
    ) -> dict[str, Any]:
        """``POST /login`` → ``{"access_token": ..., "user_id": ..., "device_id": ...}``。

        只在没配 ``access_token`` 时用。**这里用的是 m.login.password 流程**，
        不带 ``refresh_token``：长期运行的服务要的是不过期的 token，
        而 refresh token 需要自己维护刷新循环，第一版不做（见 README）。

        注意：``login`` 之前 ``self._token`` 可能是个占位值——这个请求本身
        **不需要** Authorization header（Matrix 的登录端点是匿名的）。
        但本类的构造函数强制要 token，所以调用方要传一个非空占位串。
        这是刻意的取舍：让「有没有 token」这件事在构造期就被检查，
        而不是等到发消息时才发现。
        """
        body = {
            "type": "m.login.password",
            "identifier": {"type": "m.id.user", "user": user},
            "password": password,
            "initial_device_display_name": device_name,
        }
        payload = await self._request(
            "POST", f"{CLIENT_API_PREFIX}/login", json_body=body, what="登录"
        )
        if not isinstance(payload, Mapping):
            raise MatrixAPIError(0, f"login 返回非对象: {payload!r}")
        token = payload.get("access_token")
        if not isinstance(token, str) or not token.strip():
            raise MatrixAPIError(0, f"login 没有返回 access_token: {payload!r}")
        # 登录成功后换成真 token，后续请求自动用它。
        self._token = token.strip()
        return dict(payload)

    async def sync(
        self,
        since: str = "",
        *,
        timeout_ms: int = 30000,
        filter_id: str = "",
        full_state: bool = False,
    ) -> dict[str, Any]:
        """``GET /sync`` —— **长轮询**收事件。

        参数
        ----
        since:
            上次响应里的 ``next_batch``。**空串表示「第一次同步」**，
            此时服务端会返回当前状态的完整快照（包括历史消息），
            调用方应当只取 ``next_batch`` 而不处理事件。见 adapter 的说明。
        timeout_ms:
            服务端挂起时长（毫秒）。0 表示「立即返回」（轮询模式）。
        filter_id:
            服务端 filter id。本插件不用（默认 filter 已经够）。
        full_state:
            是否要完整状态。只有首次同步可能需要，本插件不用。

        返回
        ----
        原始 JSON dict（含 ``next_batch`` / ``rooms`` / ``account_data``）。

        为什么 ``timeout`` 是**毫秒**而 HTTP 超时是**秒**：Matrix 规范里
        ``timeout`` 参数的单位是毫秒（``timeout=30000`` = 挂 30 秒）。
        把两者搞混是这一层最常见的 bug——写 ``timeout=30`` 会让服务端
        立刻返回（30 毫秒），客户端进入忙轮询，把 CPU 和速率限制都打满。
        """
        params: dict[str, Any] = {"timeout": max(0, int(timeout_ms))}
        if since:
            params["since"] = since
        if filter_id:
            params["filter"] = filter_id
        if full_state:
            params["full_state"] = "true"

        # HTTP 超时必须比服务端挂起时长更长，否则每次长轮询都会「客户端先超时」。
        http_timeout = self._timeout + max(0.0, timeout_ms / 1000.0) + SYNC_TIMEOUT_MARGIN
        payload = await self._request(
            "GET",
            f"{CLIENT_API_PREFIX}/sync",
            params=params,
            what="同步",
            timeout=http_timeout,
        )
        if not isinstance(payload, Mapping):
            raise MatrixAPIError(0, f"sync 返回非对象: {payload!r}")
        return dict(payload)

    async def send_message(
        self,
        room_id: str,
        text: str,
        *,
        txn_id: str = "",
        reply_to: str = "",
        msgtype: str = "m.text",
    ) -> dict[str, Any]:
        """``PUT /rooms/{roomId}/send/m.room.message/{txnId}``。

        参数
        ----
        room_id:
            目标房间（``!abc:matrix.org``）。内部会 URL-encode。
        text:
            正文。Matrix 单事件没有硬性长度上限（受服务端
            ``max_upload_size`` 与事件大小限制约束，通常远大于框架的
            ``max_reply_chars``），所以正常不会超。
        txn_id:
            事务 ID。**留空时自动生成**——正常路径都该留空，让生成器统一
            发号；只有测试需要固定值时才传。
        reply_to:
            要引用回复的 event_id。Matrix 的引用是「富回复」：content 里要带
            ``m.relates_to.m.in_reply_to``，同时 body 里最好带上被引用消息的
            摘要（fallback），否则不支持富回复的客户端只显示一个孤零零的
            回复。这里生成一个最小 fallback（``> <$event_id>\\n\\n正文``），
            够用且不引入额外一次取历史的请求。
        msgtype:
            默认 ``m.text``。

        返回
        ----
        ``{"event_id": "$..."}``。

        **为什么是 PUT 而不是 POST**：Matrix 的发消息端点是 PUT（幂等语义），
        用 POST 会 405。这是接 Matrix 时第二个最容易踩的坑（第一个是 since）。
        """
        if not room_id:
            raise ValueError("room_id 不能为空")
        if not isinstance(text, str):
            raise ValueError(f"text 必须是字符串，收到 {type(text).__name__}")

        txn = txn_id or self._txn.next()
        content: dict[str, Any] = {"msgtype": msgtype, "body": text}
        if reply_to:
            content["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_to}}
            # fallback：不支持富回复的客户端会直接显示 body。
            # 只放 event_id 不放原文——原文要多一次 GET /rooms/{id}/event/{eid}，
            # 为了一条回复多一次往返不值得（而且被回复的消息可能已删除）。
            content["body"] = f"> <{reply_to}>\n\n{text}"

        payload = await self._request(
            "PUT",
            room_send_path(room_id, txn, "m.room.message"),
            json_body=content,
            what="发送消息",
        )
        return payload if isinstance(payload, Mapping) else {"raw": payload}


def _errcode_of(text: str) -> str:
    """从错误响应体里抠出 ``errcode``（拿不到返回空串）。

    单独一个小函数而不是在 ``_request`` 里内联：解析失败绝不能让
    「报错」这件事本身再抛一个错。
    """
    import json

    if not text or not text.strip():
        return ""
    try:
        payload = json.loads(text)
    except ValueError:
        return ""
    if not isinstance(payload, Mapping):
        return ""
    code = payload.get("errcode")
    return code if isinstance(code, str) else ""


def _as_seconds(value: Any, *, unit_ms: bool) -> float | None:
    """把 retry 值转成非负浮点秒；不可用返回 ``None``。

    ``unit_ms=True`` 表示入参是毫秒（Matrix 的 ``retry_after_ms``）。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        raw = float(value)
    elif isinstance(value, str):
        try:
            raw = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    if raw < 0 or raw != raw:  # 负数 / NaN
        return None
    return raw / 1000.0 if unit_ms else raw


__all__ = [
    "CLIENT_API_PREFIX",
    "DEFAULT_RETRY_AFTER",
    "DEFAULT_TIMEOUT",
    "MAX_RATE_LIMIT_RETRIES",
    "SYNC_TIMEOUT_MARGIN",
    "MatrixAPI",
    "MatrixAPIError",
    "MatrixAuthError",
    "MatrixForbiddenError",
    "TxnIdGenerator",
    "encode_path_segment",
    "room_send_path",
]
