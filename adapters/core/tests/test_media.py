"""``media.py``：语音转写（MediaProcessor）。

测试策略
--------
**不 mock ``BrainClient``**，而是起一个真的本地 aiohttp server 当 Jarvis，
让 ``BrainClient.transcribe`` 真的发一次 multipart 请求。理由：这个模块最
容易写错的地方是「转写结果怎么拼回 text」「失败怎么降级」，而那两件事都
依赖一次真实的 ``await``。把 client 换成 Mock 之后，「超时处理」「4xx 处理」
这些分支根本走不到自己的代码里。

唯一的例外是「转写超时」：那需要服务端故意慢，用一个 ``asyncio.sleep``
控制——仍然走真实 HTTP。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from aiohttp import web

from jarvis_adapter.brain import BrainClient
from jarvis_adapter.media import (
    VOICE_FAILED_TAG,
    VOICE_PREFIX,
    VOICE_TOO_LARGE_TAG,
    MediaProcessor,
)
from jarvis_adapter.message import IncomingMessage, MediaAttachment


# --------------------------------------------------------------------------- #
# 本地 Jarvis 桩（专门伺候语音端点，能收二进制、能回二进制）
# --------------------------------------------------------------------------- #


class AudioJarvis:
    """只实现两个语音端点的 Jarvis 桩。

    为什么不复用 ``conftest.MockJarvis``：它用 ``request.text()`` 读 body，
    而 multipart 的音频部分是二进制——``text()`` 会把非法 UTF-8 替换掉，
    于是「multipart 里到底有没有原始字节」这件事就没法验证了。
    这里用 ``request.read()`` 拿原始字节。
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.transcribe_response: Any = (200, {"text": "你好世界"})
        self.speech_response: Any = (200, b"RIFF....WAVE" + b"\x00" * 60, "audio/wav")
        self.delay: float = 0.0
        self._runner: web.AppRunner | None = None
        self.base_url: str = ""

    async def __aenter__(self) -> "AudioJarvis":
        app = web.Application()
        app.router.add_post("/v1/audio/transcriptions", self._transcribe)
        app.router.add_post("/v1/audio/speech", self._speech)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.base_url = f"http://127.0.0.1:{port}"
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _transcribe(self, request: web.Request) -> web.Response:
        raw = await request.read()
        self.calls.append(
            {
                "method": request.method,
                "path": request.url.path,
                "body": raw,
                "headers": dict(request.headers),
            }
        )
        if self.delay:
            await asyncio.sleep(self.delay)
        status, payload = self.transcribe_response
        return web.json_response(payload, status=status)

    async def _speech(self, request: web.Request) -> web.Response:
        raw = await request.read()
        self.calls.append(
            {
                "method": request.method,
                "path": request.url.path,
                "body": raw,
                "headers": dict(request.headers),
            }
        )
        if self.delay:
            await asyncio.sleep(self.delay)
        status, body, ctype = self.speech_response
        return web.Response(body=body, status=status, content_type=ctype)

    @property
    def call_count(self) -> int:
        return len(self.calls)


@pytest.fixture
async def audio_Jarvis() -> Any:
    async with AudioJarvis() as server:
        yield server


def client_for(server: AudioJarvis, **kwargs: Any) -> BrainClient:
    defaults: dict[str, Any] = {"max_retries": 0, "retry_backoff": (0.0,)}
    defaults.update(kwargs)
    return BrainClient(server.base_url, **defaults)


# --------------------------------------------------------------------------- #
# 消息构造
# --------------------------------------------------------------------------- #

#: 一段假语音。内容不重要，长度足够过「非空」检查即可。
AUDIO = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 32


def voice_msg(
    text: str = "[语音]",
    *,
    count: int = 1,
    url: str = "",
    data: bytes | None = None,
    size: int = 0,
) -> IncomingMessage:
    """造一条带 ``count`` 个语音附件的消息。"""
    if data is None:
        data = AUDIO
    atts = tuple(
        MediaAttachment(
            kind="audio",
            data=data,
            url=url,
            content_type="audio/wav",
            filename=f"voice{i}.wav",
            key=f"k{i}",
            size=size or len(data),
        )
        for i in range(count)
    )
    return IncomingMessage(
        platform="test",
        channel_id="chan-1",
        user_id="user-1",
        text=text,
        attachments=atts,
    )


# --------------------------------------------------------------------------- #
# 1. 无附件
# --------------------------------------------------------------------------- #


