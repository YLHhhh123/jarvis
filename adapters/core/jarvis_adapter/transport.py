"""层间传输：适配器怎么连大脑。

为什么要这一层
--------------
改造前只有 ``BrainClient`` 一条路：它同时承担三件事 ——

1. **连接**（开 aiohttp 会话、拼 URL、管连接池）
2. **协议**（``/v1/chat`` 的报文形状、状态码语义）
3. **策略**（超时怎么切、什么错误重试、退避多久）

三件事焊在一个类里，结果是「单机部署不想开 HTTP 端口」这种很朴素的诉求
都做不到：要么复制 400 行改一份（然后两份慢慢漂移），要么动核心类（把
1,077 个测试当赌注）。

这里只切走**第 1 件**：

.. code-block:: text

    BrainClient (brain.py)          ← 协议 + 策略，只认 BrainTransport
           │
           ▼
    TransportRegistry ──► BrainTransport
                            ├── HttpTransport   （现有行为，逐字保留）
                            └── StdioTransport  （起子进程，JSON Lines）

判断标准很朴素：**「换个连法会不会影响这段代码的语义」**。
重试策略、``session_id`` 校验、``reply`` 字段缺失算协议错 —— 换成 stdio
也一样要做，留在 ``BrainClient`` / 各传输的公共约定里。
「字节怎么写到对端」—— 只有传输自己知道。

为什么 ``request(path, payload)`` 而不是 ``chat(text)``
------------------------------------------------------
除了 ``/v1/chat``，还有 ``/v1/health`` 和 ``DELETE /v1/session/{id}``。
把 **HTTP 形状**（路径 + JSON 体）当作共同语言，是让两种传输共用同一套
上层代码的最省事办法：

- HTTP 传输把 ``path`` 直接拼到 ``base_url`` 后面；
- stdio 传输把 ``path`` 映射成帧类型（见 :class:`StdioTransport`）。

代价是「HTTP 形状」泄漏进了抽象。接受了：另一条路是给每个端点定义一个
方法（``chat`` / ``health`` / ``clear``），那等于把三个端点的语义固化进
传输层，加第四个端点就要改所有实现。路径是更便宜的公共语言。

``method`` 为什么是关键字参数
-----------------------------
ABC 里写的签名是 ``request(path, payload)``，但 ``DELETE /v1/session/{id}``
没法只靠路径表达方法。两种解法：

1. 路径里带方法（``"DELETE /v1/session/x"``）—— 字符串解析，容易写歪；
2. 加一个带默认值的关键字参数 —— 现有调用点一行不用改。

选了 2。默认 ``POST`` 覆盖 ``/v1/chat`` 这个绝大多数场景，
``/v1/health`` 由 HttpTransport 内部按路径改成 GET（对调用方仍然只有
``request("/v1/health", {})`` 一种写法）。

超时与重试的家在哪
------------------
**留在各传输内部**，不上提到 ``BrainClient``。理由：HTTP 的超时是
「连接 5 秒 / 两次 socket 读之间 180 秒」这种 socket 级概念；stdio 的超时是
「一帧发出去多久没等到 Done」。硬凑一个共同参数只会得到两个都用不顺的值。
``BrainClient`` 把配置原样传给构造函数，各传输自己解释。
"""

from __future__ import annotations

import asyncio
import json
import logging
import shlex
import uuid
from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Mapping

import aiohttp

from .errors import (
    BrainBadRequest,
    BrainError,
    BrainProtocolError,
    BrainServerError,
    BrainUnavailable,
)

logger = logging.getLogger(__name__)

#: 连接超时。Jarvis 在本机/内网，5 秒连不上就是真连不上。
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

#: 音频上传的单次请求体上限（与 Jarvis 侧 ``MAX_AUDIO_BYTES`` 一致）。
#:
#: 本地先拦一次：25 MiB 发出去再被 413 拒，峰值内存和带宽都白花，
#: 而且错误信息还不如本地这条清楚。
MAX_TRANSCRIBE_BYTES = 25 * 1024 * 1024

#: 合成结果的最小可信长度。44 字节 = 一个空 WAV 的头。
#:
#: 短于它的「音频必然是错误体或占位符。不拦的话，插件会把 20 字节的
#: JSON 错误当语音上传，平台侧报一个与真实原因毫无关系的错。
MIN_AUDIO_OUTPUT_BYTES = 44


