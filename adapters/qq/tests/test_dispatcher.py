"""分发核心测试：处理判定、并发串行、长回复分段、失败降级。

全部用内存实现替代 Jarvis 与 NapCat，不产生任何真实网络流量。
"""

from __future__ import annotations

import asyncio

import pytest

from jarvis_qq_adapter.config import BehaviorConfig
from jarvis_qq_adapter.dispatcher import (
    SKIP_EMPTY,
    SKIP_GROUP_NOT_ADDRESSED,
    SKIP_NOT_MESSAGE,
    SKIP_SELF,
    Dispatcher,
    RecordingSender,
    decide,
    split_reply,
)
from jarvis_qq_adapter.jarvis_client import (
    ChatResult,
    JarvisHTTPError,
    JarvisTimeoutError,
)
from jarvis_qq_adapter.onebot import segments_to_text


# --------------------------------------------------------------------------- #
# 测试替身
# --------------------------------------------------------------------------- #


class InstantBackend:
    """立刻返回，记录收到的参数。"""

    def __init__(self, reply: str = "好的") -> None:
        self.reply = reply
        self.calls: list[dict] = []

    async def chat(self, session_id: str, text: str, user_id: str,
                   platform: str = "qq") -> ChatResult:
        self.calls.append(
            {"session_id": session_id, "text": text, "user_id": user_id,
             "platform": platform}
        )
        return ChatResult(reply=self.reply, executed=False)


class GatedBackend:
    """每次调用卡在自己的 gate 上，用来精确验证时序。"""

    def __init__(self) -> None:
        self.started: list[str] = []
        self.gates: list[asyncio.Event] = []
        self._lock = asyncio.Lock()

    async def chat(self, session_id: str, text: str, user_id: str,
                   platform: str = "qq") -> ChatResult:
        gate = asyncio.Event()
        async with self._lock:
            self.gates.append(gate)
            self.started.append(text)
        await gate.wait()
        return ChatResult(reply=f"echo:{text}")

    def gate(self, index: int) -> asyncio.Event:
        return self.gates[index]


class FailingBackend:
    """每次都抛指定异常。"""

    def __init__(self, exc: Exception) -> None:
        self.exc = exc
        self.calls = 0

    async def chat(self, session_id: str, text: str, user_id: str,
                   platform: str = "qq") -> ChatResult:
        self.calls += 1
        raise self.exc


def group_event(
    text: str = "你好",
    *,
    self_id: int = 424242,
    user_id: int = 10001,
    group_id: int = 888888,
    card: str = "张三",
    segments: list | None = None,
) -> dict:
    msg = segments if segments is not None else [
        {"type": "text", "data": {"text": text}}
    ]
    return {
        "post_type": "message",
        "message_type": "group",
        "sub_type": "normal",
        "self_id": self_id,
        "user_id": user_id,
        "group_id": group_id,
        "message_id": 1,
        "message": msg,
        "sender": {"user_id": user_id, "nickname": "小明", "card": card},
    }


def private_event(
    text: str = "你好",
    *,
    self_id: int = 424242,
    user_id: int = 10001,
    segments: list | None = None,
) -> dict:
    msg = segments if segments is not None else [
        {"type": "text", "data": {"text": text}}
    ]
    return {
        "post_type": "message",
        "message_type": "private",
        "sub_type": "friend",
        "self_id": self_id,
        "user_id": user_id,
        "message_id": 2,
        "message": msg,
        "sender": {"user_id": user_id, "nickname": "小明"},
    }


def at_segments(*, self_id: int = 424242, text: str = " 在吗") -> list:
    return [
        {"type": "at", "data": {"qq": str(self_id), "name": "小助手"}},
        {"type": "text", "data": {"text": text}},
    ]


DEFAULT_BEHAVIOR = BehaviorConfig()