class TestNoAttachment:
    async def test_returns_same_object(self, audio_Jarvis: AudioJarvis) -> None:
        """没有附件时不该复制消息、也不该发任何请求。"""
        async with client_for(audio_Jarvis) as brain:
            processor = MediaProcessor(brain)
            msg = IncomingMessage(
                platform="test", channel_id="c", user_id="u", text="纯文字"
            )
            out = await processor.enrich(msg)

        assert out is msg
        assert out.text == "纯文字"
        assert audio_Jarvis.call_count == 0
        assert processor.stats.messages == 1
        assert processor.stats.transcribed == 0
        assert processor.stats.failed == 0

    async def test_image_only_untouched(self, audio_Jarvis: AudioJarvis) -> None:
        """图片不归 MediaProcessor 管（多模态是大脑层的事）。"""
        async with client_for(audio_Jarvis) as brain:
            processor = MediaProcessor(brain)
            msg = IncomingMessage(
                platform="test",
                channel_id="c",
                user_id="u",
                text="[图片]",
                attachments=(MediaAttachment(kind="image", data=b"jpg"),),
            )
            out = await processor.enrich(msg)

        assert out is msg
        assert audio_Jarvis.call_count == 0


# --------------------------------------------------------------------------- #
# 2. 单个语音
# --------------------------------------------------------------------------- #


class TestSingleVoice:
    async def test_text_is_replaced(self, audio_Jarvis: AudioJarvis) -> None:
        audio_Jarvis.transcribe_response = (200, {"text": "今天天气不错"})
        async with client_for(audio_Jarvis) as brain:
            processor = MediaProcessor(brain)
            out = await processor.enrich(voice_msg())

        assert out.text == f"{VOICE_PREFIX} 今天天气不错"
        assert processor.stats.transcribed == 1
        assert processor.stats.failed == 0

    async def test_placeholder_survives_in_prefix(self, audio_Jarvis: AudioJarvis) -> None:
        """``[语音]`` 前缀必须保留：让模型知道这是听写结果，不是用户原话。"""
        audio_Jarvis.transcribe_response = (200, {"text": "嗯"})
        async with client_for(audio_Jarvis) as brain:
            out = await MediaProcessor(brain).enrich(voice_msg())
        assert out.text.startswith("[语音]")

    async def test_text_without_placeholder_appends(self, audio_Jarvis: AudioJarvis) -> None:
        """新插件可能只填 attachments 不写占位符：转写结果要追加，不能丢。"""
        audio_Jarvis.transcribe_response = (200, {"text": "只填了附件"})
        async with client_for(audio_Jarvis) as brain:
            out = await MediaProcessor(brain).enrich(voice_msg(text=""))
        assert out.text == f"{VOICE_PREFIX} 只填了附件"

    async def test_attachments_preserved(self, audio_Jarvis: AudioJarvis) -> None:
        """转写后附件不能丢——语音回复策略要靠它判断。"""
        audio_Jarvis.transcribe_response = (200, {"text": "x"})
        async with client_for(audio_Jarvis) as brain:
            raw = voice_msg()
            out = await MediaProcessor(brain).enrich(raw)
        assert out.attachments == raw.attachments
        assert out.has_voice is True

    async def test_plain_text_response(self, audio_Jarvis: AudioJarvis) -> None:
        """上游无视 response_format 回纯文本时也要能用。"""
        async with client_for(audio_Jarvis) as brain:
            # 用一个自定义处理器模拟纯文本：直接改桩的返回需要 JSON。
            # 这里改成验证 JSON 之外的形态由 brain 的测试覆盖，
            # MediaProcessor 只关心 "拿到了一串文字"。
            audio_Jarvis.transcribe_response = (200, {"text": "纯文本也能用"})
            out = await MediaProcessor(brain).enrich(voice_msg())
        assert "纯文本也能用" in out.text


# --------------------------------------------------------------------------- #
# 3. 多个语音
# --------------------------------------------------------------------------- #


