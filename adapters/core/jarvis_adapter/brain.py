"""Jarvis 客户端：``POST /v1/chat`` / ``GET /v1/health`` / ``DELETE /v1/session/{id}``
外加语音两件套：``POST /v1/audio/transcriptions`` / ``POST /v1/audio/speech``。

改造说明（传输可插拔）
----------------------
这个文件以前既管「怎么连」又管「协议长什么样」。现在「怎么连」被抽到
:mod:`jarvis_adapter.transport`，这里只剩**协议与本地校验**：

.. code-block:: text

    BrainClient.chat(...)  ──校验+组包──►  transport.request("/v1/chat", {...})
    BrainClient.health()   ──────────────►  transport.request("/v1/health", {})
    BrainClient.clear_...  ──────────────►  transport.request("/v1/session/{id}", {})

为什么这样切：单机部署不想开 HTTP 端口，「换条连法」不该动管线代码；
而 ``session_id`` 不能为空、空音频不发、4xx 不重试这些**与连法无关**的
规矩必须只有一份。前者归传输，后者留在这里。

**向后兼容是硬约束**：``BrainClient(base_url="http://...")`` 必须照旧工作，
现有调用点一行都不用改。所以 ``base_url`` 仍是第一个位置参数，
只在没给 ``transport`` 时才有意义。

三层异常归一
------------
- 4xx → ``BrainBadRequest``（请求本身不合契约，**不重试**）
- 5xx → ``BrainServerError``（对面自己出问题，可重试）
- 连不上 / 超时 → ``BrainUnavailable``
- 2xx 但结构不对 → ``BrainProtocolError``（**不重试**）

从调用方视角，「Jarvis 三分钟没回」和「Jarvis 端口没开」是同一件事：这次没拿到
结果，可以重试，也可以降级成「这条不回」。拆成两个类只会让上层多写一个
``except``，还容易漏。

超时为什么是「连接 5 秒 + 读 180 秒」而不是 total
-------------------------------------------------
``total`` 会把「连接 + 传输 + 模型思考」全算进去，一个 3 分钟的工具调用必然被
误杀。这是本项目踩过最深的坑。具体实现见 :class:`transport.HttpTransport`。

语音两个端点为什么单独一套超时
------------------------------
转写和合成是**纯 I/O + 上游推理**，没有工具调用那种几分钟的思考。
用 180 秒 ``sock_read`` 会让「上游卡死」的表现变成「用户等了 3 分钟才收到一句
转写失败」。所以这两个方法接受自己的 ``timeout`` 参数（默认 60s）。

超时用 ``wait_for`` 的代价：它取消的是协程，底层连接会被 aiohttp 自己回收，
所以不会泄漏。**不要**在 ``except TimeoutError`` 里再手动 close response。
"""

from __future__ import annotations

import logging
from typing import Any, Mapping

import aiohttp

from .errors import BrainBadRequest
from .transport import (
    DEFAULT_AUDIO_MIME,
    DEFAULT_AUDIO_TIMEOUT,
    DEFAULT_CONNECT_TIMEOUT,
    DEFAULT_READ_TIMEOUT,
    DEFAULT_RETRY_BACKOFF,
    MAX_TRANSCRIBE_BYTES,
    MIN_AUDIO_OUTPUT_BYTES,
    BrainTransport,
    ChatResult,
    HealthResult,
    HttpTransport,
    StdioTransport,
    TransportRegistry,
    build_transport,
    mime_for_audio,
)

__all__ = [
    "DEFAULT_AUDIO_TIMEOUT",
    "DEFAULT_AUDIO_MIME",
    "DEFAULT_CONNECT_TIMEOUT",
    "DEFAULT_READ_TIMEOUT",
    "DEFAULT_RETRY_BACKOFF",
    "MAX_TRANSCRIBE_BYTES",
    "MIN_AUDIO_OUTPUT_BYTES",
    "BrainClient",
    "BrainTransport",
    "ChatResult",
    "HealthResult",
    "HttpTransport",
    "StdioTransport",
    "TransportRegistry",
    "build_transport",
    "mime_for_audio",
]