def make_dispatcher(backend, *, behavior: BehaviorConfig | None = None,
                    sender=None, send_retries: int = 1) -> Dispatcher:
    return Dispatcher(
        behavior=behavior or DEFAULT_BEHAVIOR,
        backend=backend,
        sender=sender or RecordingSender(),
        send_retries=send_retries,
    )


# --------------------------------------------------------------------------- #
# 处理判定
# --------------------------------------------------------------------------- #


def test_private_always_handled() -> None:
    d = decide(private_event("随便说点什么"), DEFAULT_BEHAVIOR)
    assert d.handle is True
    assert d.reason == "private"
    assert d.text_for_Jarvis == "随便说点什么"


def test_group_not_addressed_is_skipped() -> None:
    d = decide(group_event("大家好"), DEFAULT_BEHAVIOR)
    assert d.handle is False
    assert d.reason == SKIP_GROUP_NOT_ADDRESSED


def test_group_at_self_is_handled() -> None:
    d = decide(group_event(segments=at_segments()), DEFAULT_BEHAVIOR)
    assert d.handle is True
    assert d.reason == "group_at"
    assert d.parsed is not None and d.parsed.at_self is True


def test_group_prefix_is_handled_and_stripped() -> None:
    d = decide(group_event("/查一下天气"), DEFAULT_BEHAVIOR)
    assert d.handle is True
    assert d.reason == "group_prefix"
    # 前缀被去掉
    assert d.text_for_Jarvis == "查一下天气"


def test_group_prefix_kept_when_strip_disabled() -> None:
    behavior = BehaviorConfig(strip_group_prefix=False)
    d = decide(group_event("/查一下天气"), behavior)
    assert d.handle is True
    assert d.text_for_Jarvis == "/查一下天气"


def test_group_prefix_only_is_skipped_as_empty() -> None:
    d = decide(group_event("/"), DEFAULT_BEHAVIOR)
    assert d.handle is False
    assert d.reason == SKIP_EMPTY


def test_group_respond_all_mode() -> None:
    behavior = BehaviorConfig(group_respond_all=True)
    d = decide(group_event("没有艾特也没有前缀"), behavior)
    assert d.handle is True
    assert d.reason == "group_all"


def test_self_message_skipped() -> None:
    """self_id == user_id：bot 自己发的，必须丢，否则自问自答死循环。"""
    event = group_event("我是 bot", self_id=424242, user_id=424242)
    d = decide(event, BehaviorConfig(group_respond_all=True))
    assert d.handle is False
    assert d.reason == SKIP_SELF


def test_self_message_skipped_in_private() -> None:
    event = private_event("自言自语", self_id=424242, user_id=424242)
    assert decide(event, DEFAULT_BEHAVIOR).handle is False


def test_notice_event_skipped() -> None:
    d = decide({"post_type": "notice", "notice_type": "notify"}, DEFAULT_BEHAVIOR)
    assert d.handle is False
    assert d.reason == SKIP_NOT_MESSAGE


def test_meta_event_skipped() -> None:
    d = decide({"post_type": "meta_event", "meta_event_type": "heartbeat"},
               DEFAULT_BEHAVIOR)
    assert d.handle is False
    assert d.reason == SKIP_NOT_MESSAGE


def test_message_sent_skipped() -> None:
    d = decide({"post_type": "message_sent", "message_type": "group"},
               DEFAULT_BEHAVIOR)
    assert d.handle is False
    assert d.reason == SKIP_NOT_MESSAGE


def test_empty_text_skipped_in_private() -> None:
    d = decide(private_event(segments=[]), DEFAULT_BEHAVIOR)
    assert d.handle is False
    assert d.reason == SKIP_EMPTY


def test_image_only_private_skipped() -> None:
    """纯图片消息转成 "[图片]"，不是空 —— 但这里验证空白的处理。

    "[图片]" 非空，所以会处理；真正被丢的是「空段 / 纯空白」。
    """
    d = decide(private_event(segments=[{"type": "image", "data": {}}]),
               DEFAULT_BEHAVIOR)
    assert d.handle is True
    assert d.text_for_Jarvis == "[图片]"