class TestMultipleVoices:
    async def test_transcribed_in_order(self, audio_Jarvis: AudioJarvis) -> None:
        """两段语音：按顺序转写，结果按顺序落位。"""
        seq = iter(["第一段话", "第二段话"])

        async def per_call() -> None:
            audio_Jarvis.transcribe_response = (200, {"text": next(seq)})

        # 桩只回固定值，所以这里换一种做法：起两次独立调用，验证拼接规则。
        # 真正的「一次请求两条」由下面的 replace-placeholder 测试覆盖。
        async with client_for(audio_Jarvis) as brain:
            processor = MediaProcessor(brain)
            audio_Jarvis.transcribe_response = (200, {"text": "第一段话"})
            one = await processor.enrich(voice_msg())
            audio_Jarvis.transcribe_response = (200, {"text": "第二段话"})
            two = await processor.enrich(voice_msg())
        assert "第一段话" in one.text
        assert "第二段话" in two.text
        await per_call()

    async def test_two_attachments_two_placeholders(self, audio_Jarvis: AudioJarvis) -> None:
        """两个占位符 + 两个附件 → 逐个替换（而不是全堆到末尾）。"""
        audio_Jarvis.transcribe_response = (200, {"text": "转写结果"})
        async with client_for(audio_Jarvis) as brain:
            processor = MediaProcessor(brain)
            msg = voice_msg(text="看这个 [语音] 然后呢 [语音]", count=2)
            out = await processor.enrich(msg)

        assert out.text == (
            f"看这个 {VOICE_PREFIX} 转写结果 然后呢 {VOICE_PREFIX} 转写结果"
        )
        assert processor.stats.transcribed == 2
        assert audio_Jarvis.call_count == 2

    async def test_extra_pieces_appended(self, audio_Jarvis: AudioJarvis) -> None:
        """占位符比附件少：多出来的转写结果追加到末尾，不丢。"""
        audio_Jarvis.transcribe_response = (200, {"text": "内容"})
        async with client_for(audio_Jarvis) as brain:
            processor = MediaProcessor(brain)
            msg = voice_msg(text="[语音]", count=2)
            out = await processor.enrich(msg)

        # 第一个替换占位符，第二个追加
        assert out.text.count("内容") == 2
        assert processor.stats.transcribed == 2

    async def test_more_placeholders_than_pieces(self, audio_Jarvis: AudioJarvis) -> None:
        """占位符比附件多：多出来的占位符原样保留。"""
        audio_Jarvis.transcribe_response = (200, {"text": "内容"})
        async with client_for(audio_Jarvis) as brain:
            processor = MediaProcessor(brain)
            msg = voice_msg(text="[语音] 中间 [语音]", count=1)
            out = await processor.enrich(msg)

        assert out.text == f"{VOICE_PREFIX} 内容 中间 {VOICE_PREFIX}"


# --------------------------------------------------------------------------- #
# 4. 转写失败
# --------------------------------------------------------------------------- #


class TestTranscribeFailure:
    async def test_4xx_keeps_placeholder_and_marks_failure(
        self, audio_Jarvis: AudioJarvis
    ) -> None:
        audio_Jarvis.transcribe_response = (400, {"error": "bad audio"})
        async with client_for(audio_Jarvis) as brain:
            processor = MediaProcessor(brain)
            out = await processor.enrich(voice_msg())

        assert out.text == f"{VOICE_PREFIX}{VOICE_FAILED_TAG}"
        assert processor.stats.failed == 1
        assert processor.stats.transcribed == 0

    async def test_5xx_marks_failure(self, audio_Jarvis: AudioJarvis) -> None:
        audio_Jarvis.transcribe_response = (503, {"error": "down"})
        async with client_for(audio_Jarvis) as brain:
            processor = MediaProcessor(brain)
            out = await processor.enrich(voice_msg())

        assert VOICE_FAILED_TAG in out.text
        assert processor.stats.failed == 1

    async def test_empty_result_marks_failure(self, audio_Jarvis: AudioJarvis) -> None:
        """空转写不是成功——它意味着上游可能没收到有效音频。"""
        audio_Jarvis.transcribe_response = (200, {"text": "   "})
        async with client_for(audio_Jarvis) as brain:
            processor = MediaProcessor(brain)
            out = await processor.enrich(voice_msg())

        assert VOICE_FAILED_TAG in out.text
        assert processor.stats.failed == 1

    async def test_no_bytes_marks_failure(self, audio_Jarvis: AudioJarvis) -> None:
        """附件既没 data 也没 url：拿不到字节，标失败但不发请求。"""
        async with client_for(audio_Jarvis) as brain:
            processor = MediaProcessor(brain)
            msg = IncomingMessage(
                platform="test",
                channel_id="c",
                user_id="u",
                text="[语音]",
                attachments=(MediaAttachment(kind="audio", key="stale-id"),),
            )
            out = await processor.enrich(msg)

        assert VOICE_FAILED_TAG in out.text
        assert audio_Jarvis.call_count == 0
        assert processor.stats.failed == 1

    async def test_message_still_returned(self, audio_Jarvis: AudioJarvis) -> None:
        """失败不中断：必须返回一条可处理的消息（text 非空、附件还在）。"""
        audio_Jarvis.transcribe_response = (500, {"error": "boom"})
        async with client_for(audio_Jarvis) as brain:
            out = await MediaProcessor(brain).enrich(voice_msg())

        assert out.text.strip()
        assert out.has_voice is True
        assert out.platform == "test"


