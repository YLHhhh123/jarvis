"""媒体加工：把「用户发了个语音」变成「用户说了什么」。

职责边界
--------
这个模块**只做一件事**：读附件 → 调 Jarvis → 把结果拼回 ``text``。
它不判断「要不要回」（Router 的事）、不碰会话（Session 的事）、不发消息
（Plugin 的事）。

为什么这一层必须存在
--------------------
骨架期所有插件对媒体的处理都是占位符::

    语音 → "[语音]"
    图片 → "[图片]"

Jarvis 收到的是三个字，它根本不知道用户说了什么。语音助手场景下这是致命的：
用户对着手机讲了一段话，bot 回一句「你发的语音我听不到」——那还不如不做。

补上这一层之后，链路上多了一次「语音 → 文本」的转换，模型看到的才是内容。

关键设计：**失败不中断**
------------------------
转写是一条「很可能失败」的外部调用：上游没配 STT、音频格式不认、网络抖了、
用户发的是 30 秒的静音。任何一种失败都**不能**让整条消息消失——用户会以为
bot 死了。

所以 :meth:`MediaProcessor.enrich` 的契约是「**永远返回一条消息**」：

- 转写成功 → ``text`` 里是 ``[语音] 用户说的话``
- 转写失败 → ``text`` 里是 ``[语音]（转写失败）``
- 太大 → ``text`` 里是 ``[语音（过大）]``
- 关闭 → ``text`` 原样返回

模型看到「（转写失败）」也知道该回应什么（"我这边没听清，能再说一遍吗"），
比一条被吞掉的消息好得多。

为什么保留 ``[语音]`` 前缀
--------------------------
两个理由：

1. **让模型知道这是转述**。转写有错字、有断句问题，模型不该把它当作用户的
   原话逐字复述。``[语音]`` 是一个明确的「这是听写结果」的标记。
2. **向后兼容**。老插件在 ``text`` 里已经写了 ``[语音]``。如果这里不加前缀，
   新老插件产生的文本形状会不一样，提示词和测试都得改。

多个语音怎么办
--------------
一条消息里可能有多个语音段（QQ 支持连发）。这里**并发**转写，但结果
**严格按出现顺序**落位：

    [语音] 第一段话 [语音] 第二段话

为什么并发：一条消息里 2~3 段语音时，顺序 await 的延迟是 N × 单段延迟。
用户刚发完一长串语音本来就在等，叠加起来很容易超过 30 秒。

为什么并发不会打乱顺序：``asyncio.gather`` 返回的列表**与输入顺序一一对应**，
与哪个先完成无关。这是 gather 的契约，不是运气。

为什么不是「合并成一个音频再一次转写」：那需要音频拼接（重采样、容器合并），
是个独立的、容易出错的大工程。而且分开转写保住了「第几段说了什么」的顺序，
模型理解长对话时更有用。

并发度上限
----------
不额外加 semaphore：一条消息的语音段数天然很少（实测 1~3），而且
``Pipeline`` 的全局 ``Semaphore(max_concurrency)`` 已经在会话层面限流。
为「一条消息里 10 段语音」这种边缘情况再加一层闸门，只会让正常路径多一次
调度。如果将来真遇到，在 :meth:`_transcribe_all` 里套一个 semaphore 即可，
接口不用动。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Sequence

import aiohttp

from .brain import MAX_TRANSCRIBE_BYTES, BrainClient
from .errors import BrainError
from .message import IncomingMessage, MediaAttachment

logger = logging.getLogger(__name__)

#: 转写文本的固定前缀。见模块注释「为什么保留 ``[语音]`` 前缀」。
VOICE_PREFIX = "[语音]"

#: 转写失败时的标记。跟着前缀一起进 ``text``。
VOICE_FAILED_TAG = "（转写失败）"

#: 音频超限时的标记。整个 ``[语音]`` 被替换成它（不必再说"转写失败"，
#: 根本就没试）。
VOICE_TOO_LARGE_TAG = "[语音（过大）]"

#: 下载附件时的超时（秒）。比转写短：下载是纯 I/O，一个直链 30 秒还下不完
#: 基本就是死了（QQ 的临时链接偶尔会返回一个挂起的连接）。
DEFAULT_DOWNLOAD_TIMEOUT = 20.0


@dataclass(slots=True)
class MediaStats:
    """媒体处理计数。排障时一行能回答「语音到底有没有在工作」。"""

    messages: int = 0
    """经过 ``enrich`` 的消息数。"""

    transcribed: int = 0
    """成功转写的语音条数。"""

    failed: int = 0
    """转写失败的语音条数（含超时、上游 4xx/5xx）。"""

    too_large: int = 0
    """因超限被跳过的语音条数。"""

    downloaded: int = 0
    """从 URL 拉下来的附件数。"""

    download_failed: int = 0
    """下载失败的附件数。"""

    def describe(self) -> str:
        return (
            f"messages={self.messages} transcribed={self.transcribed} "
            f"failed={self.failed} too_large={self.too_large} "
            f"downloaded={self.downloaded} download_failed={self.download_failed}"
        )


class MediaProcessor:
    """把媒体消息变成 Jarvis 能理解的文本。

    语音：调 Jarvis 的 ``/v1/audio/transcriptions`` 转文字。
    图片：**不处理**（多模态是大脑层的事，框架只负责把附件带过去）。

    用法::

        processor = MediaProcessor(brain)
        enriched = await processor.enrich(msg)
        # enriched.text 里已经有转写结果了

    线程/协程安全：实例无状态（``stats`` 除外，那是计数器，多协程自增
    在 CPython 下是安全的），可以多个插件共用。
    """

    def __init__(
        self,
        brain: BrainClient,
        *,
        enabled: bool = True,
        max_audio_bytes: int = MAX_TRANSCRIBE_BYTES,
        timeout_seconds: float = 60.0,
        language: str | None = None,
        download_timeout_seconds: float = DEFAULT_DOWNLOAD_TIMEOUT,
    ) -> None:
        if max_audio_bytes <= 0:
            raise ValueError(f"max_audio_bytes 必须为正数，收到 {max_audio_bytes}")
        if timeout_seconds <= 0:
            raise ValueError(f"timeout_seconds 必须为正数，收到 {timeout_seconds}")
        if download_timeout_seconds <= 0:
            raise ValueError(
                f"download_timeout_seconds 必须为正数，收到 {download_timeout_seconds}"
            )
        self._brain = brain
        self._enabled = enabled
        self._max_audio_bytes = max_audio_bytes
        self._timeout = timeout_seconds
        self._language = (language or "").strip() or None
        self._download_timeout = download_timeout_seconds
        self.stats = MediaStats()

    # -- 只读属性（日志/自检用） ------------------------------------------- #

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def max_audio_bytes(self) -> int:
        return self._max_audio_bytes

    @property
    def timeout_seconds(self) -> float:
        return self._timeout

    @property
    def language(self) -> str | None:
        return self._language

    # -- 主入口 ------------------------------------------------------------ #

    async def enrich(self, msg: IncomingMessage) -> IncomingMessage:
        """返回处理后的消息。**永远不抛异常**（``CancelledError`` 除外）。

        - 有关 audio 附件 → 转写 → 文本拼进 ``msg.text``
        - 转写失败 → 保留占位符，加一句「（转写失败）」
        - 无 audio → 原样返回（同一个对象，不做无谓拷贝）
        """
        self.stats.messages += 1

        if not self._enabled:
            # 关掉时连「有没有语音」都不看：这让 --check-config 之类的
            # 路径完全不碰网络，也让「先关掉语音跑通链路」成为一个可行步骤。
            return msg

        audios = msg.attachments_of("audio")
        if not audios:
            return msg

        try:
            pieces = await self._transcribe_all(audios)
        except asyncio.CancelledError:
            raise
        except Exception:
            # 兜底：正常路径里 _transcribe_all 已经吞掉了所有失败，
            # 走到这里说明是代码 bug（比如附件字段类型不对）。
            # 记下来但**不能让消息消失**。
            logger.exception(
                "语音转写出现未预期异常 channel=%s（消息照常处理）", msg.channel_id
            )
            pieces = [f"{VOICE_PREFIX}{VOICE_FAILED_TAG}" for _ in audios]

        new_text = _merge_text(msg.text, pieces)
        if new_text == msg.text:
            return msg
        return msg.replace_text(new_text)

    # -- 内部 -------------------------------------------------------------- #

    async def _transcribe_all(
        self, audios: Sequence[MediaAttachment]
    ) -> list[str]:
        """并发转写，返回每一条对应的文本片段（与输入一一对应、顺序一致）。

        ``asyncio.gather`` 保证结果顺序等于输入顺序，与完成先后无关。
        单条失败由 :meth:`_transcribe_one` 自己吞掉（返回失败标记），
        所以这里不会因为一条坏语音把整条消息的转写全丢掉。
        """
        if len(audios) == 1:
            # 单条时直接 await：省掉 gather 的一次事件循环往返。
            # 这条分支在真实流量里占绝大多数，值得为它写一行。
            return [await self._transcribe_one(audios[0], 0, 1)]
        return list(
            await asyncio.gather(
                *(self._transcribe_one(att, i, len(audios)) for i, att in enumerate(audios))
            )
        )

    async def _transcribe_one(
        self, att: MediaAttachment, idx: int, total: int
    ) -> str:
        """转写一条语音，返回要拼进 ``text`` 的片段。**不抛异常**。"""
        audio = await self._resolve_bytes(att)
        if audio is None:
            # 拿不到字节（没 url 也没 data，或下载失败）。
            # 与「转写失败」分开说：「拿不到」时重试同一条消息是有意义的，
            # 而「转写失败」重试大概率还是失败——日志里要能区分。
            logger.warning(
                "语音附件拿不到字节 idx=%d/%d key=%s url=%s",
                idx + 1,
                total,
                att.key or "-",
                "有" if att.url else "无",
            )
            self.stats.failed += 1
            return f"{VOICE_PREFIX}{VOICE_FAILED_TAG}"

        if len(audio) > self._max_audio_bytes:
            logger.info(
                "语音超过上限，跳过转写 idx=%d/%d size=%d limit=%d",
                idx + 1,
                total,
                len(audio),
                self._max_audio_bytes,
            )
            self.stats.too_large += 1
            # 这里不拼 VOICE_PREFIX：标记本身就带 ``[语音``，再叠一层会变成
            # ``[语音] [语音（过大）]``，读起来像两条语音。
            return VOICE_TOO_LARGE_TAG

        filename = att.filename or _default_filename(att)
        try:
            text = await asyncio.wait_for(
                self._brain.transcribe(audio, filename, self._language),
                timeout=self._timeout,
            )
        except asyncio.TimeoutError:
            # ``BrainClient.transcribe`` 内部已经有自己的 timeout，但那是
            # aiohttp 的请求超时；这里再包一层 ``wait_for`` 是防线——
            # 万一是 DNS 解析卡住这种 aiohttp 不接管的情况，仍然要有上界。
            logger.warning(
                "语音转写超时 idx=%d/%d timeout=%.0fs",
                idx + 1,
                total,
                self._timeout,
            )
            self.stats.failed += 1
            return f"{VOICE_PREFIX}{VOICE_FAILED_TAG}"
        except BrainError as exc:
            # 上游 4xx/5xx/协议不对：都是「这段音频这次转不出来」。
            logger.warning(
                "语音转写失败 idx=%d/%d: %s", idx + 1, total, exc
            )
            self.stats.failed += 1
            return f"{VOICE_PREFIX}{VOICE_FAILED_TAG}"
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("语音转写未预期异常 idx=%d/%d", idx + 1, total)
            self.stats.failed += 1
            return f"{VOICE_PREFIX}{VOICE_FAILED_TAG}"

        cleaned = (text or "").strip()
        if not cleaned:
            # BrainClient 已经拦了空文本，这里再兜一次：将来换实现时不能
            # 让一条空转写把 ``[语音]`` 变成 ``[语音] ``（看起来像成功了）。
            logger.warning("语音转写返回空文本 idx=%d/%d", idx + 1, total)
            self.stats.failed += 1
            return f"{VOICE_PREFIX}{VOICE_FAILED_TAG}"

        self.stats.transcribed += 1
        logger.info(
            "语音转写完成 idx=%d/%d chars=%d", idx + 1, total, len(cleaned)
        )
        return f"{VOICE_PREFIX} {cleaned}"

    async def _resolve_bytes(self, att: MediaAttachment) -> bytes | None:
        """拿到附件的字节。插件给了 ``data`` 就直接用，否则下载 ``url``。

        返回 ``None`` 表示拿不到（没有 url、下载失败、超时）。
        """
        if att.has_bytes:
            return att.data
        if not att.url:
            return None

        try:
            # **必须带 trust_env** —— aiohttp 的 ClientSession 默认不读 HTTP_PROXY。
            # 在必须走代理才能出网的环境里（WSL 走宿主代理、企业内网），
            # 默认行为只会得到语焉不详的 TimeoutError：语音/图片附件永远下不下来。
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self._download_timeout),
                trust_env=True,
            ) as session:
                async with session.get(att.url) as resp:
                    if resp.status >= 400:
                        logger.warning(
                            "下载语音失败 HTTP %s key=%s",
                            resp.status,
                            att.key or "-",
                        )
                        self.stats.download_failed += 1
                        return None
                    data = await resp.read()
        except asyncio.CancelledError:
            raise
        except (asyncio.TimeoutError, aiohttp.ClientError) as exc:
            logger.warning("下载语音失败 key=%s: %s", att.key or "-", exc)
            self.stats.download_failed += 1
            return None
        except Exception:
            logger.exception("下载语音未预期异常 key=%s", att.key or "-")
            self.stats.download_failed += 1
            return None

        self.stats.downloaded += 1
        if not data:
            logger.warning("下载到的语音是空字节 key=%s", att.key or "-")
            return None
        return data


def _default_filename(att: MediaAttachment) -> str:
    """没有文件名时给一个带扩展名的默认名。

    扩展名从 ``content_type`` 反推：上游靠扩展名 + Content-Type 双判容器，
    两者都给才稳。反推不出来就用 ``audio.wav``（最宽容的容器）。
    """
    ct = (att.content_type or "").strip().lower()
    ext = ""
    if ct.startswith("audio/"):
        subtype = ct.split("/", 1)[1].split(";", 1)[0].strip()
        # 只收字母数字：``audio/x-wav`` 这种子类型里带中划线，直接用会得到
        # 一个奇怪的扩展名，反而让上游判错。
        ext = "".join(ch for ch in subtype if ch.isalnum())
    return f"audio.{ext or 'wav'}"


def _merge_text(original: str, pieces: Sequence[str]) -> str:
    """把转写片段拼回原文。

    规则：**一段语音替换一个 ``[语音]`` 占位符**，多出来的追加到末尾。

    为什么逐段替换而不是「全部追加」：一条消息可能是
    ``"看这个 [语音] 然后呢 [语音]"``，把转写结果全塞到末尾会让语义错位
    （模型会以为用户在最后说了两件事）。逐段替换保住了「第几段话在哪个位置」。

    为什么多出来的追加而不是丢弃：替换是基于占位符计数的，插件可能没写占位符
    （新插件只填 attachments 不写 text），那时所有片段都得追加，否则转写结果
    就白做了。
    """
    remaining = list(pieces)
    out: list[str] = []
    idx = 0
    text = original or ""

    while idx < len(text):
        pos = text.find(VOICE_PREFIX, idx)
        if pos < 0:
            out.append(text[idx:])
            break
        out.append(text[idx:pos])
        if remaining:
            # 这一处占位符被转写结果替换掉
            out.append(remaining.pop(0))
        else:
            # 片段用完了：保留原占位符（例如插件写了 3 个 [语音]
            # 但只填了 2 条附件——不该凭空吞掉用户看得到的东西）
            out.append(VOICE_PREFIX)
        idx = pos + len(VOICE_PREFIX)

    head = "".join(out)
    if remaining:
        # 还有没被消费的片段：追加，用空格分隔，避免和前文粘在一起
        extra = " ".join(remaining)
        head = f"{head} {extra}" if head.strip() else extra
    return head


__all__ = [
    "DEFAULT_DOWNLOAD_TIMEOUT",
    "MediaProcessor",
    "MediaStats",
    "VOICE_FAILED_TAG",
    "VOICE_PREFIX",
    "VOICE_TOO_LARGE_TAG",
]