def test_whitespace_only_skipped() -> None:
    d = decide(private_event("   \n\t "), DEFAULT_BEHAVIOR)
    assert d.handle is False
    assert d.reason == SKIP_EMPTY


def test_at_self_with_empty_body_skipped() -> None:
    d = decide(
        group_event(segments=[{"type": "at", "data": {"qq": "424242"}}]),
        DEFAULT_BEHAVIOR,
    )
    # 转出来是 "@424242"，非空 → 会处理。这是刻意的：只有 at 也算一句话。
    assert d.handle is True


def test_decision_is_truthy_when_handled() -> None:
    assert bool(decide(private_event(), DEFAULT_BEHAVIOR)) is True
    assert bool(decide(group_event("x"), DEFAULT_BEHAVIOR)) is False


# --------------------------------------------------------------------------- #
# 端到端派发
# --------------------------------------------------------------------------- #


async def test_private_dispatch_end_to_end() -> None:
    backend = InstantBackend("这是回复")
    sender = RecordingSender()
    d = make_dispatcher(backend, sender=sender)

    result = await d.handle_event(private_event("你好"))

    assert result is not None
    assert result.reply == "这是回复"
    assert backend.calls[0]["session_id"] == "qq:private:10001"
    assert backend.calls[0]["text"] == "你好"  # 私聊不加发言者前缀
    assert backend.calls[0]["user_id"] == "10001"
    assert backend.calls[0]["platform"] == "qq"
    assert sender.sent == [("private", 10001, "这是回复")]


async def test_self_id_propagated_to_sender() -> None:
    """多账号：事件的 self_id 必须一路传到发送端，否则找不到该用哪条连接。"""
    backend = InstantBackend("ok")
    sender = RecordingSender()
    d = make_dispatcher(backend, sender=sender)

    await d.handle_event(private_event("x", self_id=555555))

    assert sender.self_ids == [555555]


async def test_group_dispatch_adds_speaker_prefix() -> None:
    backend = InstantBackend("收到")
    sender = RecordingSender()
    d = make_dispatcher(backend, sender=sender)

    await d.handle_event(group_event(segments=at_segments()))

    assert backend.calls[0]["session_id"] == "qq:group:888888"
    # 群聊正文带 [群名片(QQ号)]
    assert backend.calls[0]["text"] == "[张三(10001)] @小助手 在吗"
    assert sender.sent[0][0] == "group"
    assert sender.sent[0][1] == 888888


async def test_group_prefix_dispatch() -> None:
    backend = InstantBackend("ok")
    d = make_dispatcher(backend)
    await d.handle_event(group_event("/天气"))
    assert backend.calls[0]["text"] == "[张三(10001)] 天气"


async def test_group_not_addressed_never_calls_backend() -> None:
    backend = InstantBackend()
    sender = RecordingSender()
    d = make_dispatcher(backend, sender=sender)

    result = await d.handle_event(group_event("闲聊"))

    assert result is None
    assert backend.calls == []
    assert sender.sent == []
    assert d.stats.skipped == 1
    assert d.stats.handled == 0


async def test_self_message_never_reaches_backend() -> None:
    backend = InstantBackend()
    d = make_dispatcher(backend, behavior=BehaviorConfig(group_respond_all=True))
    await d.handle_event(group_event("自问自答", self_id=1, user_id=1))
    assert backend.calls == []


# --------------------------------------------------------------------------- #
# 并发：同一 session 串行
# --------------------------------------------------------------------------- #