class BrainClient:
    """带重试与分离超时的 Jarvis 客户端。

    两种构造方式：

    .. code-block:: python

        # 1. 老写法（向后兼容，内部建 HttpTransport）
        BrainClient("http://127.0.0.1:8787", timeout_seconds=180)

        # 2. 新写法：自己给传输
        BrainClient(transport=StdioTransport(("jarvis", "brain", ...)))

    生命周期：用完 ``await client.aclose()``。``aclose()`` 可重复调用
    （内部把传输关掉），这样 ``finally`` 里兜一次也不会炸。
    """

    def __init__(
        self,
        base_url: str | None = None,
        timeout_seconds: float = DEFAULT_READ_TIMEOUT,
        max_retries: int = 2,
        *,
        transport: BrainTransport | None = None,
        connect_timeout_seconds: float = DEFAULT_CONNECT_TIMEOUT,
        retry_backoff: tuple[float, ...] = DEFAULT_RETRY_BACKOFF,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        # 校验放在最前面：哪怕调用方给了自定义传输，参数写错也该立刻炸，
        # 而不是等到第一次请求才暴露。
        if timeout_seconds <= 0:
            raise ValueError(f"timeout_seconds 必须为正数，收到 {timeout_seconds}")
        if max_retries < 0:
            raise ValueError(f"max_retries 不能为负，收到 {max_retries}")

        if transport is None:
            if base_url is None:
                raise ValueError("必须给 base_url 或 transport")
            if not base_url:
                raise ValueError("base_url 不能为空")
            transport = HttpTransport(
                base_url,
                timeout_seconds=timeout_seconds,
                max_retries=max_retries,
                connect_timeout_seconds=connect_timeout_seconds,
                retry_backoff=retry_backoff,
                session=session,
            )
        elif base_url is not None and base_url:
            # 两个都给：以 transport 为准，但别静默丢掉 base_url —— 那多半是
            # 调用方以为换了传输、其实还在打老地址。给一条 WARNING 就够。
            logging.getLogger(__name__).warning(
                "BrainClient 同时收到 base_url=%r 与 transport=%s，以 transport 为准",
                base_url,
                type(transport).__name__,
            )

        self._transport = transport
        self._timeout = timeout_seconds
        self._max_retries = max_retries

    # -- 生命周期 ---------------------------------------------------------- #

    @property
    def transport(self) -> BrainTransport:
        """当前传输。诊断与测试要能看到底下的实现。"""
        return self._transport

    async def aclose(self) -> None:
        """关传输。**幂等**：多调几次不报错。"""
        await self._transport.close()

    async def __aenter__(self) -> "BrainClient":
        await self._transport.connect()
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
        group_id: str = "",
    ) -> ChatResult:
        """调 ``POST /v1/chat``。

        抛出：``BrainUnavailable`` / ``BrainBadRequest`` / ``BrainServerError``
        / ``BrainProtocolError``。调用方（框架主流程）负责把这些翻译成
        「这条不回」并记日志。

        重试策略在传输里（HTTP 传输 5xx/网络错误重试，4xx 不重试）。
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
        # 群 id 只在群聊时才有值。**不传**的语义是「不知道」，
        # 而不是「空字符串是个群」—— 空值就从 payload 里省掉，
        # 让内核那边 `#[serde(default)]` 生效。见 `TurnIdentity` 的文档：
        # 内核不从 `session_id` 里猜哪一段是群，因为猜错会让按群白黑名单
        # 把私聊当成群（误 ban）或把群当成私聊（绕过限制）。
        if group_id:
            payload["group_id"] = str(group_id)
        data = await self._transport.request("/v1/chat", payload)
        return ChatResult.from_payload(data)

    async def health(self) -> HealthResult:
        """探活。**不重试**——这是探活，失败了调用方自然知道。

        但会做一次「网络错误 → ``BrainUnavailable``」的归一化，
        这样启动自检只要 ``except BrainError`` 一种写法。

        stdio 传输的探活是**本地断言**（进程活着即可），不起进程也能答。
        """
        data = await self._transport.request("/v1/health", {}, method="GET")
        return HealthResult.from_payload(data)

    async def clear_session(self, session_id: str) -> int:
        """``DELETE /v1/session/{id}``，返回清掉了多少轮历史。

        契约规定「不存在的会话返回 0 而不是 404」，所以这里把 404 也当 0 处理，
        让调用方不用区分「本来就没有」和「刚清完」。
        """
        if not session_id.strip():
            raise BrainBadRequest("session_id 不能为空")

        data = await self._transport.request(
            f"/v1/session/{session_id}", {}, method="DELETE"
        )
        try:
            return int(data.get("cleared", 0))
        except (TypeError, ValueError):
            return 0

    # -- 适配器注册表 ------------------------------------------------------ #
    #
    # 为什么这三件事放在 ``BrainClient`` 而不是 registrar 里直接用传输：
    # 「注册表协议长什么样」与「怎么连」是两件事（见模块头）。registrar 只管
    # 节奏与失败策略，线路形状留在这里 —— 将来换端口 / 加字段只需改一处。
    #
    # **不重试**：注册是周期性的，下一次心跳本身就是重试。在这里再叠一层
    # 退避只会让「Nexus 没起」时的启动日志多出十几行噪音。

    async def register_adapter(self, payload: Mapping[str, Any]) -> dict:
        """``POST /v1/adapter/register``。

        返回服务端落表之后的完整记录，其中 ``heartbeat_interval_secs`` 与
        ``liveness_ttl_ms`` 是**服务端说了算**的两个节奏参数 —— 适配器不该
        自己写死（见 registrar 的文档）。

        抛出 ``BrainError`` 子类；**调用方必须接住**（Nexus 可能没起）。
        """
        if not str(payload.get("id", "")).strip():
            # 本地能判的错，不要发出去换一个 400。
            raise BrainBadRequest("register_adapter: id 不能为空")
        return await self._transport.request("/v1/adapter/register", dict(payload))

    async def unregister_adapter(self, adapter_id: str) -> bool:
        """``DELETE /v1/adapter/{id}``，返回「服务端本来是否有这条」。

        不存在的 id 由服务端回 ``removed: false``（不是 404），这里照实转达。
        """
        if not adapter_id.strip():
            raise BrainBadRequest("unregister_adapter: adapter_id 不能为空")
        data = await self._transport.request(
            f"/v1/adapter/{adapter_id}", {}, method="DELETE"
        )
        return bool(data.get("removed", False))

    async def list_adapters(self) -> list[dict]:
        """``GET /v1/adapters``，返回在线适配器列表（原始 dict）。

        保持原始 dict 而不是转成 dataclass：这个端点**只给诊断用**
        （运维 curl、`--list-plugins` 之外的排查）。给它定义结构化类型会
        让「服务端加了一个字段」变成适配器侧的一次发版。
        """
        data = await self._transport.request("/v1/adapters", {}, method="GET")
        adapters = data.get("adapters", [])
        return [a for a in adapters if isinstance(a, Mapping)]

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

        调用方（:class:`~jarvis_adapter.media.MediaProcessor`）**必须**接住这些
        并把消息降级成「转写失败」，不能让一条语音把整轮对话拖死。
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

        return await self._transport.transcribe(
            audio, filename, language, timeout=timeout
        )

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
        """
        content = (text or "").strip()
        if not content:
            raise BrainBadRequest("synthesize: text 不能为空")
        if timeout <= 0:
            raise ValueError(f"synthesize: timeout 必须为正数，收到 {timeout}")

        return await self._transport.synthesize(
            content, voice, timeout=timeout
        )


#: 从配置造 ``BrainClient``。stdio 配置没写 command 时在这里就炸，
#: 而不是等到第一条消息才发现大脑连不上。
def client_from_connection(
    connection: object,
    **kwargs: object,
) -> BrainClient:
    """按 ``BrainConnection`` 造一个 ``BrainClient``。

    参数取 ``transport`` / ``base_url`` / ``command``，用鸭子类型是为了
    避免 ``config`` ↔ ``transport`` 的循环 import。
    """
    if getattr(connection, "transport", "http") == "stdio" and not tuple(
        getattr(connection, "command", ()) or ()
    ):
        raise ValueError(
            "core.jarvis.transport = \"stdio\" 时必须给 command，"
            "例如 [\"jarvis\", \"brain\", \"--exec-cmd\", \"jarvis exec --cwd .\"]"
        )
    transport = build_transport(connection, **kwargs)  # type: ignore[arg-type]
    return BrainClient(transport=transport)
