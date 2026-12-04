"""消息分发核心：决定「处理不处理」→ 调 Jarvis → 把回复发回 QQ。

这个模块是唯一有副作用的业务层。为了让 ``tests/test_dispatcher.py`` 能在
不连 QQ、不连 Jarvis 的前提下把时序测准，它对外只依赖两个**可替换的端口**：

- :class:`MessageSender` —— 发消息（生产实现是 aiocqhttp 的 ``bot.send_msg``）
- :class:`ChatBackend`   —— 调模型（生产实现是 ``JarvisClient.chat``）

并发模型（为什么这么设计）
--------------------------
1. **同一 session 串行**：两轮对话交错会让 Jarvis 的会话历史乱掉。比如用户连发
   「我叫什么」「我刚才说了什么」，如果并发进 Jarvis，第二问可能在第一问写入
   历史之前就被处理，模型就会答「你没说过」。
   实现：``dict[session_id, asyncio.Lock]``，同一个 lock 内串行。

2. **不同 session 并行**：A 群在等 Jarvis 的 60 秒长任务时，B 群的私聊不该被
   堵住。所以锁是按 session 分的，不是全局锁。

3. **全局并发上限**：即使 session 各不相同，也不能无限往上堆 —— Jarvis 背后是
   一个模型，堆到 200 个并发只会让所有人都超时。用 ``asyncio.Semaphore``
   做「排队」而不是「拒绝」：超了就等着，用户宁可慢一点也不要收不到回话。

4. **锁的清理**：session 锁在没人持有且没有等待者时被移除，否则跑一个月会
   攒下几万个空 Lock。用引用计数比周期性扫描简单且不会误删正在用的锁。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Mapping, Protocol, Sequence

from .config import BehaviorConfig
from .jarvis_client import ChatResult, JarvisError
from .onebot import (
    ParsedMessage,
    format_group_line,
    is_group_message,
    is_private_message,
    is_message_event,
    normalize_segments,
    segments_to_text,
    sender_display_name,
)
from .session import SessionId, SessionIdCache

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# 端口（可替换的依赖）
# --------------------------------------------------------------------------- #


class MessageSender(Protocol):
    """把文本发回 QQ。生产实现包一层 aiocqhttp，测试实现记录调用。

    ``self_id`` 必须传：多账号场景下一条消息该从哪条 WS 连接发出，只能靠
    QQ 号区分。aiocqhttp 的 ``call_action`` 在没有 ``self_id`` 且存在多条
    API 连接时会直接抛 ``ApiNotAvailable``。
    """

    async def send_group(
        self, group_id: int, text: str, self_id: int | None = None
    ) -> None: ...

    async def send_private(
        self, user_id: int, text: str, self_id: int | None = None
    ) -> None: ...


class ChatBackend(Protocol):
    """调 Jarvis。生产实现是 ``JarvisClient``。"""

    async def chat(
        self, session_id: str, text: str, user_id: str, platform: str = "qq"
    ) -> ChatResult: ...


# --------------------------------------------------------------------------- #
# 处理判定
# --------------------------------------------------------------------------- #


class SkipReason(str):
    """跳过原因（用 str 子类，日志里直接可读）。"""


SKIP_NOT_MESSAGE = SkipReason("not_message")
SKIP_SELF = SkipReason("self_message")
SKIP_EMPTY = SkipReason("empty_text")
SKIP_GROUP_NOT_ADDRESSED = SkipReason("group_not_addressed")
SKIP_UNSUPPORTED_TYPE = SkipReason("unsupported_message_type")


@dataclass(frozen=True, slots=True)
class Decision:
    """是否处理，以及为什么。"""

    handle: bool
    reason: str
    parsed: ParsedMessage | None = None
    text_for_Jarvis: str = ""

    def __bool__(self) -> bool:
        return self.handle


def _message_text(parsed: ParsedMessage) -> str:
    return parsed.text.strip()


def _strip_prefix(text: str, prefix: str) -> str:
    """去掉群聊前缀，并吃掉多余空白。

    ``"/  你好"`` → ``"你好"``，``"/"`` → ``""``（会被后续的空判定拦掉）。
    """
    if prefix and text.startswith(prefix):
        return text[len(prefix):].lstrip()
    return text


def decide(
    event: Mapping[str, Any],
    behavior: BehaviorConfig,
) -> Decision:
    """按优先级判断这条事件要不要处理。

    顺序是刻意的，不能换：

    1. 不是 message 事件 → 丢（notice/meta_event 只记日志）
    2. 自己发的 → 丢（``self_id == user_id``，防自问自答死循环）
    3. 私聊 → 一律处理
    4. 群聊 → 只有「被艾特 / 命中前缀 / 开了全量响应」才处理
    5. 文本为空 → 丢（纯图片/纯表情不喂给 Jarvis）

    第 5 步放在最后，是因为「被艾特了但只发了个表情」应该被判成空而不是
    「没被艾特」——日志上的原因要准确。
    """
    if not is_message_event(event):
        return Decision(False, SKIP_NOT_MESSAGE)

    self_id = event.get("self_id")
    user_id = event.get("user_id")

    # 自己发的消息。NapCat 配了 reportSelfMessage=false，但别的实现可能开着，
    # 这个判断是最后一道保险：一旦漏了 bot 就会跟自己对喷到风控。
    if self_id is not None and user_id is not None and str(self_id) == str(user_id):
        return Decision(False, SKIP_SELF)

    message_type = event.get("message_type")
    if message_type not in ("group", "private"):
        return Decision(False, SKIP_UNSUPPORTED_TYPE)

    segments = normalize_segments(event.get("message"))
    parsed = segments_to_text(segments, self_id=self_id)

    if message_type == "private":
        text = _message_text(parsed)
        if not text:
            return Decision(False, SKIP_EMPTY, parsed)
        return Decision(True, "private", parsed, text)

    # ---- 群聊 ----
    prefix = behavior.group_prefix or ""
    starts_with_prefix = bool(prefix) and parsed.text.startswith(prefix)
    addressed = parsed.at_self or starts_with_prefix or behavior.group_respond_all

    if not addressed:
        return Decision(False, SKIP_GROUP_NOT_ADDRESSED, parsed)

    text = _message_text(parsed)
    if starts_with_prefix and behavior.strip_group_prefix:
        text = _strip_prefix(text, prefix)
    # @bot 之类的前缀残留（"@bot 你好" 里的 at 段已经转成 "@名字"，这里再兜一层）
    text = text.strip()
    if not text:
        return Decision(False, SKIP_EMPTY, parsed)

    reason = "group_at" if parsed.at_self else (
        "group_prefix" if starts_with_prefix else "group_all"
    )
    return Decision(True, reason, parsed, text)


# --------------------------------------------------------------------------- #
# 长回复分段
# --------------------------------------------------------------------------- #

#: 句子边界。中英文都认，句号后接引号/括号也算边界。
_SENTENCE_ENDS = "。！？!?；;\n"


def split_reply(text: str, limit: int) -> list[str]:
    """把长回复切成每段不超过 ``limit`` 的块，**尽量不切断句子**。

    算法（两级）：

    1. **先按句子切**（句末标点/换行）。句子是语义最小单位，切这里读者不难受。
    2. **再把句子贪心装箱**：能塞进当前段就塞，塞不下就开新段。
    3. 如果**单句本身就超长**（用户发了一整段没标点的英文），只能在句内兜底切分：
       优先在逗号/空格处断，实在没有就在 ``limit`` 处硬切。

    返回的每一段都 ``strip()`` 过，空段被丢弃。保证 ``"".join(parts)`` 与原文
    的可见内容等价（换行可能被吃掉，这是可接受的——QQ 气泡本来也不保留多余空行）。
    """
    if limit < 1:
        raise ValueError("limit 必须 >= 1")
    text = text.strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    sentences = _split_sentences(text)
    chunks: list[str] = []
    current = ""

    for sentence in sentences:
        if not sentence:
            continue
        # 单句超长：先把当前段收掉，再单独处理这句
        if len(sentence) > limit:
            if current.strip():
                chunks.append(current.strip())
                current = ""
            chunks.extend(_hard_split(sentence, limit))
            continue
        if len(current) + len(sentence) <= limit:
            current += sentence
        else:
            if current.strip():
                chunks.append(current.strip())
            current = sentence
    if current.strip():
        chunks.append(current.strip())

    # 极端情况：切片产生空列表（全空白），回退成原文
    return chunks or [text]


def _split_sentences(text: str) -> list[str]:
    """按句末标点切句，标点保留在句尾。"""
    out: list[str] = []
    buf: list[str] = []
    for ch in text:
        buf.append(ch)
        if ch in _SENTENCE_ENDS:
            out.append("".join(buf))
            buf = []
    if buf:
        out.append("".join(buf))
    return out


#: 句内可接受的断点（优先级从高到低）
_SOFT_BREAKS = ("，", ",", "、", " ", "：", ":", "）", ")", "—")


def _hard_split(sentence: str, limit: int) -> list[str]:
    """单句超长时的兜底切分：优先在软断点处下刀。"""
    chunks: list[str] = []
    rest = sentence
    while len(rest) > limit:
        window = rest[:limit]
        cut = -1
        for brk in _SOFT_BREAKS:
            idx = window.rfind(brk)
            if idx > cut:
                cut = idx
        if cut <= 0:
            cut = limit
        else:
            cut = cut + 1  # 断点字符留在前一段
        chunks.append(rest[:cut].strip())
        rest = rest[cut:].lstrip()
    if rest.strip():
        chunks.append(rest.strip())
    return [c for c in chunks if c]


# --------------------------------------------------------------------------- #
# 分发器
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class DispatchStats:
    """运行计数，用于状态日志与排障。"""

    received: int = 0
    handled: int = 0
    skipped: int = 0
    failed: int = 0
    sent_segments: int = 0

    def snapshot(self) -> str:
        return (
            f"received={self.received} handled={self.handled} "
            f"skipped={self.skipped} failed={self.failed} "
            f"sent_segments={self.sent_segments}"
        )


class Dispatcher:
    """把 OneBot 事件变成 Jarvis 调用，再把回复发回 QQ。"""

    def __init__(
        self,
        *,
        behavior: BehaviorConfig,
        backend: ChatBackend,
        sender: MessageSender,
        sessions: SessionIdCache | None = None,
        send_retries: int = 1,
        platform: str = "qq",
    ) -> None:
        self._behavior = behavior
        self._backend = backend
        self._sender = sender
        self._sessions = sessions or SessionIdCache()
        self._send_retries = max(0, send_retries)
        self._platform = platform

        # 全局并发闸门：排队而不是拒绝
        self._semaphore = asyncio.Semaphore(behavior.max_concurrency)
        # session -> (lock, 引用计数)
        self._locks: dict[str, tuple[asyncio.Lock, int]] = {}
        self._locks_guard = asyncio.Lock()
        self.stats = DispatchStats()

    # -- 锁管理 ------------------------------------------------------------ #

    async def _acquire_session_lock(self, key: str) -> asyncio.Lock:
        async with self._locks_guard:
            entry = self._locks.get(key)
            if entry is None:
                lock = asyncio.Lock()
                self._locks[key] = (lock, 0)
            else:
                lock, _ = entry
            self._locks[key] = (lock, self._locks[key][1] + 1)
            return lock

    async def _release_session_lock(self, key: str) -> None:
        async with self._locks_guard:
            entry = self._locks.get(key)
            if entry is None:
                return
            lock, refs = entry
            refs -= 1
            if refs <= 0 and not lock.locked():
                # 没人等、也没人持有 → 真正释放
                del self._locks[key]
            else:
                self._locks[key] = (lock, max(refs, 0))

    def _peek_lock(self, key: str) -> asyncio.Lock | None:
        entry = self._locks.get(key)
        return entry[0] if entry else None

    @property
    def active_sessions(self) -> int:
        """当前登记在册的 session 数（诊断用）。"""
        return len(self._locks)

    # -- 主流程 ------------------------------------------------------------ #

    async def handle_event(self, event: Mapping[str, Any]) -> ChatResult | None:
        """处理一条事件。返回 ``ChatResult``（被处理）或 ``None``（被跳过/失败）。

        **不向外抛异常**：事件处理器抛异常会把整个 WS 连接带崩，一条脏数据
        不该导致断线。异常在这里被记账并吞掉。
        """
        self.stats.received += 1
        decision = decide(event, self._behavior)

        if not decision.handle:
            self.stats.skipped += 1
            logger.debug("跳过事件 reason=%s", decision.reason)
            return None

        parsed = decision.parsed
        assert parsed is not None  # decide 保证 handle=True 时 parsed 非空

        try:
            sid = self._sessions.for_event(event)
        except Exception as exc:  # SessionIdError 及其它字段异常
            self.stats.failed += 1
            logger.error("生成 session_id 失败，丢弃本条: %s", exc)
            return None

        key = str(sid)
        user_id = str(event.get("user_id") or "")
        nickname = sender_display_name(event.get("sender"), user_id or None)

        # 群聊正文加发言者前缀；私聊不加（一对一，没有歧义）
        if sid.is_group:
            payload_text = format_group_line(nickname, user_id, decision.text_for_Jarvis)
        else:
            payload_text = decision.text_for_Jarvis

        logger.info(
            "处理消息 session=%s reason=%s len=%d",
            key,
            decision.reason,
            len(payload_text),
        )

        lock = await self._acquire_session_lock(key)
        try:
            async with lock:
                async with self._semaphore:
                    result = await self._call_backend(
                        key, payload_text, user_id, sid, event
                    )
        finally:
            await self._release_session_lock(key)

        if result is None:
            return None

        self.stats.handled += 1
        await self._deliver(result.reply, sid, event)
        return result

    async def _call_backend(
        self,
        session_id: str,
        text: str,
        user_id: str,
        sid: SessionId,
        event: Mapping[str, Any],
    ) -> ChatResult | None:
        """调 Jarvis，并把失败翻译成「不回复」。"""
        try:
            return await self._backend.chat(
                session_id=session_id,
                text=text,
                user_id=user_id,
                platform=self._platform,
            )
        except JarvisError as exc:
            self.stats.failed += 1
            logger.error("Jarvis 调用失败 session=%s: %s", session_id, exc)
            return None
        except asyncio.CancelledError:
            raise
        except Exception:  # 兜底：未知异常不能带崩连接
            self.stats.failed += 1
            logger.exception("Jarvis 调用出现未预期异常 session=%s", session_id)
            return None

    # -- 发送 -------------------------------------------------------------- #

    async def _deliver(
        self, reply: str, sid: SessionId, event: Mapping[str, Any]
    ) -> None:
        reply = (reply or "").strip()
        if not reply:
            logger.warning("Jarvis 返回空回复，跳过发送 session=%s", sid)
            return

        chunks = split_reply(reply, self._behavior.max_reply_chars)
        target_id = sid.numeric_target()
        # self_id 决定「从哪条 WS 连接发出去」。多账号时必须传，
        # 否则 aiocqhttp 在有两条以上连接时无法选择而抛 ApiNotAvailable。
        self_id = _as_int_or_none(event.get("self_id"))

        for idx, chunk in enumerate(chunks, start=1):
            ok = await self._send_with_retry(sid, target_id, chunk, self_id)
            if not ok:
                logger.error(
                    "发送失败，放弃后续分段 session=%s seg=%d/%d",
                    sid,
                    idx,
                    len(chunks),
                )
                return
            self.stats.sent_segments += 1

    async def _send_with_retry(
        self, sid: SessionId, target_id: int, text: str,
        self_id: int | None = None,
    ) -> bool:
        attempts = self._send_retries + 1
        for attempt in range(attempts):
            try:
                if sid.is_group:
                    await self._sender.send_group(target_id, text, self_id)
                else:
                    await self._sender.send_private(target_id, text, self_id)
                return True
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "发送失败（第 %d/%d 次）session=%s: %s",
                    attempt + 1,
                    attempts,
                    sid,
                    exc,
                )
                if attempt < attempts - 1:
                    # 发送重试不搞长退避：NapCat 掉线的恢复不是靠等
                    await asyncio.sleep(0.3)
        return False


# --------------------------------------------------------------------------- #
# 测试/工具：内存实现
# --------------------------------------------------------------------------- #


class RecordingSender:
    """把发出的消息记在内存里。测试与本地 dry-run 都用它。"""

    def __init__(self, fail_times: int = 0) -> None:
        self.sent: list[tuple[str, int, str]] = []
        self.self_ids: list[int | None] = []
        self._fail_times = fail_times
        self.attempts = 0

    async def send_group(
        self, group_id: int, text: str, self_id: int | None = None
    ) -> None:
        self._record("group", group_id, text, self_id)

    async def send_private(
        self, user_id: int, text: str, self_id: int | None = None
    ) -> None:
        self._record("private", user_id, text, self_id)

    def _record(
        self, kind: str, target: int, text: str, self_id: int | None = None
    ) -> None:
        self.attempts += 1
        if self.attempts <= self._fail_times:
            raise RuntimeError("模拟发送失败")
        self.sent.append((kind, target, text))
        self.self_ids.append(self_id)


def _as_int_or_none(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def summarize_result(result: ChatResult | None) -> str:
    """日志用的一行结果摘要。"""
    if result is None:
        return "result=None"
    return (
        f"executed={result.executed} elapsed_ms={result.elapsed_ms} "
        f"task_id={result.task_id or '-'} reply_len={len(result.reply)}"
    )


def describe_decision(decision: Decision) -> str:
    return f"handle={decision.handle} reason={decision.reason}"


def iter_skip_reasons(decisions: Sequence[Decision]) -> list[str]:
    return [d.reason for d in decisions if not d.handle]