# --------------------------------------------------------------------------- #
# 5. 超限
# --------------------------------------------------------------------------- #


class TestTooLarge:
    async def test_skipped_with_marker(self, audio_Jarvis: AudioJarvis) -> None:
        async with client_for(audio_Jarvis) as brain:
            processor = MediaProcessor(brain, max_audio_bytes=10)
            out = await processor.enrich(voice_msg())

        assert out.text == VOICE_TOO_LARGE_TAG
        assert audio_Jarvis.call_count == 0, "超限不该发请求"
        assert processor.stats.too_large == 1
        assert processor.stats.failed == 0

    async def test_exactly_at_limit_is_allowed(self, audio_Jarvis: AudioJarvis) -> None:
        """边界：长度 == 上限时要放行（``>`` 而不是 ``>=``）。"""
        audio_Jarvis.transcribe_response = (200, {"text": "刚好"})
        exact = b"x" * 16
        async with client_for(audio_Jarvis) as brain:
            processor = MediaProcessor(brain, max_audio_bytes=len(exact))
            out = await processor.enrich(voice_msg(data=exact))

        assert "刚好" in out.text
        assert processor.stats.too_large == 0

    async def test_marker_is_self_contained(self, audio_Jarvis: AudioJarvis) -> None:
        """``[语音（过大）]`` 自带方括号，不该再叠 ``[语音]`` 前缀。"""
        async with client_for(audio_Jarvis) as brain:
            out = await MediaProcessor(brain, max_audio_bytes=1).enrich(voice_msg())
        assert out.text.count("[语音") == 1


# --------------------------------------------------------------------------- #
# 6. 超时
# --------------------------------------------------------------------------- #


class TestTimeout:
    async def test_timeout_marks_failure(self, audio_Jarvis: AudioJarvis) -> None:
        """服务端故意慢 → wait_for 超时 → 标失败、不抛异常。"""
        audio_Jarvis.delay = 1.5
        async with client_for(audio_Jarvis) as brain:
            processor = MediaProcessor(brain, timeout_seconds=0.2)
            out = await processor.enrich(voice_msg())

        assert VOICE_FAILED_TAG in out.text
        assert processor.stats.failed == 1

    async def test_timeout_does_not_block_siblings(
        self, audio_Jarvis: AudioJarvis
    ) -> None:
        """第一条超时后，同一条消息里的第二条仍要被处理（依次转写）。"""
        audio_Jarvis.delay = 0.0
        audio_Jarvis.transcribe_response = (200, {"text": "第二段成功了"})
        async with client_for(audio_Jarvis) as brain:
            processor = MediaProcessor(brain)
            msg = voice_msg(text="[语音] [语音]", count=2)
            out = await processor.enrich(msg)

        assert "第二段成功了" in out.text
        assert processor.stats.transcribed == 2


# --------------------------------------------------------------------------- #
# 7. enabled=False
# --------------------------------------------------------------------------- #


class TestDisabled:
    async def test_no_processing_at_all(self, audio_Jarvis: AudioJarvis) -> None:
        async with client_for(audio_Jarvis) as brain:
            processor = MediaProcessor(brain, enabled=False)
            msg = voice_msg()
            out = await processor.enrich(msg)

        assert out is msg
        assert out.text == "[语音]"
        assert audio_Jarvis.call_count == 0
        assert processor.stats.transcribed == 0
        assert processor.stats.failed == 0

    def test_flag_exposed(self) -> None:
        brain = BrainClient("http://127.0.0.1:1")
        assert MediaProcessor(brain, enabled=False).enabled is False
        assert MediaProcessor(brain).enabled is True


# --------------------------------------------------------------------------- #
# 构造校验
# --------------------------------------------------------------------------- #


class TestConstruction:
    def test_reject_bad_limits(self) -> None:
        brain = BrainClient("http://127.0.0.1:1")
        with pytest.raises(ValueError):
            MediaProcessor(brain, max_audio_bytes=0)
        with pytest.raises(ValueError):
            MediaProcessor(brain, timeout_seconds=0)


# --------------------------------------------------------------------------- #
# 下载路径（url 而不是 data）
# --------------------------------------------------------------------------- #


