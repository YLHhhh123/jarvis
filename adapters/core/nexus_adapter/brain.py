"""Nexus HTTP 客户端：``POST /v1/chat`` / ``GET /v1/health`` / ``DELETE /v1/session/{id}``
外加语音两件套：``POST /v1/audio/transcriptions`` / ``POST /v1/audio/speech``。

为什么用 aiohttp
----------------
``ClientTimeout`` 能把 ``connect`` 与 ``sock_read`` 拆开，正好对上需求里的
「连接 5 秒、读 180 秒」。httpx 也能拆，但 aiohttp 的 ``sock_read`` 是
「两次 socket 读之间」的空闲超时，比 httpx 的 ``read``（整段读取的总时长）
更贴近真实场景：Nexus 在长任务里可能中途吐一点字节（心跳、流式片段），
只要不断流就不该被杀。

**绝不用 ``total=``**：``total`` 会把「连接 + 传输 + 模型思考」全算进去，
一个 3 分钟的工具调用必然被误杀。这是本项目踩过最深的坑。

语音两个端点为什么单独一套超时
------------------------------
转写和合成是**纯 I/O + 上游推理**，没有工具调用那种几分钟的思考。
用同一个 180 秒 ``sock_read`` 会让「上游卡死」的表现变成「用户等了 3 分钟
才收到一句转写失败」。所以这两个方法接受自己的 ``timeout`` 参数（默认 60s），
通过 ``asyncio.wait_for`` 施加——aiohttp 的 ``ClientTimeout`` 是会话级的，
给单次请求换超时要重建 session，那比 ``wait_for`` 贵得多。

超时用 ``wait_for`` 的代价：它取消的是协程，底层连接会被 aiohttp 自己回收，
所以不会泄漏。**不要**在 ``except TimeoutError`` 里再手动 close response。

重试策略（为什么 4xx 不重试）
----------------------------
- 5xx / 网络错误 / 超时 → 重试，退避 0.5s、1s，``max_retries=2`` 即**最多 3 次尝试**。
- **4xx → 立即抛，一次都不重试**。400 的意思是「你的请求不合契约」
  （session_id 非法、字段类型错），再发 100 次还是 400，只会把对面日志刷满，
  还占着连接池。
- 2xx 但 body 不是合法 JSON → 也不重试（``BrainProtocolError``），
  对面结构错了，重发不会变对。

语音端点**不重试**：它们由用户的一次发言/一条回复直接触发，重试只会让
「用户已经等得不耐烦」这件事更糟；上层（MediaProcessor / Pipeline）本来就
有降级路径。这条选择写在各自的方法注释里。

超时异常统一成 ``BrainUnavailable``
-----------------------------------
从调用方视角，「Nexus 三分钟没回」和「Nexus 端口没开」是同一件事：这次没拿到
结果，可以重试，也可以降级成「这条不回」。拆成两个类只会让上层多写一个
``except``，还容易漏。aiohttp 的超时异常有三种（``asyncio.TimeoutError``、
``ServerTimeoutError``、``ClientConnectorError``），全部在这里归一化。
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any, Mapping

import aiohttp

from .errors import (
    BrainBadRequest,
    BrainProtocolError,
    BrainServerError,
    BrainUnavailable,
)

logger = logging.getLogger(__name__)

#: 连接超时。Nexus 在本机/内网，5 秒连不上就是真连不上。
DEFAULT_CONNECT_TIMEOUT = 5.0

#: 读超时默认值。长任务（工具调用、多轮思考）可能跑到 3 分钟。
DEFAULT_READ_TIMEOUT = 180.0

#: 语音端点（转写 / 合成）的超时默认值。
#:
#: 比 LLM 短得多：语音是「一次请求一段音频」，没有长任务。60 秒还没回，
#: 用户早就重发了。这个值同时是 MediaProcessor 的默认转写超时。
DEFAULT_AUDIO_TIMEOUT = 60.0

#: 默认退避序列。第 n 次重试前等 ``backoff[min(n, len-1)]`` 秒。
DEFAULT_RETRY_BACKOFF: tuple[float, ...] = (0.5, 1.0)

#: 音频上传的单次请求体上限（与 Nexus 侧 ``MAX_AUDIO_BYTES`` 一致）。
#:
#: 本地先拦一次：25 MiB 发出去再被 413 拒，峰值内存和带宽都白花，
#: 而且错误信息还不如本地这条清楚。
MAX_TRANSCRIBE_BYTES = 25 * 1024 * 1024


# --------------------------------------------------------------------------- #
# 结果对象
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class ChatResult:
    """``POST /v1/chat`` 的结构化响应。"""

    reply: str
    executed: bool = False
    task_id: str | None = None
    elapsed_ms: int = 0

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "ChatResult":
        """从响应 dict 构造。缺 ``reply`` 视为协议错误。"""
        if "reply" not in payload:
            raise BrainProtocolError(f"响应缺少 reply 字段: {sorted(payload)}")
        reply = payload["reply"]
        if not isinstance(reply, str):
            # 宽容处理：有的实现会把 reply 塞成数字/数组，转成字符串比抛错好。
            reply = str(reply)
        task_id = payload.get("task_id")
        return cls(
            reply=reply,
            executed=bool(payload.get("executed", False)),
            task_id=None if task_id is None else str(task_id),
            elapsed_ms=_as_int(payload.get("elapsed_ms"), 0),
        )


@dataclass(frozen=True, slots=True)
class HealthResult:
    """``GET /v1/health`` 的结构化响应。"""

    ok: bool
    version: str = ""
    model: str = ""
    persona: str = ""

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "HealthResult":
        return cls(
            ok=bool(payload.get("ok", False)),
            version=_as_str(payload.get("version")),
            model=_as_str(payload.get("model")),
            persona=_as_str(payload.get("persona")),
        )

    def describe(self) -> str:
        return (
            f"ok={self.ok} version={self.version or '?'} "
            f"model={self.model or '?'} persona={self.persona or '?'}"
        )


def _as_int(value: Any, default: int) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_str(value: Any) -> str:
    return "" if value is None else str(value)


# --------------------------------------------------------------------------- #
# 语音：MIME 与文件名的判定
# --------------------------------------------------------------------------- #

#: 扩展名 → MIME。只列语音常见的那些。
#:
#: 为什么不用 ``mimetypes.guess_type``：它给出的结果**取决于操作系统**
#: （Windows 的注册表会覆盖标准映射，同一个 ``.amr`` 在 Linux 上是
#: ``audio/amr``、在某些 Windows 上是 ``application/octet-stream``）。
#: 转写的 file part ``Content-Type`` 直接影响上游怎么解容器，不能随部署机变。
_MIME_BY_EXT: dict[str, str] = {
    "wav": "audio/wav",
    "wave": "audio/wav",
    "mp3": "audio/mpeg",
    "m4a": "audio/mp4",
    "mp4": "audio/mp4",
    "ogg": "audio/ogg",
    "oga": "audio/ogg",
    "opus": "audio/opus",
    "flac": "audio/flac",
    "webm": "audio/webm",
    "amr": "audio/amr",
    "aac": "audio/aac",
    "silk": "audio/silk",
    "pcm": "audio/pcm",
    "raw": "audio/pcm",
}

#: 没有扩展名时的兜底 MIME。
#:
#: 用 ``audio/wav`` 而不是 ``application/octet-stream``：whisper 系的上游
#: 见到 octet-stream 会先做一次嗅探，有的实现嗅探失败直接 400；而 WAV 是
#: 「解不出来也算合法音频容器」里最宽容的一种。
DEFAULT_AUDIO_MIME = "audio/wav"


def mime_for_audio(filename: str) -> str:
    """按扩展名给语音文件一个 MIME。认不出就 ``audio/wav``。"""
    ext = ""
    if "." in filename:
        ext = filename.rsplit(".", 1)[1].strip().lower()
    return _MIME_BY_EXT.get(ext, DEFAULT_AUDIO_MIME)


def _safe_multipart_filename(filename: str, fallback_ext: str = "wav") -> str:
    """把文件名清理成 multipart 里能安全出现的形状。

    三件事：

    1. **引号/反斜杠/CRLF 换成下划线**。不换的话
       ``filename="a"b.wav"`` 会被上游解析成 ``a``，然后按错误格式处理音频。
       （与 Nexus 侧 Rust 实现的取舍一致。）
    2. **去掉路径**。插件可能把整个本地路径当文件名传进来（``/tmp/x.wav``），
       带斜杠的值在有些解析器里会被当成目录穿越。
    3. **没扩展名就补一个**。上游靠扩展名 + Content-Type 双判容器，
       两者都给才稳。
    """
    name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    name = "".join(
        "_" if ch in {'"', "\\", "\r", "\n"} else ch for ch in name
    )
    if not name:
        name = f"audio.{fallback_ext}"
    elif "." not in name:
        name = f"{name}.{fallback_ext}"
    return name


def _guess_content_type(header_ct: str, raw: bytes) -> str:
    """出站合成音频的 MIME：优先上游 header，其次魔数，最后兜底 WAV。

    三级顺序照抄 Nexus 侧的实现（``audio/tts.rs::resolve_mime``）：
    header 最准；newapi 有些渠道会把 header 吞掉或写成
    ``application/octet-stream``，那时只能看字节；都判不出就假设 WAV。
    """
    ct = (header_ct or "").strip().lower()
    if ct.startswith("audio/"):
        return ct
    mime = _sniff_audio_mime(raw)
    if mime:
        return mime
    return DEFAULT_AUDIO_MIME


def _sniff_audio_mime(raw: bytes) -> str:
    """看文件头猜音频格式。**只判常见几种**，不解析容器。"""
    if len(raw) >= 12 and raw[0:4] == b"RIFF" and raw[8:12] == b"WAVE":
        return "audio/wav"
    if raw.startswith(b"ID3"):
        return "audio/mpeg"
    if len(raw) >= 2 and raw[0] == 0xFF and (raw[1] & 0xE0) == 0xE0:
        return "audio/mpeg"
    if raw.startswith(b"OggS"):
        return "audio/ogg"
    if raw.startswith(b"fLaC"):
        return "audio/flac"
    if raw.startswith(b"#!AMR"):
        return "audio/amr"
    if raw.startswith(b"\x1aE\xdf\xa3"):
        return "audio/webm"
    return ""


#: 合成结果的最小可信长度。44 字节 = 一个空 WAV 的头。
#:
#: 短于它的「音频」必然是错误体或占位符。不拦的话，插件会把 20 字节的
#: JSON 错误当语音上传，平台侧报一个与真实原因毫无关系的错。
MIN_AUDIO_OUTPUT_BYTES = 44


# --------------------------------------------------------------------------- #
# 客户端
# --------------------------------------------------------------------------- #


class BrainClient:
    """带重试与分离超时的 Nexus 客户端。

    生命周期：用完 ``await client.aclose()``。``aclose()`` 可重复调用
    （内部把 session 置空），这样 ``finally`` 里兜一次也不会炸。
    """

    def __init__(
        self,
        base_url: str,
        timeout_seconds: float = DEFAULT_READ_TIMEOUT,
        max_retries: int = 2,
        *,
        connect_timeout_seconds: float = DEFAULT_CONNECT_TIMEOUT,
        retry_backoff: tuple[float, ...] = DEFAULT_RETRY_BACKOFF,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        if not base_url:
            raise ValueError("base_url 不能为空")
        if timeout_seconds <= 0:
            raise ValueError(f"timeout_seconds 必须为正数，收到 {timeout_seconds}")
        if max_retries < 0:
            raise ValueError(f"max_retries 不能为负，收到 {max_retries}")

        # 去尾斜杠：否则拼出 ``http://x//v1/chat``，有的框架会 404。
        self._base_url = base_url.rstrip("/")
        self._max_retries = max_retries
        self._retry_backoff = retry_backoff
        self._timeout = aiohttp.ClientTimeout(
            total=None,  # 见模块注释：total 会误杀长任务
            connect=connect_timeout_seconds,
            sock_read=timeout_seconds,
        )
        self._session = session
        self._owns_session = session is None

    # -- session 管理 ------------------------------------------------------ #

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            # **必须带 proxy 与 trust_env 参数** —— 踩过的坑：
        # `aiohttp.ClientSession()` 的 trust_env 默认是 **False**，
        # 它不会读 HTTP_PROXY/HTTPS_PROXY 环境变量。在必须走代理才能
        # 出网的环境里（WSL 走 Windows 侧代理、企业内网），
        # 适配器会直接连不上目标站，报一个语焉不详的 TimeoutError。
        #
        # 显式传 proxy 时用配置值；不传则开 trust_env 让它尊重环境变量。
        # 两者都给 aiohttp 会以 proxy 为准，不冲突。
        self._session = aiohttp.ClientSession(
            timeout=self._timeout,
            trust_env=True,
        )
            self._owns_session = True
        return self._session

    async def aclose(self) -> None:
        """关连接池。**幂等**：多调几次不报错。"""
        session, self._session = self._session, None
        if session is not None and self._owns_session and not session.closed:
            await session.close()
        self._owns_session = True

    async def __aenter__(self) -> "BrainClient":
        self._get_session()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    # -- 公共 API ---------------------------------------------------------- #

    async def chat(
        self,
        session_id: str,
        text: str,
        user_id: str,
        platform: str,
    ) -> ChatResult:
        """调 ``POST /v1/chat``，内部完成重试与退避。

        抛出：``BrainUnavailable`` / ``BrainBadRequest`` / ``BrainServerError``
        / ``BrainProtocolError``。调用方（框架主流程）负责把这些翻译成
        「这条不回」并记日志。
        """
        if not session_id.strip():
            # 本地就能判的错，不要发出去浪费一次 RTT。
            raise BrainBadRequest("session_id 不能为空")

        payload = {
            "session_id": session_id,
            "text": text,
            "user_id": str(user_id),
            "platform": platform,
        }
        return await self._request_with_retry(
            "POST", "/v1/chat", json_body=payload, session_id=session_id
        )

    async def health(self) -> HealthResult:
        """探活。**不重试**——这是探活，失败了调用方自然知道。

        但会做一次「网络错误 → ``BrainUnavailable``」的归一化，
        这样启动自检只要 ``except BrainError`` 一种写法。
        """
        session = self._get_session()
        url = f"{self._base_url}/v1/health"
        try:
            async with session.get(url, timeout=self._timeout) as resp:
                body = await resp.text()
                if resp.status >= 400:
                    raise BrainBadRequest(f"健康检查失败 HTTP {resp.status}: {body[:200]}")
                return HealthResult.from_payload(_parse_json(body, url))
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise BrainUnavailable(f"探活失败 {url}: {exc}") from exc

    async def clear_session(self, session_id: str) -> int:
        """``DELETE /v1/session/{id}``，返回清掉了多少轮历史。

        契约规定「不存在的会话返回 0 而不是 404」，所以这里把 404 也当 0 处理，
        让调用方不用区分「本来就没有」和「刚清完」。
        """
        if not session_id.strip():
            raise BrainBadRequest("session_id 不能为空")

        session = self._get_session()
        url = f"{self._base_url}/v1/session/{session_id}"
        try:
            async with session.delete(url, timeout=self._timeout) as resp:
                body = await resp.text()
                if resp.status == 404:
                    return 0
                if resp.status >= 500:
                    raise BrainServerError(f"清空会话失败 HTTP {resp.status}: {body[:200]}")
                if resp.status >= 400:
                    raise BrainBadRequest(f"清空会话失败 HTTP {resp.status}: {body[:200]}")
                return _as_int(_parse_json(body, url).get("cleared"), 0)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise BrainUnavailable(f"清空会话失败 {url}: {exc}") from exc

    # -- 语音 -------------------------------------------------------------- #

    async def transcribe(
        self,
        audio: bytes,
        filename: str,
        language: str | None = None,
        *,
        timeout: float = DEFAULT_AUDIO_TIMEOUT,
    ) -> str:
        """调 ``POST /v1/audio/transcriptions``，返回转写出来的文字。

        协议按 OpenAI 兼容形态：``multipart/form-data``，字段 ``file``
        （含 filename 与 Content-Type）+ ``model`` + 可选 ``language``。

        **不重试**（理由见模块注释）。失败一律抛 ``BrainError`` 的子类：

        - 400/401/413 → :class:`BrainBadRequest`（请求本身不对，比如音频格式
          上游不认、model 没配）
        - 5xx → :class:`BrainServerError`
        - 超时 / 连不上 → :class:`BrainUnavailable`
        - 2xx 但 body 里没有 ``text`` → :class:`BrainProtocolError`

        调用方（:class:`~nexus_adapter.media.MediaProcessor`）**必须**接住这些
        并把消息降级成「转写失败」，不能让一条语音把整轮对话拖死。

        参数
        ----
        audio:
            原始字节。不解码、不重采样，原样转发。
        filename:
            带扩展名的文件名。上游靠它 + part 的 Content-Type 判容器。
        language:
            ISO-639-1（``"zh"`` / ``"en"``）。``None`` 交给上游自动识别。
        timeout:
            单次请求的总时长上限（秒）。默认 60s。
        """
        if not audio:
            # 本地能判的错不要发出去换一个 400。空音频 = 上游收到静音，
            # whisper 会回一条空文本，而空文本在语音链路里和失败没区别。
            raise BrainBadRequest("transcribe: audio 字节为空")
        if len(audio) > MAX_TRANSCRIBE_BYTES:
            raise BrainBadRequest(
                f"transcribe: 音频 {len(audio)} 字节超过上限 "
                f"{MAX_TRANSCRIBE_BYTES} 字节"
            )
        if timeout <= 0:
            raise ValueError(f"transcribe: timeout 必须为正数，收到 {timeout}")

        session = self._get_session()
        url = f"{self._base_url}/v1/audio/transcriptions"
        safe_name = _safe_multipart_filename(filename)
        mime = mime_for_audio(safe_name)

        form = aiohttp.FormData()
        form.add_field(
            "file",
            audio,
            filename=safe_name,
            content_type=mime,
        )
        # model 字段：Nexus 侧目前忽略它（它有自己的 stt_model 配置），
        # 但 OpenAI 规范里这是必填，留空会被严格实现的网关拒。给一个中性值。
        form.add_field("model", "whisper-1")
        lang = (language or "").strip()
        if lang:
            form.add_field("language", lang)

        try:
            async with session.post(
                url, data=form, timeout=aiohttp.ClientTimeout(total=timeout)
            ) as resp:
                raw = await resp.read()
                status = resp.status
                header_ct = resp.headers.get("Content-Type", "")
        except asyncio.TimeoutError as exc:
            raise BrainUnavailable(f"转写超时（{timeout}s）{url}") from exc
        except aiohttp.ClientError as exc:
            raise BrainUnavailable(f"转写请求失败 {url}: {exc}") from exc

        if status >= 500:
            raise BrainServerError(f"转写失败 HTTP {status}: {_peek(raw)}")
        if status >= 400:
            raise BrainBadRequest(f"转写失败 HTTP {status}: {_peek(raw)}")

        return _parse_transcription_body(raw, header_ct, url)

    async def synthesize(
        self,
        text: str,
        voice: str | None = None,
        *,
        timeout: float = DEFAULT_AUDIO_TIMEOUT,
    ) -> tuple[bytes, str]:
        """调 ``POST /v1/audio/speech``，返回 ``(音频字节, content_type)``。

        协议：JSON 入参、**二进制出参**。最容易踩的坑是把响应体当 JSON 解——
        WAV 的 ``RIFF`` 头会让 ``json.loads`` 报一个与真实原因无关的错。

        **不重试**（同 ``transcribe``）。失败一律抛 ``BrainError`` 子类。

        参数
        ----
        text:
            要合成的文字。纯空白会被本地拒掉（上游会回 400 或合成静音，
            两种都比本地报错难查）。
        voice:
            音色名。``None`` 交给上游默认音色。
        timeout:
            单次请求总时长上限（秒）。默认 60s。

        返回
        ----
        ``(bytes, "audio/wav")`` 这样的二元组。MIME 按
        「上游 header → 字节魔数 → ``audio/wav``」三级判定。
        """
        content = (text or "").strip()
        if not content:
            raise BrainBadRequest("synthesize: text 不能为空")
        if timeout <= 0:
            raise ValueError(f"synthesize: timeout 必须为正数，收到 {timeout}")

        session = self._get_session()
        url = f"{self._base_url}/v1/audio/speech"
        payload: dict[str, Any] = {"model": "tts-1", "input": content}
        chosen_voice = (voice or "").strip()
        if chosen_voice:
            # 空 voice 不发：有的网关见到 "voice": "" 会报类型错，
            # 而不发这个字段它们会用自己的默认音色。
            payload["voice"] = chosen_voice

        try:
            async with session.post(
                url,
                json=payload,
                headers={"Accept": "audio/*"},
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                raw = await resp.read()
                status = resp.status
                header_ct = resp.headers.get("Content-Type", "")
        except asyncio.TimeoutError as exc:
            raise BrainUnavailable(f"合成超时（{timeout}s）{url}") from exc
        except aiohttp.ClientError as exc:
            raise BrainUnavailable(f"合成请求失败 {url}: {exc}") from exc

        if status >= 500:
            raise BrainServerError(f"合成失败 HTTP {status}: {_peek(raw)}")
        if status >= 400:
            raise BrainBadRequest(f"合成失败 HTTP {status}: {_peek(raw)}")

        # 200 但回 JSON = 上游把错误塞进了成功响应（额度不足、渠道没配）。
        # 必须拦住，否则这段 JSON 会被当音频上传。
        if "json" in header_ct.lower():
            raise BrainProtocolError(f"合成期望音频却收到 JSON: {_peek(raw)}")
        if len(raw) < MIN_AUDIO_OUTPUT_BYTES:
            raise BrainProtocolError(
                f"合成返回 {len(raw)} 字节，短于 {MIN_AUDIO_OUTPUT_BYTES} 字节，"
                f"不像音频: {_peek(raw)}"
            )

        return raw, _guess_content_type(header_ct, raw)

    # -- 内部 -------------------------------------------------------------- #

    async def _request_with_retry(
        self,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        session_id: str = "",
    ) -> ChatResult:
        """统一的重试循环。

        ``attempts = max_retries + 1``：``max_retries=2`` 表示「重试 2 次」，
        总共 3 次。这个语义要说清，否则测试里会数错次数。
        """
        url = f"{self._base_url}{path}"
        attempts = self._max_retries + 1
        last_error: Exception | None = None

        for attempt in range(attempts):
            try:
                return await self._chat_once(url, json_body or {})
            except BrainBadRequest:
                # 4xx：请求写错了，重试没有意义。直接上抛，一次都不多试。
                logger.error(
                    "Nexus 拒绝请求（不重试）session=%s", session_id or "-"
                )
                raise
            except BrainProtocolError:
                # 响应结构不对：重发一次大概率还是不对。
                logger.error("Nexus 响应结构非法（不重试）session=%s", session_id or "-")
                raise
            except (BrainUnavailable, BrainServerError) as exc:
                last_error = exc

            if attempt < attempts - 1:
                delay = self._backoff_for(attempt)
                logger.warning(
                    "Nexus 调用失败（第 %d/%d 次），%.2fs 后重试 session=%s err=%s",
                    attempt + 1,
                    attempts - 1,
                    delay,
                    session_id or "-",
                    last_error,
                )
                if delay > 0:
                    await asyncio.sleep(delay)

        # 循环走完还在 = 最后一次也失败了。
        assert last_error is not None
        logger.error(
            "Nexus 调用最终失败 session=%s attempts=%d err=%s",
            session_id or "-",
            attempts,
            last_error,
        )
        raise last_error

    def _backoff_for(self, attempt: int) -> float:
        if not self._retry_backoff:
            return 0.0
        return self._retry_backoff[min(attempt, len(self._retry_backoff) - 1)]

    async def _chat_once(
        self, url: str, payload: Mapping[str, Any]
    ) -> ChatResult:
        """一次尝试。负责把 aiohttp 的异常族翻译成框架异常族。"""
        session = self._get_session()
        try:
            async with session.post(url, json=payload, timeout=self._timeout) as resp:
                body = await resp.text()
                if resp.status >= 500:
                    raise BrainServerError(f"HTTP {resp.status}: {body[:300]}")
                if resp.status >= 400:
                    raise BrainBadRequest(f"HTTP {resp.status}: {body[:300]}")
                return ChatResult.from_payload(_parse_json(body, url))
        except aiohttp.ServerTimeoutError as exc:
            # 注意：它**不**继承 asyncio.TimeoutError，必须单独接。
            raise BrainUnavailable(f"读超时 {url}: {exc}") from exc
        except asyncio.TimeoutError as exc:
            raise BrainUnavailable(f"请求超时 {url}: {exc}") from exc
        except aiohttp.ClientError as exc:
            raise BrainUnavailable(f"连接失败 {url}: {exc}") from exc


def _parse_json(body: str, url: str) -> Mapping[str, Any]:
    """解析响应体。非 JSON / 顶层不是对象 → ``BrainProtocolError``。"""
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise BrainProtocolError(
            f"响应不是合法 JSON（{url}）: {body[:200]!r}"
        ) from exc
    if not isinstance(data, Mapping):
        raise BrainProtocolError(
            f"响应顶层不是对象（{url}）: {type(data).__name__}"
        )
    return data


def _peek(raw: bytes, limit: int = 300) -> str:
    """把错误响应的字节截断成一句可读的话，进异常消息用。

    非法 UTF-8 用 ``replace`` 兜住：上游偶尔会把二进制塞进错误体，
    这时候 ``decode(errors="strict")`` 会抛 ``UnicodeDecodeError``，
    把「上游报了 500」变成「解码失败」——排查方向直接被带偏。
    """
    text = raw[:limit].decode("utf-8", errors="replace")
    return text.strip() or "<空响应体>"


def _parse_transcription_body(raw: bytes, header_ct: str, url: str) -> str:
    """从转写响应里取出文本。

    两种形态都要认（都实测见过）：

    - ``json``（默认）：``{"text": "..."}``
    - ``text``：整个 body 就是纯文本，一个引号都没有

    判形态优先看 ``Content-Type``；header 缺失时看首字节是不是 ``{`` 或 ``[``
    且能被 JSON 解析（Nexus 侧 Rust 实现的 ``detect_shape`` 就是这个规则，
    这里保持一致以便两边行为对得上）。

    空文本 → :class:`BrainProtocolError`。**这不是成功**：上游可能收到的是
    静音、或者渠道把 body 吞了，调用方必须能和「用户确实没说话」区分开。
    """
    ct = (header_ct or "").lower()
    shape_json = "json" in ct
    if not ct:
        # header 什么都没说，只能看字节
        head = raw.lstrip()[:1]
        if head in (b"{", b"["):
            try:
                json.loads(raw)
                shape_json = True
            except ValueError:
                shape_json = False

    text = ""
    if shape_json:
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise BrainProtocolError(
                f"转写响应不是合法 JSON（{url}）: {_peek(raw)}"
            ) from exc
        if isinstance(data, Mapping):
            # 标准形态是 {"text": ...}；也见过 {"data": {"text": ...}} 的包装
            for pointer in ("text", "data.text", "result.text"):
                node: Any = data
                for part in pointer.split("."):
                    node = node.get(part) if isinstance(node, Mapping) else None
                if isinstance(node, str):
                    text = node
                    break
            else:
                # 有的网关把错误体也回 200，这里挖出来而不是报「结构不对」
                err = data.get("error")
                if isinstance(err, Mapping):
                    msg = err.get("message")
                    if isinstance(msg, str) and msg.strip():
                        raise BrainProtocolError(f"转写上游报错: {msg.strip()}")
                elif isinstance(err, str) and err.strip():
                    raise BrainProtocolError(f"转写上游报错: {err.strip()}")
                raise BrainProtocolError(
                    f"转写响应缺少 text 字段（{url}）: {_peek(raw)}"
                )
        else:
            raise BrainProtocolError(
                f"转写响应顶层不是对象（{url}）: {_peek(raw)}"
            )
    else:
        text = raw.decode("utf-8", errors="replace")
        # 兜底：形态判成纯文本，但内容明显是一坨坏 JSON 错误体。
        # 直接返回会让模型把 `{"error":...}` 念给用户听。
        probe = text.strip()
        if probe.startswith("{") and '"error"' in probe:
            raise BrainProtocolError(f"转写返回了无法解析的错误体: {probe[:300]}")

    text = text.strip()
    if not text:
        raise BrainProtocolError(
            f"转写结果为空（上游可能没收到有效音频）{url}"
        )
    return text


__all__ = [
    "DEFAULT_AUDIO_TIMEOUT",
    "DEFAULT_AUDIO_MIME",
    "DEFAULT_CONNECT_TIMEOUT",
    "DEFAULT_READ_TIMEOUT",
    "DEFAULT_RETRY_BACKOFF",
    "MAX_TRANSCRIBE_BYTES",
    "MIN_AUDIO_OUTPUT_BYTES",
    "BrainClient",
    "ChatResult",
    "HealthResult",
    "mime_for_audio",
]

