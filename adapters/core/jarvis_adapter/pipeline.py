"""消息处理管线：``IncomingMessage`` → 媒体加工 → 判断 → 问 Jarvis → 分段 → 交给插件发。

它和 ``PluginManager`` 的分工：

- ``PluginManager`` 只负责「插件存在、配置合法、起来了」，它不知道消息怎么处理。
- ``Pipeline`` 只负责「一条消息进来之后发生什么」，它不知道插件是怎么被发现的。

这样两边都能单独测：管理器喂一个记录用回调即可；管线喂一个假插件即可。

媒体与语音（为什么顺序是「先加工再判断」）
------------------------------------------
::

    收到 msg
      → media_processor.enrich(msg)     把语音转成文字（失败降级，不中断）
      → decide()                        这时 text 里才有内容可判
      → brain.chat()
      → 按 voice_reply 决定发语音还是文字
          → as_voice：brain.synthesize() → plugin.send_voice()
          → 否则：plugin.send()

**加工必须在判断之前**。一条纯语音消息如果插件只填了 ``attachments`` 没写占位符，
它的 ``text`` 就是空串——先判就必然被 ``EMPTY`` 跳过，转写结果根本没机会用上。
反过来先转写，``text`` 变成 ``[语音] 你好``，判断和模型都拿得到内容。

**语音回复是「尽力而为」**，三条降级路径全部落到文字，一条消息都不会丢：

1. 插件 ``supports_voice == False`` → 直接发文字（连 TTS 都不调，省一次上游调用）
2. 合成失败 / 超时 / 返回空音频 → 发文字
3. ``send_voice`` 抛异常（含插件只声明不支持实现）→ 发文字

并发模型（照抄 QQ 版踩过的经验）
--------------------------------
1. **同一 session 串行**：两轮对话交错会让 Jarvis 的会话历史乱掉。用户连发
   「我叫什么」「我刚才说了什么」，如果并发进 Jarvis，第二问可能在第一问
   写入历史之前就被处理，模型会答「你没说过」。
2. **不同 session 并行**：A 群在等 60 秒长任务时，B 的私聊不该被堵住。
   所以锁按 session 分，不是全局锁。
3. **全局并发上限**：Jarvis 背后是一个模型，堆到 200 并发只会让所有人一起
   超时。用 ``Semaphore`` 做**排队**而不是拒绝——用户宁可慢一点也不要收不到回话。
4. **锁的引用计数回收**：跑一个月会攒下几万个空 ``Lock``。用引用计数在
   「没人持有且没有等待者」时删除，比周期性扫描简单且不会误删正在用的锁。

失败处理
--------
一条消息处理失败**绝不**把异常抛回插件的事件循环：``emit()`` 的调用点
通常在插件自己的读循环里，抛出去会把整条连接带崩，一条脏数据不该导致断线。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Mapping

from .brain import BrainClient, ChatResult
from .errors import BrainError
from .identity import MemberDirectory
from .loop_guard import LoopGuard
from .media import MediaProcessor
from .message import IncomingMessage, OutgoingMessage
from .plugin import AdapterPlugin
from .router import BehaviorConfig, Decision, SkipReason, decide, split_text
from .session import format_context, format_for_brain, make_session_id

logger = logging.getLogger(__name__)

#: 发送失败重试次数。1 = 最多两次尝试。
DEFAULT_SEND_RETRIES = 1


@dataclass(slots=True)
class PipelineStats:
    """运行计数。排障时 ``stats`` 一行能回答「到底卡在哪一步」。"""

    received: int = 0
    replied: int = 0
    skipped: int = 0
    brain_failed: int = 0
    send_failed: int = 0
    segments_sent: int = 0
    loop_blocked: int = 0

    voice_sent: int = 0
    """成功以语音发出的回复条数。"""

    voice_failed: int = 0
    """合成或发送语音失败、最终降级成文字的条数。"""

    voice_skipped: int = 0
    """因「插件不支持语音」而直接走文字的条数（合成都没试）。"""

    def describe(self) -> str:
        return (
            f"received={self.received} replied={self.replied} "
            f"skipped={self.skipped} brain_failed={self.brain_failed} "
            f"send_failed={self.send_failed} segments={self.segments_sent} "
            f"loop_blocked={self.loop_blocked} "
            f"voice_sent={self.voice_sent} voice_failed={self.voice_failed} "
            f"voice_skipped={self.voice_skipped}"
        )



@dataclass(slots=True)
class _SessionGate:
    """一个 session 的串行闸门 + 引用计数。"""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    refs: int = 0


class Pipeline:
    """把消息跑完整条链路。"""

    def __init__(
        self,
        brain: BrainClient,
        *,
        behavior: BehaviorConfig | None = None,
        plugin: AdapterPlugin | None = None,
        bot_self_id: str = "",
        send_retries: int = DEFAULT_SEND_RETRIES,
        loop_guard: LoopGuard | None = None,
        media_processor: MediaProcessor | None = None,
        member_directory: MemberDirectory | None = None,
        inject_member_context: bool = True,
        tts_voice: str = "",
        tts_timeout_seconds: float = 90.0,
    ) -> None:
        self._brain = brain
        self._behavior = behavior or BehaviorConfig()
        self._plugin = plugin
        self._bot_self_id = bot_self_id
        self._send_retries = max(0, send_retries)

        # 媒体加工器：不给就自己造一个（默认开启）。
        # 为什么不默认 ``None`` 表示「不处理媒体」：语音转写是补缺口的**主要
        # 交付物**，默认关掉等于这个特性等于没做；而关掉的成本只是转写失败
        # 时多一条日志。想彻底关的人传 ``enabled=False`` 的实例。
        self._media = media_processor or MediaProcessor(brain)

        # 成员名册：默认自带一个（每条管线独立）。
        # 为什么默认「自带」而不是共享单例：与 loop_guard 同理——不同插件是
        # 不同平台的连接，平台名的命名空间本来就不重叠，共享只会让
        # ``stats()`` / ``forget_channel()`` 的操作范围变得不清晰。
        # 想跨插件共享（同一份名册）显式传同一个实例即可。
        self._members = member_directory or MemberDirectory()
        #: 是否把「本群成员」上下文注入提示词。默认开——这正是本特性的用途。
        #: 关掉只影响上下文注入，名册本身照旧记录（排障时还能查）。
        self._inject_member_context = inject_member_context

        self._tts_voice = (tts_voice or "").strip()
        self._tts_timeout = tts_timeout_seconds

        # 循环保护：默认每条管线自带一个。
        # 为什么默认「自带」而不是「共享单例」：不同插件是不同平台的连接，
        # 彼此的消息流不重叠，共享一个实例只会让 LRU 互相挤掉对方的键。
        # 想跨插件共享（同一个人在两个平台上刷）可以显式传同一个实例。
        self._loop_guard = loop_guard or LoopGuard(
            threshold=self._behavior.loop_guard_threshold
        )

        self._semaphore = asyncio.Semaphore(self._behavior.max_concurrency)
        self._gates: dict[str, _SessionGate] = {}
        self._gates_guard = asyncio.Lock()
        self.stats = PipelineStats()

    @property
    def loop_guard(self) -> LoopGuard:
        """暴露给运维/测试：``pipeline.loop_guard.stats()``、``.reset(session)``。"""
        return self._loop_guard

    @property
    def media(self) -> MediaProcessor:
        """暴露给运维/测试：``pipeline.media.stats.describe()``。"""
        return self._media

    @property
    def members(self) -> MemberDirectory:
        """暴露给运维/测试：``pipeline.members.list_members(...)``。

        名册本身没有「对外服务」的职责（它只是提示词的一部分），
        但排障时能直接查「框架记不记得这个人」非常有用。
        """
        return self._members

    # -- 闸门管理 ---------------------------------------------------------- #

    async def _enter_session(self, key: str) -> asyncio.Lock:
        async with self._gates_guard:
            gate = self._gates.get(key)
            if gate is None:
                gate = _SessionGate()
                self._gates[key] = gate
            gate.refs += 1
            return gate.lock

    async def _leave_session(self, key: str) -> None:
        async with self._gates_guard:
            gate = self._gates.get(key)
            if gate is None:  # pragma: no cover
                return
            gate.refs -= 1
            if gate.refs <= 0 and not gate.lock.locked():
                self._gates.pop(key, None)

    @property
    def active_sessions(self) -> int:
        return len(self._gates)

    # -- 主流程 ------------------------------------------------------------ #

    async def handle(self, msg: IncomingMessage) -> ChatResult | None:
        """处理一条消息。返回 ``ChatResult``（成功回复）或 ``None``。

        **不向外抛异常**（除 ``CancelledError``）：见模块注释。
        """
        self.stats.received += 1

        # 1. 媒体加工**必须在判断之前**：纯语音消息的 text 可能是空串，
        #    先判就会被 EMPTY 跳过，转写结果根本没机会用上。
        #    enrich() 保证不抛异常，所以这里不用包 try。
        msg = await self._media.enrich(msg)

        # 1.5 记账**也必须在判断之前**：被跳过（EMPTY / 循环 / 未点名）的消息
        #     同样是「这个人此刻在群里」的证据。只在决定要回时才记，会让
        #     「本群成员」清单漏掉那些说了话但我们没接的人——而模型判断
        #     「群里都有谁」时恰恰需要他们。实测里这一条比看起来重要：
        #     群聊 90% 的消息都是不回的，只记 10% 等于清单基本是空的。
        #
        #     包 try 的理由：这是**旁路记账**，与「这条消息回不回」无关。
        #     名册出任何意外都不该让一条本来能回的消息变成不回——那违反
        #     模块头「不向外抛异常」的承诺。记一条日志就够了。
        try:
            self._members.remember(msg)
        except Exception:
            logger.exception(
                "成员记账失败（已忽略，不影响本条消息）platform=%s channel=%s",
                msg.platform,
                msg.channel_id,
            )

        # 2. 循环保护在这里是**旁路记账**：decide() 内部调 is_looping()，
        # 那条消息的到达时间会记进 guard。所以必须每条都判，不能等到
        # 「决定要回」之后才判——循环的第二条消息本来就该被记录。
        decision = decide(
            msg,
            self._behavior,
            bot_self_id=self._bot_self_id,
            loop_guard=self._loop_guard,
        )
        if not decision.should_reply:
            self.stats.skipped += 1
            if decision.skip_reason is SkipReason.LOOP:
                self.stats.loop_blocked += 1
                logger.warning(
                    "循环保护拦下消息 platform=%s channel=%s user=%s "
                    "guard=%s",
                    msg.platform,
                    msg.channel_id,
                    msg.user_id,
                    self._loop_guard.stats(),
                )
            else:
                logger.debug(
                    "跳过消息 platform=%s channel=%s reason=%s skip=%s",
                    msg.platform,
                    msg.channel_id,
                    decision.reason,
                    decision.skip_reason.value if decision.skip_reason else "-",
                )
            return None

        session_id = make_session_id(msg)
        text = format_for_brain(msg)
        # 成员上下文**拼在正文之前**：提示词是「先给背景再给内容」的顺序，
        # 模型读到正文时已经知道「本群有没有管理员」。
        # format_context 自己判断「该不该注入」（私聊/人太少返回空串），
        # 所以这里不用再写一遍 if is_group。
        # 同样包 try：提示词装饰失败退化成纯正文，比整条不回好得多。
        if self._inject_member_context:
            try:
                context = format_context(msg, self._members)
            except Exception:
                logger.exception(
                    "成员上下文生成失败（已忽略，改发纯正文）channel=%s",
                    msg.channel_id,
                )
                context = ""
            if context:
                text = f"{context}\n\n{text}"
        logger.info(
            "处理消息 session=%s reason=%s len=%d", session_id, decision.reason, len(text)
        )

        lock = await self._enter_session(session_id)
        try:
            async with lock:
                async with self._semaphore:
                    result = await self._ask_brain(session_id, text, msg)
        finally:
            await self._leave_session(session_id)

        if result is None:
            return None

        self.stats.replied += 1
        # 语音策略：只看配置 + 这条消息有没有语音附件。
        # ``enrich()`` 复制消息时保留了 attachments，所以 msg.has_voice 与
        # 加工前一致；策略判定统一走 BehaviorConfig，管线里不出现第二份规则。
        delivered = await self._deliver(
            result.reply, msg, as_voice=self._behavior.wants_voice_reply(msg)
        )

        # 只有真的发出去了才记「回复锚点」：发送失败意味着对方没收到，
        # 不会立刻有回音，那种情况下「马上又来一条」不能算循环证据。
        if delivered:
            self._loop_guard.record_reply(session_id)
        return result

    async def _ask_brain(
        self, session_id: str, text: str, msg: IncomingMessage
    ) -> ChatResult | None:
        """调 Jarvis，把失败翻译成「这条不回」。"""
        try:
            return await self._brain.chat(
                session_id=session_id,
                text=text,
                user_id=msg.user_id,
                platform=msg.platform,
                # 群聊时 `channel_id` 就是群号（见 `IncomingMessage` 的文档：
                # 「群聊时这是**群**的 id，不是发言者」）。私聊时不传 ——
                # 内核据此知道「这不是群」，而不是收到一个假的群号。
                group_id=msg.channel_id if msg.is_group else "",
            )
        except BrainError as exc:
            self.stats.brain_failed += 1
            logger.error("Jarvis 调用失败 session=%s: %s", session_id, exc)
            return None
        except asyncio.CancelledError:
            raise
        except Exception:  # 兜底：未知异常不能带崩插件的事件循环
            self.stats.brain_failed += 1
            logger.exception("Jarvis 调用出现未预期异常 session=%s", session_id)
            return None

    async def _deliver(
        self, reply: str, msg: IncomingMessage, *, as_voice: bool = False
    ) -> bool:
        """分段 + 逐段发送。某段彻底失败就放弃后续段。

        返回「是否至少发出了一段」。调用方用它决定要不要记循环锚点：
        一个字都没发出去，就不该认为对方会立刻回。

        语音只作用于**最后一段**：前面几段先发文字把上下文说清，最后一段
        用语音收尾——这是聊天里最自然的形态（"这几点是这样的……[语音总结]"）。
        如果整条回复只有一段，那就是整段转语音。
        """
        reply = (reply or "").strip()
        if not reply:
            logger.warning(
                "Jarvis 返回空回复，跳过发送 session=%s", make_session_id(msg)
            )
            return False
        if self._plugin is None:
            logger.error("没有绑定插件，无法发送回复（框架配置错误）")
            return False

        chunks = split_text(reply, self._behavior.max_reply_chars)
        sent_any = False
        last_idx = len(chunks)

        for idx, chunk in enumerate(chunks, start=1):
            outgoing = OutgoingMessage(
                channel_id=msg.channel_id,
                text=chunk,
                is_group=msg.is_group,
                reply_to_id=msg.message_id,
                as_voice=as_voice and idx == last_idx,
            )

            if outgoing.as_voice:
                ok = await self._send_voice_with_fallback(outgoing)
            else:
                ok = await self._send_with_retry(outgoing)

            if not ok:
                logger.error(
                    "发送失败，放弃后续分段 session=%s seg=%d/%d",
                    make_session_id(msg),
                    idx,
                    last_idx,
                )
                return sent_any
            self.stats.segments_sent += 1
            sent_any = True
        return sent_any

    async def _send_voice_with_fallback(self, outgoing: OutgoingMessage) -> bool:
        """合成 + 发语音。**任何一步失败都降级成文字**，绝不丢消息。

        四条降级路径，每一条都记不同级别的日志——排障时要能一眼看出
        「是没合成出来」还是「合成好了但平台发不出去」。

        返回 ``True`` 表示这一条已经处理完（无论走的是语音还是降级的文字）。
        """
        assert self._plugin is not None

        # 路径 1：插件不支持语音 —— 连 TTS 都不调。
        # 这一步在合成**之前**，是因为合成是一次真实的上游调用（要钱、要时间），
        # 明知发不出去还去合成是最浪费的一条路。
        if not self._plugin.supports_voice:
            self.stats.voice_skipped += 1
            logger.info(
                "插件 %s 不支持语音，直接发文字 channel=%s",
                self._plugin.name,
                outgoing.channel_id,
            )
            return await self._send_with_retry(
                OutgoingMessage(
                    channel_id=outgoing.channel_id,
                    text=outgoing.text,
                    is_group=outgoing.is_group,
                    reply_to_id=outgoing.reply_to_id,
                )
            )

        # 路径 2：合成失败。
        try:
            audio, content_type = await self._brain.synthesize(
                outgoing.text,
                self._tts_voice or None,
                timeout=self._tts_timeout,
            )
        except asyncio.CancelledError:
            raise
        except BrainError as exc:
            self.stats.voice_failed += 1
            logger.warning(
                "语音合成失败，降级成文字 channel=%s: %s",
                outgoing.channel_id,
                exc,
            )
            return await self._send_with_retry(self._as_text(outgoing))
        except Exception:
            self.stats.voice_failed += 1
            logger.exception(
                "语音合成出现未预期异常，降级成文字 channel=%s",
                outgoing.channel_id,
            )
            return await self._send_with_retry(self._as_text(outgoing))

        if not audio:
            # 空字节不该出现（BrainClient 已拦），但插件拿到空音频会报一个
            # 与真实原因无关的错，这里先挡住。
            self.stats.voice_failed += 1
            logger.warning(
                "语音合成返回空音频，降级成文字 channel=%s", outgoing.channel_id
            )
            return await self._send_with_retry(self._as_text(outgoing))

        # 路径 3：发送失败。``send_voice`` 的默认实现是降级成文字，
        # 所以「插件声明支持但没真实现」也会走到这里——它会自己发文字然后
        # 正常返回，不会抛异常。真正抛异常的是网络/平台错误。
        attempts = self._send_retries + 1
        for attempt in range(attempts):
            try:
                await self._plugin.send_voice(outgoing, audio)
                self.stats.voice_sent += 1
                logger.info(
                    "已发送语音 channel=%s bytes=%d type=%s",
                    outgoing.channel_id,
                    len(audio),
                    content_type,
                )
                return True
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "语音发送失败（第 %d/%d 次）channel=%s: %s",
                    attempt + 1,
                    attempts,
                    outgoing.channel_id,
                    exc,
                )
                if attempt < attempts - 1:
                    await asyncio.sleep(0.3)

        # 路径 4：语音重试用尽 —— 降级成文字，把内容救回来。
        # 这是最后一道：宁可用户收到文字，也不能一条回复凭空消失。
        self.stats.voice_failed += 1
        logger.error(
            "语音发送最终失败，降级成文字 channel=%s", outgoing.channel_id
        )
        return await self._send_with_retry(self._as_text(outgoing))

    @staticmethod
    def _as_text(outgoing: OutgoingMessage) -> OutgoingMessage:
        """把一条「要发语音」的消息降级成纯文字消息。

        ``as_voice=False`` 是**必须**的：如果保留 ``True``，将来有人在这个
        降级路径上再插一层判断，就会又绕回合成，形成死循环。
        """
        return OutgoingMessage(
            channel_id=outgoing.channel_id,
            text=outgoing.text,
            is_group=outgoing.is_group,
            reply_to_id=outgoing.reply_to_id,
            as_voice=False,
        )

    async def _send_with_retry(self, outgoing: OutgoingMessage) -> bool:
        assert self._plugin is not None
        attempts = self._send_retries + 1
        for attempt in range(attempts):
            try:
                await self._plugin.send(outgoing)
                return True
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "发送失败（第 %d/%d 次）channel=%s: %s",
                    attempt + 1,
                    attempts,
                    outgoing.channel_id,
                    exc,
                )
                if attempt < attempts - 1:
                    # 发送重试不做长退避：连接掉线的恢复不是靠等。
                    await asyncio.sleep(0.3)
        self.stats.send_failed += 1
        return False


class PipelineBinder:
    """把「插件 + 它的配置」绑定成一条管线。

    为什么单独一层：``bot_self_id`` 是**每个插件各自**的（QQ 号、Telegram
    bot id 都不同），而 ``BrainClient`` 是所有插件共享的。这层负责把
    两者对上，主流程就不用关心。

    媒体加工器与 TTS 参数是**共享**的（所有插件用同一个 Jarvis、同一个音色），
    所以从构造参数传进来，而不是按插件配置读。
    """

    def __init__(
        self,
        brain: BrainClient,
        behavior: BehaviorConfig,
        *,
        send_retries: int = DEFAULT_SEND_RETRIES,
        loop_guard: LoopGuard | None = None,
        media_processor: MediaProcessor | None = None,
        member_directory: MemberDirectory | None = None,
        inject_member_context: bool = True,
        tts_voice: str = "",
        tts_timeout_seconds: float = 90.0,
    ) -> None:
        self._brain = brain
        self._behavior = behavior
        self._send_retries = send_retries
        #: 显式给了就所有插件共用同一个 guard（同一人跨平台刷能被关联到），
        #: 不给则每条管线各自一个（默认，互不干扰）。
        self._shared_guard = loop_guard
        #: 共享的媒体加工器：转写配置是全局的，不该每个插件各造一个
        #: （各造一个会让 ``MediaStats`` 分散在多处，排障时数不清总数）。
        self._media = media_processor
        #: 共享的成员名册。与 loop_guard 相反，**默认共享**：
        #: 名册是按 ``(platform, channel_id)`` 分键的，共享不会串台，
        #: 而共享之后 ``stats()`` 给的是全局视图，比每个插件各报一份更有用。
        self._members = member_directory
        self._inject_member_context = inject_member_context
        self._tts_voice = tts_voice
        self._tts_timeout = tts_timeout_seconds
        self._pipelines: dict[tuple[int, str], Pipeline] = {}

    def for_plugin(
        self, plugin: AdapterPlugin, config: Mapping[str, Any]
    ) -> Pipeline:
        """取（或创建）某插件专属的管线。

        按 ``(id(plugin), plugin.name)`` 缓存：同一插件实例复用一条管线，
        这样它的 session 闸门与统计在整个生命周期里是连续的。
        """
        key = (id(plugin), plugin.name)
        existing = self._pipelines.get(key)
        if existing is not None:
            return existing

        bot_self_id = str(config.get("bot_self_id", "") or "")
        pipeline = Pipeline(
            self._brain,
            behavior=self._behavior,
            plugin=plugin,
            bot_self_id=bot_self_id,
            send_retries=self._send_retries,
            loop_guard=self._shared_guard,
            media_processor=self._media,
            member_directory=self._members,
            inject_member_context=self._inject_member_context,
            tts_voice=self._tts_voice,
            tts_timeout_seconds=self._tts_timeout,
        )
        self._pipelines[key] = pipeline
        return pipeline

    def pipelines(self) -> list[Pipeline]:
        """当前已绑定的所有管线（诊断 / 注册表心跳用）。

        返回 list 而不是 dict.values() 的视图：调用方会遍历它并读
        ``active_sessions``，而视图在遍历期间若有人 for_plugin 会抛
        ``RuntimeError: dictionary changed size during iteration``。
        复制一份的代价是几个指针，比一个偶发的运行时错误便宜得多。
        """
        return list(self._pipelines.values())


def describe_decision(decision: Decision) -> str:
    """一行日志用的判定摘要。"""
    reason = decision.skip_reason.value if decision.skip_reason else "-"
    return f"reply={decision.should_reply} reason={decision.reason} skip={reason}"


__all__ = [
    "DEFAULT_SEND_RETRIES",
    "MediaProcessor",
    "Pipeline",
    "PipelineBinder",
    "PipelineStats",
    "SkipReason",
    "describe_decision",
]