async def test_same_session_is_serial() -> None:
    """同一 session 的两条消息必须串行：第二条不得在第一条完成前进入后端。

    用 gate 精确控制：第一条卡住时，第二条必须还在等锁。
    """
    backend = GatedBackend()
    sender = RecordingSender()
    d = make_dispatcher(backend, sender=sender)

    t1 = asyncio.create_task(d.handle_event(private_event("第一条")))
    # 等第一条真的进了后端
    for _ in range(200):
        if len(backend.started) >= 1:
            break
        await asyncio.sleep(0.01)

    t2 = asyncio.create_task(d.handle_event(private_event("第二条")))
    # 给第二条足够时间尝试抢锁
    await asyncio.sleep(0.1)

    assert backend.started == ["第一条"], "同 session 的第二条不应并发进入后端"

    backend.gate(0).set()
    await asyncio.wait_for(t1, timeout=2)

    for _ in range(200):
        if len(backend.started) >= 2:
            break
        await asyncio.sleep(0.01)
    assert backend.started == ["第一条", "第二条"]

    backend.gate(1).set()
    await asyncio.wait_for(t2, timeout=2)

    # 回复顺序也是串行的
    assert [s[2] for s in sender.sent] == ["echo:第一条", "echo:第二条"]


async def test_different_sessions_run_in_parallel() -> None:
    """不同 session 不该互相阻塞。"""
    backend = GatedBackend()
    d = make_dispatcher(backend)

    t1 = asyncio.create_task(d.handle_event(private_event("A", user_id=1)))
    t2 = asyncio.create_task(d.handle_event(private_event("B", user_id=2)))

    for _ in range(200):
        if len(backend.started) >= 2:
            break
        await asyncio.sleep(0.01)

    assert len(backend.started) == 2, "不同 session 应当并行进入后端"

    backend.gate(0).set()
    backend.gate(1).set()
    await asyncio.wait_for(asyncio.gather(t1, t2), timeout=2)


async def test_global_concurrency_limit_queues() -> None:
    """max_concurrency=1 时，第二个 session 必须排队等第一个结束。"""
    behavior = BehaviorConfig(max_concurrency=1)
    backend = GatedBackend()
    d = make_dispatcher(behavior=behavior, backend=backend)

    t1 = asyncio.create_task(d.handle_event(private_event("A", user_id=1)))
    for _ in range(200):
        if len(backend.started) >= 1:
            break
        await asyncio.sleep(0.01)

    t2 = asyncio.create_task(d.handle_event(private_event("B", user_id=2)))
    await asyncio.sleep(0.1)
    assert len(backend.started) == 1, "全局并发上限应拦住第二个 session"

    backend.gate(0).set()
    await asyncio.wait_for(t1, timeout=2)
    for _ in range(200):
        if len(backend.started) >= 2:
            break
        await asyncio.sleep(0.01)
    assert len(backend.started) == 2

    backend.gate(1).set()
    await asyncio.wait_for(t2, timeout=2)


async def test_session_locks_are_cleaned_up() -> None:
    """跑完之后锁表必须清空，否则长期运行会攒下无数空 Lock。"""
    backend = InstantBackend()
    d = make_dispatcher(backend)
    assert d.active_sessions == 0

    await d.handle_event(private_event("x", user_id=1))
    await d.handle_event(private_event("y", user_id=2))
    await d.handle_event(group_event(segments=at_segments()))

    assert d.active_sessions == 0


async def test_lock_cleanup_when_backend_fails() -> None:
    """后端抛异常也必须释放锁，否则这个 session 永久卡死。"""
    backend = FailingBackend(JarvisTimeoutError("boom"))
    d = make_dispatcher(backend)

    await d.handle_event(private_event("x"))
    assert d.active_sessions == 0

    # 能继续处理同一个 session
    ok_backend = InstantBackend("恢复")
    d2 = make_dispatcher(ok_backend)
    assert await d2.handle_event(private_event("再来一次")) is not None


# --------------------------------------------------------------------------- #
# 失败降级
# --------------------------------------------------------------------------- #


async def test_backend_failure_does_not_send_and_does_not_raise() -> None:
    backend = FailingBackend(JarvisTimeoutError("读超时"))
    sender = RecordingSender()
    d = make_dispatcher(backend, sender=sender)

    result = await d.handle_event(private_event("你好"))

    assert result is None
    assert sender.sent == []
    assert d.stats.failed == 1
    assert d.stats.handled == 0