# --------------------------------------------------------------------------- #
# 结果对象（定义放在传输层，brain.py 再导出 —— 测试一直从 brain 里 import）
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class ChatResult:
    """``POST /v1/chat`` 的结构化响应。"""

    reply: str
    executed: bool = False
    task_id: str | None = None
    elapsed_ms: int = 0
    #: 这一轮用了哪个工具 / 阶段摘要。没执行时为 ``None``。
    #:
    #: 为什么带出来：出问题时要回答「它到底跑没跑、跑了几个阶段」。
    #: 只靠 ``executed`` 这个布尔值，排查时得去翻大脑的日志 ——
    #: 而适配器侧本来就拿到了这份摘要，丢掉它等于让运维多一次跨进程排查。
    trace: str | None = None

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "ChatResult":
        """从响应 dict 构造。缺 ``reply`` 视为协议错误。

        **多余的键一律忽略**：大脑加字段是向后兼容的（旧适配器照常工作），
        适配器不该因为对面多了一个键就整体解析失败。
        """
        if "reply" not in payload:
            raise BrainProtocolError(f"响应缺少 reply 字段: {sorted(payload)}")
        reply = payload["reply"]
        if not isinstance(reply, str):
            # 宽容处理：有的实现会把 reply 塞成数字/数组，转成字符串比抛错好。
            reply = str(reply)
        task_id = payload.get("task_id")
        trace = payload.get("trace")
        return cls(
            reply=reply,
            executed=bool(payload.get("executed", False)),
            task_id=None if task_id is None else str(task_id),
            elapsed_ms=_as_int(payload.get("elapsed_ms"), 0),
            trace=None if trace is None or trace == "" else str(trace),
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
# 语音：MIME 与文件名的判定（HTTP 形状，但转写/合成两个端点共用）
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
       （与 Jarvis 侧 Rust 实现的取舍一致。）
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

    三级顺序照抄 Jarvis 侧的实现（``audio/tts.rs::resolve_mime``）：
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


# --------------------------------------------------------------------------- #
# 抽象
# --------------------------------------------------------------------------- #


class BrainTransport(ABC):
    """层间传输：适配器怎么连大脑。

    为什么抽象：现在只有 HTTP 一条路，但单机场景下起子进程走 stdio
    更省事（不用占端口、不用管鉴权）。把传输抽出来，换连法不用改管线。
    """

    #: 传输名。``TransportRegistry`` 用它做键，也进日志与错误消息。
    name: str = "abstract"

    @abstractmethod
    async def connect(self) -> None:
        """建立连接。**幂等**：已连上时再调一次什么都不做。"""

    @abstractmethod
    async def request(
        self, path: str, payload: dict, *, method: str = "POST"
    ) -> dict:
        """发一个请求，拿回 JSON。

        为什么是「path + payload」而不是「chat(text)」：
        除了 /v1/chat，还有 /v1/health、DELETE /v1/session/{id}。
        把 HTTP 形状暴露给传输层是最简单的共同语言；
        stdio 传输把 path 映射成帧类型。

        实现约定：

        - 2xx → 返回 dict（顶层必须是对象，否则 ``BrainProtocolError``）
        - 4xx → ``BrainBadRequest``
        - 5xx → ``BrainServerError``
        - 连不上 / 超时 → ``BrainUnavailable``
        """

    @abstractmethod
    async def close(self) -> None:
        """断开。**幂等**：``finally`` 里兜一次不会炸。"""

    # -- 语音端点的可选能力 -------------------------------------------------- #

    async def transcribe(
        self,
        audio: bytes,
        filename: str,
        language: str | None = None,
        *,
        timeout: float = DEFAULT_AUDIO_TIMEOUT,
    ) -> str:
        """转写。默认实现直接报「该传输没有语音通道」。

        为什么不放进 ABC 的抽象方法：stdio 传输压根没有音频这条线，
        强行要求它实现只会得到两个 ``raise``。给一个明确的默认实现，
        错误信息还能说清「哪条传输、哪个端点」。
        """
        raise BrainBadRequest(
            f"传输 {self.name} 没有语音转写通道（POST /v1/audio/transcriptions）"
        )

    async def synthesize(
        self,
        text: str,
        voice: str | None = None,
        *,
        timeout: float = DEFAULT_AUDIO_TIMEOUT,
    ) -> tuple[bytes, str]:
        """合成。默认实现同 :meth:`transcribe`。"""
        raise BrainBadRequest(
            f"传输 {self.name} 没有语音合成通道（POST /v1/audio/speech）"
        )

    async def __aenter__(self) -> "BrainTransport":
        await self.connect()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()


# --------------------------------------------------------------------------- #
# HTTP 传输
# --------------------------------------------------------------------------- #


class HttpTransport(BrainTransport):
    """HTTP（现有行为，必须逐字保持不变）。

    为什么用 aiohttp
    ----------------
    ``ClientTimeout`` 能把 ``connect`` 与 ``sock_read`` 拆开，正好对上需求里的
    「连接 5 秒、读 180 秒」。httpx 也能拆，但 aiohttp 的 ``sock_read`` 是
    「两次 socket 读之间」的空闲超时，比 httpx 的 ``read``（整段读取的总时长）
    更贴近真实场景：Jarvis 在长任务里可能中途吐一点字节（心跳、流式片段），
    只要不断流就不该被杀。

    **绝不用 ``total=``**：``total`` 会把「连接 + 传输 + 模型思考」全算进去，
    一个 3 分钟的工具调用必然被误杀。这是本项目踩过最深的坑。

    重试策略（为什么 4xx 不重试）
    ----------------------------
    - 5xx / 网络错误 / 超时 → 重试，退避 0.5s、1s，``max_retries=2`` 即
      **最多 3 次尝试**。
    - **4xx → 立即抛，一次都不重试**。400 的意思是「你的请求不合契约」
      （session_id 非法、字段类型错），再发 100 次还是 400，只会把对面
      日志刷满，还占着连接池。
    - 2xx 但 body 不是合法 JSON → 也不重试（``BrainProtocolError``），
      对面结构错了，重发不会变对。
    """

    name = "http"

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
            total=None,  # 见类注释：total 会误杀长任务
            connect=connect_timeout_seconds,
            sock_read=timeout_seconds,
        )
        self._session = session
        self._owns_session = session is None

    # -- 生命周期 ---------------------------------------------------------- #

    @property
    def base_url(self) -> str:
        """去掉尾斜杠的基地址。日志与测试都要能读到它。"""
        return self._base_url

    async def connect(self) -> None:
        """预热连接池。``request`` 自己也会懒加载，这里只是让启动期失败更早。"""
        self._get_session()

    async def close(self) -> None:
        await self.aclose()

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            # **必须带 trust_env** —— 踩过的坑：
            # `aiohttp.ClientSession()` 的 trust_env 默认是 **False**，
            # 它不会读 HTTP_PROXY/HTTPS_PROXY 环境变量。在必须走代理才能
            # 出网的环境里（WSL 走 Windows 侧代理、企业内网），
            # 适配器会直接连不上目标站，报一个语焉不详的 TimeoutError。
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

    async def __aenter__(self) -> "HttpTransport":
        self._get_session()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    # -- 统一入口 ---------------------------------------------------------- #

    async def request(
        self, path: str, payload: dict, *, method: str = "POST"
    ) -> dict:
        """按路径分派到三个端点的既有实现。

        分派而不做「通用 method+url」是**故意的**：三个端点的错误语义不同
        （health 不重试、clear 的 404 归一化成 0、chat 走重试循环），
        塞进一个通用通道反而要写一堆 ``if``。这里的分派只是把它们摆在一起。
        """
        if path == "/v1/chat":
            result = await self._chat(payload)
            return {
                "reply": result.reply,
                "executed": result.executed,
                "task_id": result.task_id,
                "elapsed_ms": result.elapsed_ms,
                # 两条传输返回**同一形状**：上层（BrainClient → 插件）不该
                # 因为换了连法就看不到 trace。HTTP 侧没有这个字段时是 None。
                "trace": result.trace,
            }
        if path == "/v1/health":
            health = await self._health()
            return {
                "ok": health.ok,
                "version": health.version,
                "model": health.model,
                "persona": health.persona,
            }
        if path.startswith("/v1/session/"):
            session_id = path[len("/v1/session/") :]
            cleared = await self._clear_session(session_id)
            return {"ok": True, "cleared": cleared}
        if path == "/v1/adapter/register":
            return await self._adapter_request("POST", path, payload)
        if path == "/v1/adapters":
            return await self._adapter_request("GET", path, None)
        if path.startswith("/v1/adapter/"):
            return await self._adapter_request("DELETE", path, None)
        raise BrainBadRequest(
            f"HTTP 传输不认识的路径: {path}（可用: POST /v1/chat、"
            f"GET /v1/health、DELETE /v1/session/{{id}}、"
            f"POST /v1/adapter/register、GET /v1/adapters、"
            f"DELETE /v1/adapter/{{id}}）"
        )

    # -- /v1/chat ---------------------------------------------------------- #

    async def _chat(self, payload: Mapping[str, Any]) -> ChatResult:
        session_id = str(payload.get("session_id", ""))
        return await self._request_with_retry(
            "POST", "/v1/chat", json_body=payload, session_id=session_id
        )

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
                    "Jarvis 拒绝请求（不重试）session=%s", session_id or "-"
                )
                raise
            except BrainProtocolError:
                # 响应结构不对：重发一次大概率还是不对。
                logger.error("Jarvis 响应结构非法（不重试）session=%s", session_id or "-")
                raise
            except (BrainUnavailable, BrainServerError) as exc:
                last_error = exc

            if attempt < attempts - 1:
                delay = self._backoff_for(attempt)
                logger.warning(
                    "Jarvis 调用失败（第 %d/%d 次），%.2fs 后重试 session=%s err=%s",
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
            "Jarvis 调用最终失败 session=%s attempts=%d err=%s",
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

    # -- /v1/health -------------------------------------------------------- #

    async def _health(self) -> HealthResult:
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

    # -- 适配器注册表（/v1/adapter*）---------------------------------------- #
    #
    # 三条路径单独分派，不走 `_request_with_retry`：那个循环的返回类型是
    # `ChatResult`，而这里要的是原始 dict。注册的失败语义也与对话不同 ——
    # 它**不该重试**（见 `registrar.AdapterRegistrar` 的文档：失败只 warn，
    # 下一个心跳周期自然会再试一次，那本身就是重试）。

    async def _adapter_request(
        self, method: str, path: str, payload: Mapping[str, Any] | None
    ) -> dict:
        """发一条注册表请求，把三类错误归一化成 ``Brain*`` 子类。"""
        session = self._get_session()
        url = f"{self._base_url}{path}"
        try:
            async with session.request(
                method, url, json=payload, timeout=self._timeout
            ) as resp:
                body = await resp.text()
                if resp.status >= 500:
                    raise BrainServerError(f"{method} {path} 失败 HTTP {resp.status}: {body[:200]}")
                if resp.status >= 400:
                    raise BrainBadRequest(f"{method} {path} 失败 HTTP {resp.status}: {body[:200]}")
                return dict(_parse_json(body, url))
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise BrainUnavailable(f"{method} {path} 失败 {url}: {exc}") from exc

    # -- DELETE /v1/session/{id} ------------------------------------------- #

    async def _clear_session(self, session_id: str) -> int:
        """``DELETE /v1/session/{id}``，返回清掉了多少轮历史。

        契约规定「不存在的会话返回 0 而不是 404」，所以这里把 404 也当 0 处理，
        让调用方不用区分「本来就没有」和「刚清完」。
        """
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

        **不重试**：这两个端点由用户的一次发言/一条回复直接触发，重试只会让
        「用户已经等得不耐烦」这件事更糟；上层（MediaProcessor / Pipeline）
        本来就有降级路径。这条选择写在各自的方法注释里。
        """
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
        # model 字段：Jarvis 侧目前忽略它（它有自己的 stt_model 配置），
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
        """
        session = self._get_session()
        url = f"{self._base_url}/v1/audio/speech"
        payload: dict[str, Any] = {"model": "tts-1", "input": text}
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


# --------------------------------------------------------------------------- #
# stdio 传输
# --------------------------------------------------------------------------- #

#: 与 ``jarvis-proto`` 的 ``PROTOCOL_VERSION`` 对齐。握手时比对，
#: 不匹配由对端回 ``error`` 帧（code 4002）。
PROTOCOL_VERSION = 1

#: 握手超时。起进程本身很快，10 秒还没 ready 说明对端根本没在听 stdin。
DEFAULT_HANDSHAKE_TIMEOUT = 10.0

#: 单行帧的读取上限。aiohttp 的默认是 64KiB，而一帧 ``Done`` 里可能带
#: 很长的 ``summary``；超限时 ``readline`` 抛 ``LimitOverrunError``，
#: 表现为「读到一半断流」，比超时更难查。
DEFAULT_STREAM_LIMIT = 4 * 1024 * 1024

#: 关闭子进程时的等待阶梯：先关 stdin（等于告诉对端 EOF），
#: 不理会就 terminate，再不理会就 kill。
DEFAULT_SHUTDOWN_TIMEOUT = 3.0


class StdioTransport(BrainTransport):
    """起一个 jarvis brain 子进程，走 stdio JSON Lines。

    为什么需要：单机部署不想开 HTTP 端口。
    代价：一个适配器进程只能连一个大脑，不能共享。

    协议
    ----
    帧定义直接照搬 ``jarvis-proto``（Rust 侧的唯一事实来源），
    每帧一行 JSON，``type`` 是判别键：

    - 连接 → ``hello``，对端回 ``ready``（带 ``exec_version``）
    - ``/v1/chat`` → ``chat``，等 ``chat_done``
    - ``DELETE /v1/session/{id}`` → ``cancel``，等 ``cancelled``
    - ``/v1/health`` → **本地断言**，不起进程也能答

    为什么是 ``chat`` 而不是 ``task``
    ----------------------------------
    ``task`` 的语义是「执行部去跑一个任务」：它有 ``annotation``（决策部写的
    批注）、``constraints``（硬约束）、``deadline_seconds``，而收帧的一方是
    **执行部** —— 它读到 ``task`` 就会去沙箱里跑命令。
    用户只是打了句「你好」，这不是任务。

    所以协议里有一对专门的对话帧：
    ``chat { request_id, session_id, text, audio? }`` →
    ``chat_done { request_id, text, executed, trace?, error? }``。
    大脑收到 ``chat`` 自己去决定「直接回答 / 调工具 / 转成任务」。

    为什么 `/v1/health` 走本地断言：stdio 的健康与否就是「进程还活着没」。
    为此发一帧再等一帧，等于把探活变成一个可以超时的网络操作 —— 探活本该
    是最便宜的那个调用。

    超时
    ----
    每个请求一个 ``timeout``（默认 ``timeout_seconds``）。超时后先给对端发
    ``cancel``（尽力而为），再抛 ``BrainUnavailable``。**等待中的 future
    必须被清掉**：不清的话，下一次同 ``request_id`` 的请求会撞上一个永远不
    resolve 的旧 future。

    已知限制
    --------
    对端必须是**实现了 stdin 请求循环**的大脑构建：``jarvis brain
    --serve-stdin``（或配置里 ``[brain] serve_stdin = true``）。
    不起那个开关的 ``jarvis brain`` 只做数据层初始化然后等 Ctrl-C，
    会表现为「握手超时」。
    """

    name = "stdio"

    def __init__(
        self,
        command: tuple[str, ...] | list[str] | str,
        *,
        timeout_seconds: float = DEFAULT_READ_TIMEOUT,
        connect_timeout_seconds: float = DEFAULT_CONNECT_TIMEOUT,
        handshake_timeout_seconds: float = DEFAULT_HANDSHAKE_TIMEOUT,
        stream_limit: int = DEFAULT_STREAM_LIMIT,
        shutdown_timeout_seconds: float = DEFAULT_SHUTDOWN_TIMEOUT,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
    ) -> None:
        if isinstance(command, str):
            # 允许配置里写成一行字符串。shlex 与 shell 同规则，引号里的空格不切。
            command = tuple(shlex.split(command))
        cmd = tuple(str(part) for part in command if str(part).strip())
        if not cmd:
            raise ValueError(
                "stdio 传输需要 command，例如 ('jarvis', 'brain', '--exec-cmd', "
                "'jarvis exec --cwd .')"
            )
        if timeout_seconds <= 0:
            raise ValueError(f"timeout_seconds 必须为正数，收到 {timeout_seconds}")

        self._command = cmd
        self._timeout = timeout_seconds
        self._connect_timeout = connect_timeout_seconds
        self._handshake_timeout = handshake_timeout_seconds
        self._stream_limit = stream_limit
        self._shutdown_timeout = shutdown_timeout_seconds
        self._env = dict(env) if env is not None else None
        self._cwd = cwd

        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._pending: dict[str, asyncio.Future[dict]] = {}
        self._write_lock = asyncio.Lock()
        self._ready: asyncio.Future[None] | None = None
        self._stderr_tail: deque[str] = deque(maxlen=8)
        self._failed: BrainUnavailable | None = None
        self._exec_version = ""

    # -- 生命周期 ---------------------------------------------------------- #

    async def connect(self) -> None:
        """起子进程并完成握手。**幂等**：活着就返回。"""
        if self._proc is not None and self._proc.returncode is None:
            return
        if self._failed is not None:
            # 一个已经死掉的 stdio 传输不自动重启：调用方看到的是「这条连法
            # 挂了」，重启是上层的决定（重启进程会丢掉大脑侧的会话状态）。
            raise self._failed

        exe = self._command[0]
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *self._command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self._env,
                cwd=self._cwd,
                limit=self._stream_limit,
            )
        except FileNotFoundError as exc:
            # 这里最容易踩的坑是「PATH 里有 jarvis，但 systemd 环境里没有」。
            # 错误消息必须带上具体命令名，否则只看到一句 FileNotFoundError。
            raise BrainUnavailable(
                f"stdio: 找不到可执行文件 {exe!r}（检查 PATH，"
                f"或在配置 core.jarvis.command 里写绝对路径）: {exc}"
            ) from exc
        except OSError as exc:
            raise BrainUnavailable(f"stdio: 启动子进程 {exe!r} 失败: {exc}") from exc

        loop = asyncio.get_running_loop()
        self._ready = loop.create_future()
        self._failed = None
        self._reader_task = loop.create_task(self._read_loop())
        self._stderr_task = loop.create_task(self._drain_stderr())

        try:
            await self._send_frame(
                {
                    "type": "hello",
                    "protocol_version": PROTOCOL_VERSION,
                    "brain_version": "jarvis-adapter/0.1.0",
                    "report_level": "stages",
                }
            )
            await asyncio.wait_for(
                asyncio.shield(self._ready), timeout=self._handshake_timeout
            )
        except asyncio.TimeoutError:
            await self.close()
            raise BrainUnavailable(
                f"stdio: 子进程 {exe!r} 在 {self._handshake_timeout}s 内没有回 "
                f"ready 帧{self._stderr_hint()}"
            ) from None
        except BrainError:
            await self.close()
            raise
        logger.info(
            "stdio 传输已连接 command=%s exec_version=%s",
            " ".join(self._command),
            self._exec_version or "?",
        )

    async def close(self) -> None:
        """关子进程。**幂等**：多调几次不报错。

        关闭阶梯：关 stdin（等于 EOF）→ 等 ``shutdown_timeout`` →
        terminate → 再等 1 秒 → kill。为什么不一上来就 kill：
        对端可能在刷盘（记忆库/人格库都是 SQLite），硬杀有机会留下半条记录。
        """
        proc, self._proc = self._proc, None
        reader, self._reader_task = self._reader_task, None
        stderr, self._stderr_task = self._stderr_task, None

        if proc is not None and proc.returncode is None:
            try:
                if proc.stdin is not None and not proc.stdin.is_closing():
                    proc.stdin.close()
            except Exception:  # pragma: no cover - 关闭路径不制造二次故障
                logger.debug("stdio: 关闭 stdin 失败", exc_info=True)
            try:
                await asyncio.wait_for(proc.wait(), timeout=self._shutdown_timeout)
            except asyncio.TimeoutError:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    proc.kill()
                    try:
                        await proc.wait()
                    except Exception:  # pragma: no cover
                        logger.debug("stdio: 等待 kill 失败", exc_info=True)

        for task in (reader, stderr):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass

        self._fail_pending(BrainUnavailable("stdio: 传输已关闭"))
        self._ready = None
        # 显式 close 之后允许重新 connect()：与 HTTP 传输「aclose 后还能再用」
        # 对齐。不清掉的话，读循环收尾时写下的 _failed 会让下一次请求
        # 直接报「子进程已退出」——而那是上一次的事。
        self._failed = None

    # -- 请求 -------------------------------------------------------------- #

    async def request(
        self, path: str, payload: dict, *, method: str = "POST"
    ) -> dict:
        """HTTP 形状 → 协议帧。"""
        if path == "/v1/health":
            # 本地断言：stdio 的「健康」就是「进程活着或还没起」。
            return {
                "ok": True,
                "version": self._exec_version or "stdio",
                "model": "stdio",
                "persona": "",
            }
        if path == "/v1/chat":
            return await self._chat(payload)
        if path.startswith("/v1/session/"):
            session_id = path[len("/v1/session/") :]
            return await self._cancel(session_id)
        if path.startswith("/v1/adapter"):
            # stdio 没有注册表：注册是 HTTP 层的能力。
            #
            # # 为什么这里不「静默成功」
            # ``stdio`` 传输下根本不存在「Nexus 服务端」这个东西 —— 大脑是
            # 本进程的子进程，没有 HTTP 路由表。此时若返回一个假的成功，
            # 注册表就永远显示「在线」，而那条路根本没人在看。
            # 抛出来，让上层按「注册不可用」处理（只 warn，见 registrar）。
            raise BrainBadRequest(
                f"stdio 传输不支持适配器注册（{path}）：注册表是 Nexus "
                f"HTTP 层的能力，请改用 transport = \"http\""
            )
        raise BrainBadRequest(
            f"stdio 传输不认识的路径: {path}（可用: POST /v1/chat、"
            f"GET /v1/health、DELETE /v1/session/{{id}}）"
        )

    async def _chat(self, payload: Mapping[str, Any]) -> dict:
        await self._ensure_alive()
        # request_id 而不是 task_id：这不是任务，是「用户说了一句话」。
        # 两套编号分开的理由见类文档「为什么是 chat 而不是 task」。
        request_id = uuid.uuid4().hex
        text = str(payload.get("text", ""))
        frame = {
            "type": "chat",
            "request_id": request_id,
            "session_id": str(payload.get("session_id", "")),
            "text": text,
            # 平台/用户只用于日志与将来的权限分级，大脑不据此做决策。
            # 缺省不带（帧按下述最小集发送）。
            "user_id": str(payload.get("user_id", "")),
            "platform": str(payload.get("platform", "")),
        }
        done = await self._round_trip(request_id, frame)
        reply = done.get("text", "")
        return {
            "reply": "" if reply is None else str(reply),
            # `chat_done` 直接给 executed —— 以前要从「有没有 artifacts」反推，
            # 那是 Task 帧的形状。现在大脑自己知道走没走执行部。
            "executed": bool(done.get("executed", False)),
            "task_id": done.get("task_id"),
            "elapsed_ms": _as_int(done.get("elapsed_ms"), 0),
            # trace 是大脑侧的一行摘要（stages/elapsed/cancelled），
            # 没执行时为 None。原样透出去给上层写日志。
            "trace": done.get("trace"),
        }

    async def _cancel(self, session_id: str) -> dict:
        """``DELETE /v1/session/{id}`` → ``cancel`` 帧。

        返回 ``cleared = 0``：stdio 协议里没有「清掉几轮」这个回报，
        编一个数字等于撒谎。调用方拿到 0 至少知道「没有可核实的计数」。
        """
        if not session_id.strip():
            raise BrainBadRequest("session_id 不能为空")
        await self._ensure_alive()
        # 用 session_id 当 task_id：Cancel 帧只需要一个能对上的标识，
        # 而 stdio 侧一个适配器进程只服务一个大脑，会话 id 天然唯一。
        frame = {
            "type": "cancel",
            "task_id": session_id,
            "reason": "adapter clear_session",
        }
        ack = await self._round_trip(session_id, frame)
        return {
            "ok": True,
            # 协议里没有「清掉几轮历史」这个回报，编一个数字等于撒谎。
            # 给 0 至少让调用方知道「没有可核实的计数」，而不是把 0 当真相。
            "cleared": 0,
            # 取消确认里带着「已经完成的阶段」—— 这些工作不该被当成没发生，
            # 原样透出去给上层记日志。
            "completed_stages": list(ack.get("completed_stages", []) or []),
        }

    async def _round_trip(self, key: str, frame: dict) -> dict:
        """发一帧、等这个 key 的终态帧。超时/进程死亡都在这里归一化。"""
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict] = loop.create_future()
        self._pending[key] = fut
        try:
            await self._send_frame(frame)
            return await asyncio.wait_for(fut, timeout=self._timeout)
        except asyncio.TimeoutError:
            raise BrainUnavailable(
                f"stdio: 请求超时（{self._timeout}s）key={key}"
                f"{self._stderr_hint()}"
            ) from None
        finally:
            # 无论成败都要摘掉：残留的 future 会让下一次同 key 的请求
            # 拿到一个已经取消的 future，表现为「莫名其妙立刻失败」。
            self._pending.pop(key, None)

    async def _ensure_alive(self) -> None:
        if self._failed is not None:
            raise self._failed
        if self._proc is None or self._proc.returncode is not None:
            await self.connect()

    # -- 收发 -------------------------------------------------------------- #

    async def _send_frame(self, frame: Mapping[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise BrainUnavailable("stdio: 子进程未启动或 stdin 已关闭")
        line = json.dumps(frame, ensure_ascii=False) + "\n"
        # 锁：``StreamWriter.write`` 本身只进缓冲区，但两次 write 之间如果
        # 被别的任务插进来，对端的行解析器会把两帧拼成一行。
        async with self._write_lock:
            try:
                proc.stdin.write(line.encode("utf-8"))
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError) as exc:
                raise BrainUnavailable(
                    f"stdio: 写入失败，子进程可能已退出{self._stderr_hint()}"
                ) from exc

    async def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:  # pragma: no cover - 构造保证
            return
        try:
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    frame = json.loads(text)
                except ValueError:
                    # 坏一行只丢这一行：stdout 里混进日志是常见事故，
                    # 不该让整条连接报废（这也是 JSON Lines 的初衷）。
                    logger.warning("stdio: 丢弃非 JSON 输出 %r", text[:200])
                    continue
                if isinstance(frame, Mapping):
                    self._handle_frame(frame)
                else:
                    logger.warning("stdio: 帧顶层不是对象 %r", text[:200])
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - 防御性
            logger.warning("stdio: 读循环异常退出: %s", exc)
        finally:
            await self._on_eof()

    async def _drain_stderr(self) -> None:
        """一直读 stderr。

        两个作用：一是**必须读**（管道写满后子进程会阻塞在写日志上，
        表现为「莫名其妙不响应」）；二是留最后几行，出错时贴给用户。
        """
        proc = self._proc
        if proc is None or proc.stderr is None:  # pragma: no cover
            return
        try:
            while True:
                raw = await proc.stderr.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip()
                if line:
                    self._stderr_tail.append(line)
                    logger.debug("stdio stderr: %s", line)
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover
            logger.debug("stdio: stderr 读循环异常", exc_info=True)

    def _stderr_hint(self) -> str:
        if not self._stderr_tail:
            return ""
        return "；子进程最后输出: " + " | ".join(list(self._stderr_tail)[-3:])

    def _handle_frame(self, frame: Mapping[str, Any]) -> None:
        ftype = str(frame.get("type", ""))
        if ftype == "ready":
            self._exec_version = str(frame.get("exec_version", ""))
            if self._ready is not None and not self._ready.done():
                self._ready.set_result(None)
            return
        if ftype == "error":
            code = _as_int(frame.get("code"), 0)
            message = str(frame.get("message", ""))
            # 4xxx 是「你发的东西不对」（协议/版本），5xxx 是对面自己出问题。
            exc_type = BrainBadRequest if 4000 <= code < 5000 else BrainServerError
            exc = exc_type(f"stdio 协议错误 code={code}: {message}")
            # 错误帧可能带 request_id（对话）或 task_id（任务）。
            # 两个都试：协议演进中两种编号都存在，只认一个会让错误帧
            # 变成「无主错误」被静默丢掉。
            key = str(frame.get("request_id") or frame.get("task_id") or "")
            fut = self._pending.get(key) if key else None
            if fut is not None and not fut.done():
                fut.set_exception(exc)
            elif self._ready is not None and not self._ready.done():
                self._ready.set_exception(exc)
            else:
                logger.error("stdio: 收到无主 error 帧 code=%s %s", code, message)
            return

        # 对话回复的关联键是 request_id；任务帧的关联键是 task_id。
        # 先看 request_id：它与 task_id 是两套编号（见类文档），
        # 混着查会让「某个 task_id 恰好等于另一个 request_id」时取错 future。
        key = str(frame.get("request_id") or frame.get("task_id") or "")
        fut = self._pending.get(key) if key else None

        if ftype == "ack":
            if not bool(frame.get("accepted", True)) and fut is not None and not fut.done():
                fut.set_exception(
                    BrainBadRequest(
                        f"stdio: 执行部拒单 task={key}: "
                        f"{frame.get('reason', '') or '未给原因'}"
                    )
                )
            return
        if ftype == "cancelled":
            if fut is not None and not fut.done():
                fut.set_result(
                    {
                        "ok": True,
                        "cleared": 0,
                        "completed_stages": list(frame.get("completed_stages", []) or []),
                    }
                )
            return
        if ftype == "chat_done":
            if fut is not None and not fut.done():
                # 一轮失败是**这一轮**的属性，不是连接级事件：
                # `error` 字段有值就抛异常，但连接继续可用（下一次请求会重连
                # 或直接复用）。
                err = frame.get("error")
                if err:
                    fut.set_exception(
                        BrainServerError(f"stdio: 本轮对话失败: {err}")
                    )
                else:
                    fut.set_result(dict(frame))
            return
        if ftype == "done":
            if fut is not None and not fut.done():
                if bool(frame.get("ok", False)):
                    fut.set_result(dict(frame))
                else:
                    fut.set_exception(
                        BrainServerError(
                            f"stdio: 任务失败 task={key}: "
                            f"{frame.get('error', '') or '执行部未给原因'}"
                        )
                    )
            return
        if ftype in {"stage", "output", "log"}:
            logger.debug("stdio 进度帧 %s: %s", ftype, frame)
            return
        logger.warning("stdio: 未知帧类型 %r", ftype)

    async def _on_eof(self) -> None:
        """对端关流（或进程退出）。把在途请求全部失败掉，绝不挂死。"""
        proc = self._proc
        rc: int | None = None
        if proc is not None:
            rc = proc.returncode
            if rc is None:
                try:
                    rc = await asyncio.wait_for(proc.wait(), timeout=2.0)
                except asyncio.TimeoutError:  # pragma: no cover - 罕见
                    rc = None
        exc = BrainUnavailable(
            f"stdio: 大脑子进程已退出（exit={rc}），在途请求无法完成"
            f"{self._stderr_hint()}"
        )
        self._failed = exc
        if self._ready is not None and not self._ready.done():
            self._ready.set_exception(exc)
        self._fail_pending(exc)

    def _fail_pending(self, exc: BrainError) -> None:
        pending, self._pending = self._pending, {}
        for fut in pending.values():
            if not fut.done():
                fut.set_exception(exc)


# --------------------------------------------------------------------------- #
# 注册表
# --------------------------------------------------------------------------- #

#: 名字 → 构造器。新增一种传输只改这里一行。
DEFAULT_TRANSPORT_FACTORIES: dict[str, Callable[..., BrainTransport]] = {
    "http": HttpTransport,
    "stdio": StdioTransport,
}


class TransportRegistry:
    """按名字构造传输。

    为什么是**注册表**而不是 ``if name == ...``：配置文件里写的是字符串，
    而「支持哪些字符串」这个清单要能被报错引用、被测试枚举、被插件扩展。
    一个 dict 就能同时满足三件事。
    """

    def __init__(
        self, factories: Mapping[str, Callable[..., BrainTransport]] | None = None
    ) -> None:
        self._factories: dict[str, Callable[..., BrainTransport]] = dict(
            DEFAULT_TRANSPORT_FACTORIES if factories is None else factories
        )

    def register(
        self,
        name: str,
        factory: Callable[..., BrainTransport],
        *,
        replace: bool = False,
    ) -> None:
        """登记一种传输。重名默认报错（静默覆盖最坑）。"""
        key = name.strip().lower()
        if not key:
            raise ValueError("传输名不能为空")
        if key in self._factories and not replace:
            raise ValueError(
                f"传输 {key!r} 已注册；要覆盖请传 replace=True"
            )
        self._factories[key] = factory

    def available(self) -> tuple[str, ...]:
        return tuple(sorted(self._factories))

    def create(self, name: str, **kwargs: Any) -> BrainTransport:
        """按名字造一个传输。未知名字报错时**列出可选项**。"""
        key = (name or "").strip().lower()
        factory = self._factories.get(key)
        if factory is None:
            raise ValueError(
                f"未知的传输 {name!r}，可选 {list(self.available())}"
            )
        return factory(**kwargs)


#: 模块级默认注册表。``build_transport`` 用它，也允许调用方自己 new 一个
#: 来注册自定义传输（比如将来的 Unix socket）。
DEFAULT_REGISTRY = TransportRegistry()


def build_transport(
    connection: Any,
    *,
    timeout_seconds: float = DEFAULT_READ_TIMEOUT,
    max_retries: int = 2,
    connect_timeout_seconds: float = DEFAULT_CONNECT_TIMEOUT,
    retry_backoff: tuple[float, ...] = DEFAULT_RETRY_BACKOFF,
    session: aiohttp.ClientSession | None = None,
) -> BrainTransport:
    """按配置里的 ``BrainConnection`` 造传输。

    参数用鸭子类型（``connection.transport`` / ``.base_url`` / ``.command``）
    而不是 import ``config.BrainConnection``：config 会 import 本模块的
    常量，反向再 import 就成环了。协议只需要三个属性，写死类型反而更脆。
    """
    name = str(getattr(connection, "transport", "http") or "http").strip().lower()
    if name not in DEFAULT_REGISTRY.available():
        # 走注册表拿统一措辞（含可选项列表），避免两处报错文案漂移。
        return DEFAULT_REGISTRY.create(name)
    if name == "http":
        return DEFAULT_REGISTRY.create(
            "http",
            base_url=str(getattr(connection, "base_url", "")),
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            connect_timeout_seconds=connect_timeout_seconds,
            retry_backoff=retry_backoff,
            session=session,
        )
    return DEFAULT_REGISTRY.create(
        "stdio",
        command=tuple(getattr(connection, "command", ()) or ()),
        timeout_seconds=timeout_seconds,
        connect_timeout_seconds=connect_timeout_seconds,
    )


# --------------------------------------------------------------------------- #
# 解析辅助
# --------------------------------------------------------------------------- #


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
    且能被 JSON 解析（Jarvis 侧 Rust 实现的 ``detect_shape`` 就是这个规则，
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
    "DEFAULT_AUDIO_MIME",
    "DEFAULT_AUDIO_TIMEOUT",
    "DEFAULT_CONNECT_TIMEOUT",
    "DEFAULT_HANDSHAKE_TIMEOUT",
    "DEFAULT_READ_TIMEOUT",
    "DEFAULT_REGISTRY",
    "DEFAULT_RETRY_BACKOFF",
    "DEFAULT_SHUTDOWN_TIMEOUT",
    "DEFAULT_STREAM_LIMIT",
    "DEFAULT_TRANSPORT_FACTORIES",
    "MAX_TRANSCRIBE_BYTES",
    "MIN_AUDIO_OUTPUT_BYTES",
    "PROTOCOL_VERSION",
    "BrainTransport",
    "ChatResult",
    "HealthResult",
    "HttpTransport",
    "StdioTransport",
    "TransportRegistry",
    "build_transport",
    "mime_for_audio",
]