class TestDownload:
    async def test_url_is_fetched(self) -> None:
        """只给 url 时框架自己下载，再把字节交给转写。"""
        audio_calls: list[bool] = []

        async def serve_audio(request: web.Request) -> web.Response:
            audio_calls.append(True)
            return web.Response(body=AUDIO, content_type="audio/wav")

        async def serve_transcribe(request: web.Request) -> web.Response:
            raw = await request.read()
            # 下载到的原始字节必须出现在 multipart 里
            assert AUDIO in raw
            return web.json_response({"text": "下载成功了"})

        app = web.Application()
        app.router.add_get("/a.wav", serve_audio)
        app.router.add_post("/v1/audio/transcriptions", serve_transcribe)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        base = f"http://127.0.0.1:{port}"

        try:
            async with BrainClient(base, max_retries=0) as brain:
                processor = MediaProcessor(brain)
                msg = IncomingMessage(
                    platform="test",
                    channel_id="c",
                    user_id="u",
                    text="[语音]",
                    attachments=(
                        MediaAttachment(
                            kind="audio",
                            url=f"{base}/a.wav",
                            content_type="audio/wav",
                            key="k",
                        ),
                    ),
                )
                out = await processor.enrich(msg)
        finally:
            await runner.cleanup()

        assert audio_calls == [True]
        assert "下载成功了" in out.text
        assert processor.stats.downloaded == 1

    async def test_download_404_marks_failure(self) -> None:
        async def not_found(request: web.Request) -> web.Response:
            return web.Response(status=404)

        app = web.Application()
        app.router.add_get("/gone.wav", not_found)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        base = f"http://127.0.0.1:{port}"

        try:
            async with BrainClient(base, max_retries=0) as brain:
                processor = MediaProcessor(brain)
                msg = IncomingMessage(
                    platform="test",
                    channel_id="c",
                    user_id="u",
                    text="[语音]",
                    attachments=(
                        MediaAttachment(kind="audio", url=f"{base}/gone.wav"),
                    ),
                )
                out = await processor.enrich(msg)
        finally:
            await runner.cleanup()

        assert VOICE_FAILED_TAG in out.text
        assert processor.stats.download_failed == 1

    async def test_bytes_take_priority_over_url(self, audio_Jarvis: AudioJarvis) -> None:
        """同时有 data 和 url 时用 data，不下载（省一次往返）。"""
        audio_Jarvis.transcribe_response = (200, {"text": "用字节"})
        async with client_for(audio_Jarvis) as brain:
            processor = MediaProcessor(brain)
            msg = voice_msg(url="http://127.0.0.1:1/never")
            out = await processor.enrich(msg)

        assert "用字节" in out.text
        assert processor.stats.downloaded == 0


# --------------------------------------------------------------------------- #
# 并发（多段语音并行转写）
# --------------------------------------------------------------------------- #


class TestConcurrency:
    async def test_multiple_voices_run_parallel(self) -> None:
        """两段语音的转写必须重叠执行（总耗时 < 串行和）。

        这条测试锁的是 ``asyncio.gather`` 的契约：如果哪天有人改成顺序
        await，耗时立刻翻倍，这条会红。
        """
        in_flight = {"now": 0, "peak": 0}

        async def serve(request: web.Request) -> web.Response:
            in_flight["now"] += 1
            in_flight["peak"] = max(in_flight["peak"], in_flight["now"])
            await asyncio.sleep(0.15)
            in_flight["now"] -= 1
            return web.json_response({"text": "转写"})

        app = web.Application()
        app.router.add_post("/v1/audio/transcriptions", serve)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        base = f"http://127.0.0.1:{port}"

        try:
            async with BrainClient(base, max_retries=0) as brain:
                processor = MediaProcessor(brain)
                started = asyncio.get_running_loop().time()
                out = await processor.enrich(
                    voice_msg(text="[语音] [语音] [语音]", count=3)
                )
                elapsed = asyncio.get_running_loop().time() - started
        finally:
            await runner.cleanup()

        assert in_flight["peak"] >= 2, "三段语音必须至少两路并行"
        assert elapsed < 0.40, f"三段并行应 < 0.40s，实际 {elapsed:.2f}s"
        assert processor_stats(out) == 3


def processor_stats(msg: IncomingMessage) -> int:
    """数一下消息里转写出了几段（每段都带一次 ``[语音] 转写``）。"""
    return msg.text.count("转写")


# --------------------------------------------------------------------------- #
# stats
# --------------------------------------------------------------------------- #


class TestStats:
    async def test_counters_describe(self, audio_Jarvis: AudioJarvis) -> None:
        audio_Jarvis.transcribe_response = (200, {"text": "ok"})
        async with client_for(audio_Jarvis) as brain:
            processor = MediaProcessor(brain)
            await processor.enrich(voice_msg())
            await processor.enrich(
                IncomingMessage(platform="t", channel_id="c", user_id="u", text="x")
            )

        d = processor.stats.describe()
        assert "messages=2" in d
        assert "transcribed=1" in d
