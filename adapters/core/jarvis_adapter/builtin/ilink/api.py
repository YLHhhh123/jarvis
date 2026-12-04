"""iLink Bot API 的 HTTP 客户端。

只包协议层
----------
- 鉴权头怎么拼（``AuthorizationType`` / ``Authorization`` / ``X-WECHAT-UIN``）
- 四个端点：``getupdates`` / ``sendmessage`` / ``getuploadurl`` / 两个 notify
- CDN 的上传（AES-128-ECB 加密后 POST）与下载（GET + 解密）
- ``ret`` / ``errcode`` 的业务错误翻译

**不管的事**：长轮询循环（``adapter.py``）、扫码登录（``login.py``）、
消息语义（``convert.py``）、加解密算法（``crypto.py``）。分开之后
「发送失败」和「解密失败」在测试里能各自定位。

请求头（逐条对齐 AstrBot ``_build_base_headers``）
--------------------------------------------------
::

    Content-Type:       application/json
    AuthorizationType:  ilink_bot_token        ← 固定串，非标准头
    X-WECHAT-UIN:       base64(str(uint32 随机)) ← 每次请求重新生成
    Authorization:      Bearer <token>          ← 仅鉴权接口

关于 ``X-WECHAT-UIN``：它长得像微信网页版的设备指纹，实际在 iLink 里是
**纯随机数**（AstrBot 用 ``random.getrandbits(32)``，官方 Node 客户端用
``crypto.randomBytes(4).readUInt32BE(0)``）。服务端不可能拿它做设备绑定，
所以这里照抄「每请求随机」，不做持久化。

关于 ``iLink-App-Id`` / ``iLink-App-ClientVersion``
--------------------------------------------------
官方 Node 客户端会带这两个头（``bot`` + 版本号编码），**AstrBot 不带**，
生产环境跑得好好的。研究文档 §5.3 指出服务端会对 ``channel_version``
做版本门禁（不认识的版本记 ``0.0.0``、太高的按不支持处理），所以这里
**默认不带**，只在配置里显式填了才发——避免用户随手填一个版本号把
自己送进「不支持」桶里。二维码状态轮询单独带
``iLink-App-ClientVersion: 1``，这是 AstrBot 实测有效的做法。

错误分层
--------
::

    HTTP 4xx/5xx        → ILinkHTTPError（带状态码与响应体前 200 字）
    401 / 403           → ILinkAuthError（≠ 业务码 -14，是 token 根本不被认）
    ret 或 errcode = -14 → ILinkTokenStale（token 过期，只能重新扫码）
    其它 ret/errcode ≠ 0 → ILinkAPIError（带 ret/errcode/errmsg）
    网络层失败           → ILinkNetworkError（可由调用方重试）

为什么把 -14 单独一个异常：它是**唯一**需要人工介入的失败（没有 refresh
接口，只能重新扫码）。其它失败重试就好，混在一起会让运维分不清
「网络抖一下」和「号掉线了」。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import random
from typing import Any, Mapping
from urllib.parse import quote

import aiohttp

from jarvis_adapter.errors import AdapterError

from .crypto import (
    MediaCryptoError,
    aes_ecb_decrypt,
    aes_ecb_encrypt,
    decode_media_aes_key,
    encode_key_for_wire,
    padded_size,
)

logger = logging.getLogger(__name__)

#: 默认 API 根地址。登录成功后会被服务端下发的 ``baseurl`` 覆盖。
DEFAULT_BASE_URL = "https://ilinkai.weixin.qq.com"

#: 默认 CDN 根地址。发图/发文件时才用到。
DEFAULT_CDN_BASE_URL = "https://novac2c.cdn.weixin.qq.com/c2c"

#: 固定应用 ID（官方 Node 客户端的 ``ilink_appid``）。仅在选择发送时使用。
DEFAULT_APP_ID = "bot"

#: 二维码 bot 类型。硬编码常量，官方文档与 AstrBot 都是 ``3``。
DEFAULT_BOT_TYPE = "3"

#: 服务端建议的默认长轮询时长（毫秒）。响应里的 ``longpolling_timeout_ms`` 优先。
DEFAULT_LONGPOLL_MS = 35_000

#: token 失效的业务码。收到它只能重新扫码，没有 refresh 接口。
STALE_TOKEN_ERRCODE = -14

#: 媒体上传类型（``getuploadurl.media_type``）。
MEDIA_TYPE_IMAGE = 1
MEDIA_TYPE_VIDEO = 2
MEDIA_TYPE_FILE = 3
MEDIA_TYPE_VOICE = 4

#: 消息 item 类型（``item_list[].type``）。
ITEM_TEXT = 1
ITEM_IMAGE = 2
ITEM_VOICE = 3
ITEM_FILE = 4
ITEM_VIDEO = 5

#: ``message_type``：1 = 用户发的，2 = bot 发的。
MESSAGE_TYPE_USER = 1
MESSAGE_TYPE_BOT = 2

#: ``message_state``：0 新建、1 生成中、2 完成。
MESSAGE_STATE_FINISH = 2

#: 单次 HTTP 请求的默认超时（秒）。长轮询会单独覆盖。
DEFAULT_TIMEOUT_SECONDS = 20.0

#: CDN 上传/下载的默认超时（秒）。大文件比 API 慢得多。
DEFAULT_MEDIA_TIMEOUT_SECONDS = 120.0


# --------------------------------------------------------------------------- #
# 异常
# --------------------------------------------------------------------------- #


class ILinkAPIError(AdapterError):
    """iLink API 返回了业务错误（``ret`` / ``errcode`` 非 0）。"""

    def __init__(
        self,
        message: str,
        *,
        ret: int | None = None,
        errcode: int | None = None,
        errmsg: str = "",
        status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.ret = ret
        self.errcode = errcode
        self.errmsg = errmsg
        self.status = status


class ILinkHTTPError(ILinkAPIError):
    """HTTP 状态非 2xx。``status`` 一定非空。"""


class ILinkAuthError(ILinkHTTPError):
    """HTTP 401 / 403：token 缺失或不被接受。

    与 :class:`ILinkTokenStale` 的区别：这个是**请求根本没进业务层**
    （头没带对、token 是空串、被网关拒了）；-14 是请求进了业务层，
    但服务端说这个 token 已经过期。
    """


class ILinkTokenStale(ILinkAPIError):
    """业务码 ``-14``：token 失效。**没有 refresh 接口，只能重新扫码。**"""


class ILinkNetworkError(AdapterError):
    """网络层失败：连不上、超时、连接被掐。调用方可以重试。"""


class ILinkProtocolError(ILinkAPIError):
    """HTTP 200 但响应体不是 JSON 对象。"""


def _uint32_b64() -> str:
    """``X-WECHAT-UIN``：随机 uint32 → 十进制字符串 → base64。每请求重新生成。"""
    n = random.getrandbits(32)
    return base64.b64encode(str(n).encode("utf-8")).decode("ascii")


def _mask(secret: str) -> str:
    """日志里给 token 打码。保留头 4 位便于人工核对。"""
    if not secret:
        return "(空)"
    if len(secret) <= 8:
        return "***"
    return f"{secret[:4]}***"


class ILinkAPI:
    """iLink HTTP 客户端。

    参数
    ----
    token:
        ``Authorization: Bearer <token>`` 里的那段。扫码登录后由服务端下发。
        空串表示「还没登录」——此时只能调扫码相关接口（那些不需要 token）。
    base_url:
        API 根地址。**登录成功后必须用服务端下发的 ``baseurl`` 覆盖它。**
    cdn_base_url:
        CDN 根地址，发媒体才用。
    session:
        外部传入的 ``aiohttp.ClientSession``（测试传 mock）。框架不共享
        session，插件自己建；谁建谁关。
    app_id / client_version:
        可选的 ``iLink-App-Id`` / ``iLink-App-ClientVersion``。默认都不发
        （见模块注释：AstrBot 不发也能跑，且乱填版本号会触发服务端版本门禁）。
    """

    def __init__(
        self,
        *,
        token: str = "",
        base_url: str = DEFAULT_BASE_URL,
        cdn_base_url: str = DEFAULT_CDN_BASE_URL,
        session: aiohttp.ClientSession | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        media_timeout_seconds: float = DEFAULT_MEDIA_TIMEOUT_SECONDS,
        app_id: str = "",
        client_version: str = "",
    ) -> None:
        self.token = token or ""
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.cdn_base_url = (cdn_base_url or DEFAULT_CDN_BASE_URL).rstrip("/")
        self._session = session
        self._owns_session = session is None
        self._timeout_seconds = float(timeout_seconds)
        self._media_timeout_seconds = float(media_timeout_seconds)
        self._app_id = app_id or ""
        self._client_version = client_version or ""

    # ------------------------------------------------------------------ #
    # session 生命周期
    # ------------------------------------------------------------------ #

    @property
    def session(self) -> aiohttp.ClientSession:
        """懒建 session。测试可以提前塞一个 mock 进来。"""
        if self._session is None or self._session.closed:
            # **必须带 trust_env** —— aiohttp 的 ClientSession 默认不读 HTTP_PROXY。
            # 在必须走代理才能出网的环境里（WSL 走宿主代理、企业内网），
            # 默认行为只会得到语焉不详的 TimeoutError。
            self._session = aiohttp.ClientSession(trust_env=True)
            self._owns_session = True
        return self._session

    async def close(self) -> None:
        """关掉自己建的 session。外部传进来的不动（谁建谁关）。"""
        if (
            self._session is not None
            and not self._session.closed
            and self._owns_session
        ):
            await self._session.close()
        self._session = None
        self._owns_session = False

    # ------------------------------------------------------------------ #
    # 请求头
    # ------------------------------------------------------------------ #

    def build_headers(self, *, token_required: bool = False) -> dict[str, str]:
        """拼一整套请求头。

        ``token_required=False``（取二维码）时只带 JSON + 识别头，
        **不带** ``Authorization``——AstrBot 的 ``_start_login_session``
        就是走 ``GET`` + 无 token，实测可用。

        ``X-WECHAT-UIN`` **每个请求**都重新生成，这是刻意的（见模块注释）。
        """
        headers = {
            "Content-Type": "application/json",
            "AuthorizationType": "ilink_bot_token",
            "X-WECHAT-UIN": _uint32_b64(),
        }
        if self._app_id:
            headers["iLink-App-Id"] = self._app_id
        if self._client_version:
            headers["iLink-App-ClientVersion"] = self._client_version
        if token_required:
            if not self.token:
                raise ILinkAuthError(
                    "尚未登录：token 为空，无法调用鉴权接口。"
                    "请先完成扫码登录（login_mode=qrcode）或填 bot_token"
                )
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def base_info(self) -> dict[str, str]:
        """``base_info``：每个带鉴权的 POST 都要带。

        ``channel_version`` 会被服务端**解析并比较**（研究文档 §5.3）。
        AstrBot 直接填 ``"astrbot"``——不是三段数字，服务端会把它记成
        ``0.0.0``（按不支持处理）。这是我们与 AstrBot 的一处**有意差异**：
        这里填合法三段式 ``"3.0.1"``，避免被归进「不支持」桶。
        ``bot_agent`` 官方明说只用于观测归因，不参与鉴权或路由——
        所以老实写自己的名字，不伪装成 OpenClaw。
        """
        return {
            "channel_version": "3.0.1",
            "bot_agent": "Jarvis/0.1.0",
        }

    def _url(self, endpoint: str) -> str:
        return f"{self.base_url}/{endpoint.lstrip('/')}"

    # ------------------------------------------------------------------ #
    # 底层请求
    # ------------------------------------------------------------------ #

    async def _request_json(
        self,
        method: str,
        endpoint: str,
        *,
        params: Mapping[str, Any] | None = None,
        payload: Mapping[str, Any] | None = None,
        token_required: bool = False,
        timeout_seconds: float | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """发一次请求，返回解析后的 JSON 对象。

        错误映射见模块注释。这里**不重试**：重试策略属于调用方
        （长轮询有退避、发送由框架重试一次），在底层偷加重试会让
        「服务端到底被打了多少次」变得不可控。
        """
        headers = self.build_headers(token_required=token_required)
        if extra_headers:
            headers.update(extra_headers)

        timeout = aiohttp.ClientTimeout(
            total=(
                timeout_seconds
                if timeout_seconds is not None
                else self._timeout_seconds
            )
        )
        url = self._url(endpoint)

        status = 0
        text = ""
        try:
            async with self.session.request(
                method,
                url,
                params=dict(params) if params else None,
                json=dict(payload) if payload is not None else None,
                headers=headers,
                timeout=timeout,
            ) as resp:
                # 状态码与 body 必须在 ``async with`` 内部取出来：退出上下文时
                # 响应对象会被释放，之后读属于未定义行为。
                status = resp.status
                text = await resp.text()
        except aiohttp.ClientError as exc:
            raise ILinkNetworkError(
                f"请求 iLink 失败（网络层）: {method} {endpoint}: {exc}"
            ) from exc
        except TimeoutError as exc:
            # aiohttp 的超时在 3.9+ 是 asyncio.TimeoutError（== TimeoutError）
            raise ILinkNetworkError(
                f"请求 iLink 超时（{timeout.total}s）: {method} {endpoint}"
            ) from exc

        if status in (401, 403):
            raise ILinkAuthError(
                f"iLink 拒绝鉴权（HTTP {status}）: {method} {endpoint}；"
                f"token={_mask(self.token)}。"
                f"若 token 刚过期，请重新扫码登录",
                status=status,
            )
        if status < 200 or status >= 300:
            raise ILinkHTTPError(
                f"iLink 返回 HTTP {status}: {method} {endpoint}: {text[:200]}",
                status=status,
            )

        if not text.strip():
            # 空 body 视为空对象：AstrBot 的 ``request_json`` 同样把空串当 ``{}``。
            return {}
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise ILinkProtocolError(
                f"iLink 返回的不是 JSON: {method} {endpoint}: {text[:200]}",
                status=status,
            ) from exc
        if not isinstance(data, dict):
            raise ILinkProtocolError(
                f"iLink 返回的 JSON 不是对象（{type(data).__name__}）: "
                f"{method} {endpoint}: {text[:200]}",
                status=status,
            )
        return data

    @staticmethod
    def check_payload(data: Mapping[str, Any], where: str) -> None:
        """把 ``ret`` / ``errcode`` 非 0 翻成异常。

        官方文档 §返回值：「使用 ``ret`` 的响应以 ``ret: 0`` 表示成功」，
        但**并非每个接口都有这两个字段**——所以缺字段按 0 处理。
        ``ret`` 与 ``errcode`` **任一**为 -14 都算 token 失效（AstrBot
        ``_is_successful_api_payload`` 也是两者都看）。
        """
        ret = data.get("ret", 0)
        errcode = data.get("errcode", 0)
        try:
            ret_i = int(ret or 0)
        except (TypeError, ValueError):
            ret_i = 0
        try:
            errcode_i = int(errcode or 0)
        except (TypeError, ValueError):
            errcode_i = 0

        if ret_i == 0 and errcode_i == 0:
            return

        errmsg = str(data.get("errmsg", "") or "")
        if STALE_TOKEN_ERRCODE in (ret_i, errcode_i):
            raise ILinkTokenStale(
                f"{where}: token 已失效（ret={ret_i} errcode={errcode_i} "
                f"errmsg={errmsg!r}）。iLink 没有 refresh 接口，"
                f"只能重新扫码登录",
                ret=ret_i,
                errcode=errcode_i,
                errmsg=errmsg,
            )
        raise ILinkAPIError(
            f"{where} 失败: ret={ret_i} errcode={errcode_i} errmsg={errmsg!r}",
            ret=ret_i,
            errcode=errcode_i,
            errmsg=errmsg,
        )

    # ------------------------------------------------------------------ #
    # 收消息
    # ------------------------------------------------------------------ #

    async def get_updates(
        self,
        cursor: str = "",
        *,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """``POST /ilink/bot/getupdates``：长轮询收消息。

        返回原始 dict（含 ``msgs`` / ``get_updates_buf`` /
        ``longpolling_timeout_ms``）。**游标由调用方持久化**——这里不碰磁盘，
        保持纯网络层。

        超时**不**在这里翻译成空响应：调用方（长轮询循环）知道「超时 = 正常
        空轮」这件事，而 ``send`` 路径需要把超时当失败。所以这里照常抛
        :class:`ILinkNetworkError`，由循环自己 ``except``。
        """
        payload = {
            "get_updates_buf": cursor,
            "base_info": self.base_info(),
        }
        longpoll = (
            timeout_seconds
            if timeout_seconds is not None
            else DEFAULT_LONGPOLL_MS / 1000 + 10
        )
        data = await self._request_json(
            "POST",
            "ilink/bot/getupdates",
            payload=payload,
            token_required=True,
            timeout_seconds=longpoll,
        )
        self.check_payload(data, "getupdates")
        return data

    # ------------------------------------------------------------------ #
    # 发消息
    # ------------------------------------------------------------------ #

    async def send_message(
        self,
        to_user_id: str,
        item_list: list[dict[str, Any]],
        *,
        context_token: str = "",
        client_id: str = "",
    ) -> dict[str, Any]:
        """``POST /ilink/bot/sendmessage``：发一条消息。

        参数
        ----
        to_user_id:
            对方的 ``xxx@im.wechat``（入站消息的 ``from_user_id`` 原样带回）。
        item_list:
            ``item_list`` **只放一个元素**。AstrBot 注释写得很直白：
            "Each item is sent as its own request so that item_list always
            has exactly one entry." 文本 + 图片要发就发两个请求。
        context_token:
            **必带**。每条入站消息一个，回复时必须原样带回，否则服务端
            不知道你在回哪条会话。缺了不报错但服务端可能不认（官方文档
            原话："这不能证明服务端一定接受该请求"）。
        client_id:
            客户端自己生成的 id。空则自动生成 ``Jarvis:<ms>-<8hex>``。
        """
        if not to_user_id:
            raise ILinkAPIError("sendmessage 的 to_user_id 为空")
        if not item_list:
            raise ILinkAPIError("sendmessage 的 item_list 为空（服务端不接受空消息）")

        if not client_id:
            client_id = f"Jarvis:{int(_now_ms())}-{os.urandom(4).hex()}"

        msg: dict[str, Any] = {
            "from_user_id": "",  # 官方示例与 AstrBot 都留空
            "to_user_id": to_user_id,
            "client_id": client_id,
            "message_type": MESSAGE_TYPE_BOT,
            "message_state": MESSAGE_STATE_FINISH,
            "item_list": item_list,
        }
        if context_token:
            msg["context_token"] = context_token
        else:
            # 不阻断（AstrBot 只 warn），但必须留痕：这是「对方收不到回复」
            # 的头号原因，日志里没有这一行会排查很久。
            logger.warning(
                "发送消息缺少 context_token（to=%s）：服务端可能不接受这条。"
                "让对方先发一条消息即可刷新 context_token",
                to_user_id,
            )

        payload = {"base_info": self.base_info(), "msg": msg}
        data = await self._request_json(
            "POST",
            "ilink/bot/sendmessage",
            payload=payload,
            token_required=True,
        )
        self.check_payload(data, "sendmessage")
        return data

    async def send_text(
        self,
        to_user_id: str,
        text: str,
        *,
        context_token: str = "",
    ) -> dict[str, Any]:
        """发一条纯文本。``item_list`` 只有一个 text item。"""
        return await self.send_message(
            to_user_id,
            [{"type": ITEM_TEXT, "text_item": {"text": text}}],
            context_token=context_token,
        )

    # ------------------------------------------------------------------ #
    # 媒体：取上传凭证 → 加密上传 → 组装 item
    # ------------------------------------------------------------------ #

    async def get_upload_url(
        self,
        *,
        to_user_id: str,
        raw: bytes,
        media_type: int,
        aes_key_hex: str,
        file_key: str,
    ) -> dict[str, Any]:
        """``POST /ilink/bot/getuploadurl``：拿 CDN 上传凭证。

        ``rawfilemd5`` 是**明文** MD5，``filesize`` 是**填充后**的密文大小
        （``padded_size``）——这两个别弄反，弄反的现象是上传成功但对方打不开。
        ``aeskey`` 是 16 字节密钥的**十六进制**字符串（不是 base64）。
        ``no_need_thumb`` 固定 ``true``：AstrBot 只上传原文件，不做缩略图。
        """
        body = {
            "filekey": file_key,
            "media_type": int(media_type),
            "to_user_id": to_user_id,
            "rawsize": len(raw),
            "rawfilemd5": hashlib.md5(raw).hexdigest(),
            "filesize": padded_size(len(raw)),
            "no_need_thumb": True,
            "aeskey": aes_key_hex,
            "base_info": self.base_info(),
        }
        data = await self._request_json(
            "POST",
            "ilink/bot/getuploadurl",
            payload=body,
            token_required=True,
        )
        # AstrBot 不检查 ret，只要求「有 upload_full_url 或 upload_param」。
        # 这里保持一致，但在都没有时明确报错，避免后面出现「URL 拼不出来」。
        if not (data.get("upload_full_url") or data.get("upload_param")):
            raise ILinkAPIError(
                f"getuploadurl 未返回 upload_full_url 或 upload_param: {data}",
                ret=data.get("ret"),
                errcode=data.get("errcode"),
            )
        return data

    def build_upload_url(self, upload_param: str, file_key: str) -> str:
        """没有 ``upload_full_url`` 时按 CDN 规则拼上传地址。"""
        return (
            f"{self.cdn_base_url}/upload?"
            f"encrypted_query_param={quote(upload_param)}"
            f"&filekey={quote(file_key)}"
        )

    def build_download_url(self, encrypted_query_param: str) -> str:
        """按 CDN 规则拼下载地址。"""
        return (
            f"{self.cdn_base_url}/download?"
            f"encrypted_query_param={quote(encrypted_query_param)}"
        )

    async def upload_media(
        self,
        *,
        upload_full_url: str,
        upload_param: str,
        file_key: str,
        aes_key: bytes,
        raw: bytes,
    ) -> str:
        """加密后 POST 到 CDN，返回下载参数 ``x-encrypted-param``。

        成功判定（对齐 AstrBot ``upload_to_cdn``）：
        HTTP **必须** 200，且响应头 ``x-encrypted-param`` 非空。
        4xx 立即失败；其它失败由调用方决定是否重试。
        """
        url = upload_full_url or self.build_upload_url(upload_param, file_key)
        ciphertext = aes_ecb_encrypt(raw, aes_key)

        timeout = aiohttp.ClientTimeout(total=self._media_timeout_seconds)
        status = 0
        detail = ""
        download_param = ""
        error_message = ""
        try:
            async with self.session.post(
                url,
                data=ciphertext,
                headers={"Content-Type": "application/octet-stream"},
                timeout=timeout,
            ) as resp:
                status = resp.status
                download_param = resp.headers.get("x-encrypted-param", "") or ""
                error_message = resp.headers.get("x-error-message", "") or ""
                detail = await resp.text()
        except aiohttp.ClientError as exc:
            raise ILinkNetworkError(f"CDN 上传失败（网络层）: {exc}") from exc
        except TimeoutError as exc:
            raise ILinkNetworkError(
                f"CDN 上传超时（{timeout.total}s）"
            ) from exc

        if status != 200:
            raise ILinkAPIError(
                f"CDN 上传失败: HTTP {status} "
                f"x-error-message={error_message!r} body={detail[:200]!r}",
                status=status,
            )
        if not download_param:
            raise ILinkAPIError(
                f"CDN 上传失败: 缺少响应头 x-encrypted-param（body={detail[:200]!r}）",
                status=status,
            )
        return download_param

    async def download_media(
        self,
        *,
        encrypted_query_param: str,
        full_url: str = "",
    ) -> bytes:
        """从 CDN 下载**密文**（不解密）。调用方负责解密。"""
        url = full_url or self.build_download_url(encrypted_query_param)
        timeout = aiohttp.ClientTimeout(total=self._media_timeout_seconds)
        status = 0
        body = b""
        detail = ""
        try:
            async with self.session.get(url, timeout=timeout) as resp:
                status = resp.status
                if status == 200:
                    body = await resp.read()
                else:
                    detail = await resp.text()
        except aiohttp.ClientError as exc:
            raise ILinkNetworkError(f"CDN 下载失败（网络层）: {exc}") from exc
        except TimeoutError as exc:
            raise ILinkNetworkError(
                f"CDN 下载超时（{timeout.total}s）"
            ) from exc

        if status != 200:
            raise ILinkAPIError(
                f"CDN 下载失败: HTTP {status} body={detail[:200]!r}",
                status=status,
            )
        return body

    async def download_and_decrypt(
        self,
        *,
        encrypted_query_param: str,
        aes_key_value: str,
        full_url: str = "",
    ) -> bytes:
        """下载并解密。``aes_key_value`` 是报文里的原始字段（两种编码都认）。"""
        ciphertext = await self.download_media(
            encrypted_query_param=encrypted_query_param,
            full_url=full_url,
        )
        try:
            key = decode_media_aes_key(aes_key_value)
        except MediaCryptoError as exc:
            raise ILinkAPIError(f"媒体密钥解析失败: {exc}") from exc
        return aes_ecb_decrypt(ciphertext, key)

    async def upload_and_build_item(
        self,
        *,
        to_user_id: str,
        raw: bytes,
        media_type: int,
        item_builder: Any,
    ) -> dict[str, Any]:
        """上传媒体并交给 ``item_builder`` 组装 ``item_list`` 的一个元素。

        ``item_builder`` 签名::

            item_builder(media_payload: dict, ciphertext_size: int) -> dict

        为什么传回调而不是在这里 ``if media_type == 1 ... else ...``：
        图片用 ``image_item.mid_size``、视频用 ``video_item.video_size``、
        文件用 ``file_item.len`` + ``file_name``——三种结构完全没有共性，
        在这里塞分支会长成一个谁都不敢改的函数。调用方（``adapter``）
        知道自己要发什么，让它自己拼最清楚。
        """
        aes_key = os.urandom(16)
        file_key = os.urandom(16).hex()
        aes_key_hex = aes_key.hex()

        credentials = await self.get_upload_url(
            to_user_id=to_user_id,
            raw=raw,
            media_type=media_type,
            aes_key_hex=aes_key_hex,
            file_key=file_key,
        )
        download_param = await self.upload_media(
            upload_full_url=str(credentials.get("upload_full_url") or ""),
            upload_param=str(credentials.get("upload_param") or ""),
            file_key=file_key,
            aes_key=aes_key,
            raw=raw,
        )

        media_payload = {
            "encrypt_query_param": download_param,
            # 发送侧唯一出口：base64(32 hex chars)
            "aes_key": encode_key_for_wire(aes_key),
            "encrypt_type": 1,
        }
        return item_builder(media_payload, padded_size(len(raw)))

    # ------------------------------------------------------------------ #
    # 上下线通知（纯心跳，失败不影响主流程）
    # ------------------------------------------------------------------ #

    async def notify(self, *, start: bool = True) -> bool:
        """``notifystart`` / ``notifystop``。

        官方文档：「渠道客户端启动时发送 notifyStart，停止时发送 notifyStop」，
        且「对非零 ret 或请求失败记录警告，不阻断启动或停止」。所以这里
        吞掉所有异常，只返回是否成功，调用方不需要 try。
        """
        endpoint = "ilink/bot/msg/notifystart" if start else "ilink/bot/msg/notifystop"
        try:
            data = await self._request_json(
                "POST",
                endpoint,
                payload={"base_info": self.base_info()},
                token_required=True,
                timeout_seconds=10.0,
            )
        except AdapterError as exc:
            logger.warning("iLink %s 失败（已忽略）: %s", endpoint, exc)
            return False
        except Exception:  # noqa: BLE001 - 心跳绝不能影响主流程
            logger.debug("iLink %s 抛异常（已忽略）", endpoint, exc_info=True)
            return False

        try:
            self.check_payload(data, endpoint)
        except AdapterError as exc:
            logger.warning("iLink %s 返回业务错误（已忽略）: %s", endpoint, exc)
            return False
        return True


def _now_ms() -> int:
    """当前时间（毫秒）。单独一个函数方便测试打桩。"""
    import time

    return int(time.time() * 1000)


__all__ = [
    "DEFAULT_APP_ID",
    "DEFAULT_BASE_URL",
    "DEFAULT_BOT_TYPE",
    "DEFAULT_CDN_BASE_URL",
    "DEFAULT_LONGPOLL_MS",
    "DEFAULT_MEDIA_TIMEOUT_SECONDS",
    "DEFAULT_TIMEOUT_SECONDS",
    "ILinkAPI",
    "ILinkAPIError",
    "ILinkAuthError",
    "ILinkHTTPError",
    "ILinkNetworkError",
    "ILinkProtocolError",
    "ILinkTokenStale",
    "ITEM_FILE",
    "ITEM_IMAGE",
    "ITEM_TEXT",
    "ITEM_VIDEO",
    "ITEM_VOICE",
    "MEDIA_TYPE_FILE",
    "MEDIA_TYPE_IMAGE",
    "MEDIA_TYPE_VIDEO",
    "MEDIA_TYPE_VOICE",
    "MESSAGE_STATE_FINISH",
    "MESSAGE_TYPE_BOT",
    "MESSAGE_TYPE_USER",
    "STALE_TOKEN_ERRCODE",
]