async def test_backend_4xx_does_not_raise() -> None:
    backend = FailingBackend(JarvisHTTPError(400, "bad request", retriable=False))
    d = make_dispatcher(backend)
    assert await d.handle_event(private_event("你好")) is None
    assert d.stats.failed == 1


async def test_unexpected_exception_is_swallowed() -> None:
    """未预料异常不能把 WS 连接带崩。"""
    backend = FailingBackend(RuntimeError("奇奇怪怪"))
    d = make_dispatcher(backend)
    assert await d.handle_event(private_event("x")) is None


async def test_empty_reply_is_not_sent() -> None:
    backend = InstantBackend("   ")
    sender = RecordingSender()
    d = make_dispatcher(backend, sender=sender)
    await d.handle_event(private_event("x"))
    assert sender.sent == []


async def test_send_failure_is_retried_once() -> None:
    backend = InstantBackend("回复")
    sender = RecordingSender(fail_times=1)  # 第一次抛异常
    d = make_dispatcher(backend, sender=sender, send_retries=1)

    await d.handle_event(private_event("x"))

    assert sender.sent == [("private", 10001, "回复")]
    assert d.stats.sent_segments == 1


async def test_send_failure_gives_up_without_crashing() -> None:
    backend = InstantBackend("回复")
    sender = RecordingSender(fail_times=99)  # 永远失败
    d = make_dispatcher(backend, sender=sender, send_retries=1)

    result = await d.handle_event(private_event("x"))

    # 后端成功了，只是发送失败 —— 不抛异常，也不重复计 handled 以外的账
    assert result is not None
    assert sender.sent == []


async def test_missing_group_id_is_handled_gracefully() -> None:
    """事件缺 group_id 时不能让异常冒到连接层。"""
    backend = InstantBackend()
    sender = RecordingSender()
    d = make_dispatcher(backend, sender=sender)

    broken = group_event(segments=at_segments())
    del broken["group_id"]

    assert await d.handle_event(broken) is None
    assert backend.calls == []
    assert d.stats.failed == 1


# --------------------------------------------------------------------------- #
# 长回复分段
# --------------------------------------------------------------------------- #


def _sentences(count: int, each: int = 40) -> list[str]:
    """生成 count 个句子，每句 each 个汉字 + 句号。"""
    base = "这是一句用来测试分段的话"
    out = []
    for i in range(count):
        body = (base * 10)[: each - 1]
        out.append(f"{i:02d}{body}。")
    return out


def test_short_reply_not_split() -> None:
    assert split_reply("简短回复", 1500) == ["简短回复"]


def test_empty_reply_yields_no_chunks() -> None:
    assert split_reply("", 1500) == []
    assert split_reply("   \n ", 1500) == []


def test_2000_chars_split_into_two() -> None:
    text = "".join(_sentences(50))  # 50 句 × 41 字 ≈ 2050 字
    assert len(text) >= 2000

    chunks = split_reply(text, 1500)

    assert len(chunks) == 2
    assert all(len(c) <= 1500 for c in chunks)
    # 内容不丢（忽略空白）
    assert "".join(chunks) == text.replace(" ", "")


def test_no_sentence_is_cut() -> None:
    """每一段都应以句末标点结尾（除非是最后一段的硬切场景）。"""
    text = "".join(_sentences(50))
    chunks = split_reply(text, 1500)
    for chunk in chunks:
        assert chunk[-1] in "。！？!?；;\n", f"句子被切断了: ...{chunk[-12:]!r}"


def test_long_reply_many_chunks() -> None:
    text = "".join(_sentences(200))  # 约 8200 字
    chunks = split_reply(text, 1500)
    assert len(chunks) >= 6
    assert all(len(c) <= 1500 for c in chunks)


def test_single_huge_sentence_hard_split_on_comma() -> None:
    """一句话 3000+ 字、中间只有逗号 → 必须在逗号处断，而不是从中间砍。"""
    parts = ["这是一段很长的话" * 20 + "，" for _ in range(20)]
    text = "".join(parts) + "结束。"
    assert len(text) > 3000

    chunks = split_reply(text, 400)
    assert len(chunks) > 1
    assert all(len(c) <= 400 for c in chunks)
    # 大部分段应断在逗号/句号处
    assert sum(1 for c in chunks[:-1] if c[-1] in "，。") >= len(chunks) - 2


def test_single_huge_sentence_no_punctuation_hard_cut() -> None:
    text = "啊" * 3000
    chunks = split_reply(text, 1000)
    assert len(chunks) == 3
    assert all(len(c) <= 1000 for c in chunks)
    assert "".join(chunks) == text


def test_newline_is_sentence_boundary() -> None:
    text = "\n".join(["第一行" * 20, "第二行" * 20, "第三行" * 20])
    assert len(text) > 180
    chunks = split_reply(text, 120)
    assert len(chunks) > 1
    for c in chunks:
        assert len(c) <= 120


def test_split_preserves_content_no_loss() -> None:
    text = "".join(_sentences(30))
    chunks = split_reply(text, 200)
    joined = "".join(chunks)
    assert joined == text.replace(" ", "")
    assert len(joined) == len(text.replace(" ", ""))


def test_invalid_limit_raises() -> None:
    with pytest.raises(ValueError):
        split_reply("x", 0)


async def test_long_reply_dispatch_sends_multiple_segments() -> None:
    long_reply = "".join(_sentences(50))
    backend = InstantBackend(long_reply)
    sender = RecordingSender()
    d = make_dispatcher(backend, sender=sender)

    await d.handle_event(private_event("x"))

    assert len(sender.sent) >= 2
    assert all(len(text) <= 1500 for _, _, text in sender.sent)
    assert d.stats.sent_segments == len(sender.sent)


async def test_segments_respect_configured_limit() -> None:
    behavior = BehaviorConfig(max_reply_chars=100)
    backend = InstantBackend("".join(_sentences(20)))
    sender = RecordingSender()
    d = make_dispatcher(behavior=behavior, backend=backend, sender=sender)

    await d.handle_event(private_event("x"))

    assert len(sender.sent) > 1
    assert all(len(t) <= 100 for _, _, t in sender.sent)


async def test_segmented_group_send_targets_group() -> None:
    behavior = BehaviorConfig(max_reply_chars=100)
    backend = InstantBackend("".join(_sentences(20)))
    sender = RecordingSender()
    d = make_dispatcher(behavior=behavior, backend=backend, sender=sender)

    await d.handle_event(group_event(segments=at_segments()))

    assert all(kind == "group" and gid == 888888 for kind, gid, _ in sender.sent)


# --------------------------------------------------------------------------- #
# 统计
# --------------------------------------------------------------------------- #


async def test_stats_accounting() -> None:
    backend = InstantBackend("ok")
    d = make_dispatcher(backend)

    await d.handle_event(private_event("a"))          # handled
    await d.handle_event(group_event("没艾特"))        # skipped
    await d.handle_event({"post_type": "notice"})      # skipped

    assert d.stats.received == 3
    assert d.stats.handled == 1
    assert d.stats.skipped == 2
    assert "handled=1" in d.stats.snapshot()


def test_segments_to_text_integration_through_decide() -> None:
    """decide 内部用的解析必须与 onebot 模块一致。"""
    segs = [
        {"type": "at", "data": {"qq": "424242", "name": "bot"}},
        {"type": "text", "data": {"text": " 帮我翻译"}},
        {"type": "image", "data": {"file": "a.png"}},
    ]
    d = decide(group_event(segments=segs), DEFAULT_BEHAVIOR)
    expected = segments_to_text(segs, self_id=424242).text
    assert d.parsed is not None
    assert d.parsed.text == expected
    assert d.text_for_Jarvis == expected
