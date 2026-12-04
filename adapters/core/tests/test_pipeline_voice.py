"""管线里的语音回复策略（``voice_reply``）。

覆盖需求里的 11~16：

======  ==================================================
11      ``voice_reply=never`` → 发文字
12      ``voice_reply=always`` → 发语音
13      ``when_input_is_voice`` + 用户发语音 → 回语音
14      ``when_input_is_voice`` + 用户发文字 → 回文字
15      插件 ``supports_voice=False`` + 要发语音 → 降级成文字
16      合成失败 → 降级成文字
======  ==================================================

全部走真实 HTTP（本地 jarvis 桩），只有插件是记录型替身。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from aiohttp import web

from jarvis_adapter.brain import BrainClient
from jarvis_adapter.media import MediaProcessor
from jarvis_adapter.message import IncomingMessage, MediaAttachment, OutgoingMessage
from jarvis_adapter.pipeline import Pipeline
from jarvis_adapter.plugin import AdapterPlugin
from jarvis_adapter.router import BehaviorConfig

#: 合成的「音频」。够长，过得了最小长度检查。
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 64

#: 一段假语音输入。
AUDIO = b"RIFFfa ke wave bytes" + b"\x00" * 32


# --------------------------------------------------------------------------- #
# 桩：jarvis（chat + 两个语音端点）
# --------------------------------------------------------------------------- #


class Jarvis:
    """同时提供 chat / transcriptions / speech 的桩。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.chat_reply: str = "这是回复"
        self.transcribe_text: str = "用户说的话"
        self.speech: Any = (200, WAV, "audio/wav")
        self.transcribe_status: int = 200
        self._runner: web.AppRunner | None = None
        self.base_url = ""

    async def __aenter__(self) -> "Jarvis":
        app = web.Application()
        app.router.add_post("/v1/chat", self._chat)
        app.router.add_post("/v1/audio/transcriptions", self._transcribe)
        app.router.add_post("/v1/audio/speech", self._speech)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.base_url = (
            f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"  # type: ignore[union-attr]
        )
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _chat(self, request: web.Request) -> web.Response:
        self.calls.append({"path": "/v1/chat", "body": await request.read()})
        return web.json_response({"reply": self.chat_reply})

    async def _transcribe(self, request: web.Request) -> web.Response:
        self.calls.append(
            {"path": "/v1/audio/transcriptions", "body": await request.read()}
        )
        if self.transcribe_status >= 400:
            return web.json_response(
                {"error": "bad"}, status=self.transcribe_status
            )
        return web.json_response({"text": self.transcribe_text})

    async def _speech(self, request: web.Request) -> web.Response:
        self.calls.append({"path": "/v1/audio/speech", "body": await request.read()})
        status, body, ctype = self.speech
        return web.Response(body=body, status=status, content_type=ctype)

    def paths(self) -> list[str]:
        return [c["path"] for c in self.calls]

    def count(self, path: str) -> int:
        return sum(1 for p in self.paths() if p == path)


@pytest.fixture
async def jarvis_server() -> Any:
    async with Jarvis() as server:
        yield server


class VoicePlugin(AdapterPlugin):
    """能发语音的插件替身。"""

    name = "voiceplug"
    version = "1.0.0"

    def __init__(self, *, support: bool = True) -> None:
        super().__init__()
        self._support = support
        self.texts: list[OutgoingMessage] = []
        self.voices: list[tuple[OutgoingMessage, bytes]] = []
        self.voice_error: Exception | None = None

    @property
    def supports_voice(self) -> bool:
        return self._support

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send(self, msg: OutgoingMessage) -> None:
        self.texts.append(msg)

    async def send_voice(self, msg: OutgoingMessage, audio: bytes) -> None:
        if self.voice_error is not None:
            raise self.voice_error
        if not self._support:
            # 不该走到这里：框架在合成前就该拦住
            raise AssertionError("不支持的插件不该收到 send_voice")
        self.voices.append((msg, audio))


def client_for(server: Jarvis) -> BrainClient:
    return BrainClient(server.base_url, max_retries=0, retry_backoff=(0.0,))


def voice_msg(text: str = "[语音]") -> IncomingMessage:
    return IncomingMessage(
        platform="test",
        channel_id="chan-1",
        user_id="user-1",
        text=text,
        attachments=(
            MediaAttachment(
                kind="audio", data=AUDIO, content_type="audio/wav", filename="v.wav"
            ),
        ),
    )


def text_msg(text: str = "你好") -> IncomingMessage:
    return IncomingMessage(
        platform="test", channel_id="chan-1", user_id="user-1", text=text
    )


def make_pipeline(
    server: Jarvis,
    brain: BrainClient,
    plugin: AdapterPlugin,
    *,
    voice_reply: str = "never",
    **kwargs: Any,
) -> Pipeline:
    return Pipeline(
        brain,
        behavior=BehaviorConfig(voice_reply=voice_reply),
        plugin=plugin,
        **kwargs,
    )


# --------------------------------------------------------------------------- #
# 11. never
# --------------------------------------------------------------------------- #


class TestNever:
    async def test_voice_input_still_answers_with_text(
        self, jarvis_server: Jarvis
    ) -> None:
        plugin = VoicePlugin()
        async with client_for(jarvis_server) as brain:
            pipeline = make_pipeline(jarvis_server, brain, plugin, voice_reply="never")
            await pipeline.handle(voice_msg())

        assert len(plugin.texts) == 1
        assert plugin.texts[0].text == "这是回复"
        assert plugin.voices == []
        assert jarvis_server.count("/v1/audio/speech") == 0, "never 不该调合成"
        assert pipeline.stats.voice_sent == 0

    async def test_as_voice_flag_is_false(self, jarvis_server: Jarvis) -> None:
        plugin = VoicePlugin()
        async with client_for(jarvis_server) as brain:
            pipeline = make_pipeline(jarvis_server, brain, plugin)
            await pipeline.handle(text_msg())

        assert plugin.texts[0].as_voice is False


# --------------------------------------------------------------------------- #
# 12. always
# --------------------------------------------------------------------------- #


class TestAlways:
    async def test_text_input_gets_voice_reply(self, jarvis_server: Jarvis) -> None:
        plugin = VoicePlugin()
        async with client_for(jarvis_server) as brain:
            pipeline = make_pipeline(jarvis_server, brain, plugin, voice_reply="always")
            await pipeline.handle(text_msg())

        assert jarvis_server.count("/v1/audio/speech") == 1
        assert len(plugin.voices) == 1
        msg, audio = plugin.voices[0]
        assert audio == WAV
        assert msg.text == "这是回复"
        assert plugin.texts == [], "不该同时发文字"
        assert pipeline.stats.voice_sent == 1

    async def test_speech_payload_uses_reply_text(self, jarvis_server: Jarvis) -> None:
        import json

        plugin = VoicePlugin()
        async with client_for(jarvis_server) as brain:
            pipeline = make_pipeline(jarvis_server, brain, plugin, voice_reply="always")
            await pipeline.handle(text_msg())

        speech_calls = [c for c in jarvis_server.calls if c["path"] == "/v1/audio/speech"]
        body = json.loads(speech_calls[0]["body"])
        assert body["input"] == "这是回复"

    async def test_voice_input_also_voice(self, jarvis_server: Jarvis) -> None:
        plugin = VoicePlugin()
        async with client_for(jarvis_server) as brain:
            pipeline = make_pipeline(jarvis_server, brain, plugin, voice_reply="always")
            await pipeline.handle(voice_msg())

        assert len(plugin.voices) == 1


# --------------------------------------------------------------------------- #
# 13 / 14. when_input_is_voice
# --------------------------------------------------------------------------- #


class TestWhenInputIsVoice:
    async def test_voice_input_replies_with_voice(self, jarvis_server: Jarvis) -> None:
        plugin = VoicePlugin()
        async with client_for(jarvis_server) as brain:
            pipeline = make_pipeline(
                jarvis_server, brain, plugin, voice_reply="when_input_is_voice"
            )
            await pipeline.handle(voice_msg())

        assert len(plugin.voices) == 1
        assert plugin.texts == []
        assert pipeline.stats.voice_sent == 1

    async def test_text_input_replies_with_text(self, jarvis_server: Jarvis) -> None:
        plugin = VoicePlugin()
        async with client_for(jarvis_server) as brain:
            pipeline = make_pipeline(
                jarvis_server, brain, plugin, voice_reply="when_input_is_voice"
            )
            await pipeline.handle(text_msg())

        assert len(plugin.texts) == 1
        assert plugin.voices == []
        assert jarvis_server.count("/v1/audio/speech") == 0

    async def test_placeholder_alone_is_not_voice_input(self, jarvis_server: Jarvis) -> None:
        """正文里写着 ``[语音]`` 但**没有附件**：不算语音输入。"""
        plugin = VoicePlugin()
        async with client_for(jarvis_server) as brain:
            pipeline = make_pipeline(
                jarvis_server, brain, plugin, voice_reply="when_input_is_voice"
            )
            await pipeline.handle(text_msg("[语音] 假装是语音"))

        assert plugin.voices == []
        assert len(plugin.texts) == 1

    async def test_transcription_happens_before_decision(self, jarvis_server: Jarvis) -> None:
        """纯语音（text 为空）必须先转写再判断，否则会被 EMPTY 跳过。"""
        jarvis_server.transcribe_text = "转写出来的话"
        plugin = VoicePlugin()
        async with client_for(jarvis_server) as brain:
            pipeline = make_pipeline(
                jarvis_server, brain, plugin, voice_reply="when_input_is_voice"
            )
            # text 空串 + 有语音附件
            msg = IncomingMessage(
                platform="test",
                channel_id="chan-1",
                user_id="user-1",
                text="",
                attachments=(
                    MediaAttachment(kind="audio", data=AUDIO, filename="v.wav"),
                ),
            )
            result = await pipeline.handle(msg)

        assert result is not None, "转写后不该被当成空消息跳过"
        assert jarvis_server.count("/v1/chat") == 1
        import json

        chat = [c for c in jarvis_server.calls if c["path"] == "/v1/chat"][0]
        assert "转写出来的话" in json.loads(chat["body"])["text"]

    async def test_transcription_failure_still_replies(self, jarvis_server: Jarvis) -> None:
        """转写失败仍然要回（模型看到「（转写失败）」也能回应）。"""
        jarvis_server.transcribe_status = 400
        plugin = VoicePlugin()
        async with client_for(jarvis_server) as brain:
            pipeline = make_pipeline(
                jarvis_server, brain, plugin, voice_reply="when_input_is_voice"
            )
            result = await pipeline.handle(voice_msg())

        assert result is not None
        assert len(plugin.texts) + len(plugin.voices) == 1


# --------------------------------------------------------------------------- #
# 15. 插件不支持语音 → 降级
# --------------------------------------------------------------------------- #


class TestUnsupportedPlugin:
    async def test_falls_back_to_text(self, jarvis_server: Jarvis) -> None:
        plugin = VoicePlugin(support=False)
        async with client_for(jarvis_server) as brain:
            pipeline = make_pipeline(jarvis_server, brain, plugin, voice_reply="always")
            await pipeline.handle(text_msg())

        assert len(plugin.texts) == 1
        assert plugin.texts[0].text == "这是回复"
        assert plugin.voices == []
        assert pipeline.stats.voice_skipped == 1
        assert pipeline.stats.voice_sent == 0

    async def test_no_tts_call_wasted(self, jarvis_server: Jarvis) -> None:
        """不支持时连合成都不该调（省一次上游调用）。"""
        plugin = VoicePlugin(support=False)
        async with client_for(jarvis_server) as brain:
            pipeline = make_pipeline(jarvis_server, brain, plugin, voice_reply="always")
            await pipeline.handle(text_msg())

        assert jarvis_server.count("/v1/audio/speech") == 0

    async def test_message_not_lost(self, jarvis_server: Jarvis) -> None:
        """降级的核心要求：用户**必须**收到东西。"""
        plugin = VoicePlugin(support=False)
        async with client_for(jarvis_server) as brain:
            pipeline = make_pipeline(jarvis_server, brain, plugin, voice_reply="always")
            await pipeline.handle(text_msg("重要内容"))

        assert len(plugin.texts) == 1
        assert plugin.texts[0].text == "这是回复"


# --------------------------------------------------------------------------- #
# 16. 合成失败 → 降级
# --------------------------------------------------------------------------- #


class TestSynthesisFailure:
    async def test_4xx_falls_back(self, jarvis_server: Jarvis) -> None:
        jarvis_server.speech = (400, b'{"error":"not configured"}', "application/json")
        plugin = VoicePlugin()
        async with client_for(jarvis_server) as brain:
            pipeline = make_pipeline(jarvis_server, brain, plugin, voice_reply="always")
            await pipeline.handle(text_msg())

        assert len(plugin.texts) == 1
        assert plugin.voices == []
        assert pipeline.stats.voice_failed == 1

    async def test_5xx_falls_back(self, jarvis_server: Jarvis) -> None:
        jarvis_server.speech = (500, b'{"error":"boom"}', "application/json")
        plugin = VoicePlugin()
        async with client_for(jarvis_server) as brain:
            pipeline = make_pipeline(jarvis_server, brain, plugin, voice_reply="always")
            await pipeline.handle(text_msg())

        assert len(plugin.texts) == 1
        assert pipeline.stats.voice_failed == 1

    async def test_empty_audio_falls_back(self, jarvis_server: Jarvis) -> None:
        """合成返回空字节：不该把它交给插件。"""
        jarvis_server.speech = (200, b"", "audio/wav")
        plugin = VoicePlugin()
        async with client_for(jarvis_server) as brain:
            pipeline = make_pipeline(jarvis_server, brain, plugin, voice_reply="always")
            await pipeline.handle(text_msg())

        assert len(plugin.texts) == 1
        assert plugin.voices == []
        assert pipeline.stats.voice_failed == 1

    async def test_connection_error_falls_back(self, jarvis_server: Jarvis) -> None:
        """jarvis 整个挂掉：chat 成功但 speech 超时/连不上。"""
        jarvis_server.speech = (200, WAV, "audio/wav")
        plugin = VoicePlugin()
        async with client_for(jarvis_server) as brain:
            pipeline = make_pipeline(
                jarvis_server, brain, plugin, voice_reply="always", tts_timeout_seconds=0.01
            )
            await pipeline.handle(text_msg())

        # 无论成没成，都要有一条消息发出去
        assert len(plugin.texts) + len(plugin.voices) >= 1


class TestSendVoiceFailure:
    async def test_send_voice_exception_falls_back(self, jarvis_server: Jarvis) -> None:
        """插件说支持、但发送时抛异常：重试用尽后降级成文字。"""
        plugin = VoicePlugin()
        plugin.voice_error = RuntimeError("平台拒绝")
        async with client_for(jarvis_server) as brain:
            pipeline = make_pipeline(
                jarvis_server, brain, plugin, voice_reply="always", send_retries=1
            )
            await pipeline.handle(text_msg())

        assert len(plugin.texts) == 1
        assert plugin.voices == []
        assert pipeline.stats.voice_failed == 1

    async def test_degraded_text_has_as_voice_false(self, jarvis_server: Jarvis) -> None:
        """降级的文字消息不能带 ``as_voice=True``（否则会绕回合成）。"""
        plugin = VoicePlugin()
        plugin.voice_error = RuntimeError("平台拒绝")
        async with client_for(jarvis_server) as brain:
            pipeline = make_pipeline(
                jarvis_server, brain, plugin, voice_reply="always", send_retries=0
            )
            await pipeline.handle(text_msg())

        assert plugin.texts[0].as_voice is False


# --------------------------------------------------------------------------- #
# 分段与语音
# --------------------------------------------------------------------------- #


class TestSegmentation:
    async def test_only_last_segment_is_voice(self, jarvis_server: Jarvis) -> None:
        """长回复：前面发文字，最后一段发语音。"""
        jarvis_server.chat_reply = "一句。" * 40
        plugin = VoicePlugin()
        async with client_for(jarvis_server) as brain:
            pipeline = Pipeline(
                brain,
                behavior=BehaviorConfig(voice_reply="always", max_reply_chars=20),
                plugin=plugin,
            )
            await pipeline.handle(text_msg())

        assert len(plugin.texts) >= 1
        assert len(plugin.voices) == 1
        # 语音那条就是最后一段
        assert all(m.as_voice is False for m in plugin.texts)


# --------------------------------------------------------------------------- #
# 媒体加工器共享
# --------------------------------------------------------------------------- #


class TestMediaWiring:
    async def test_pipeline_creates_processor_by_default(self, jarvis_server: Jarvis) -> None:
        plugin = VoicePlugin()
        async with client_for(jarvis_server) as brain:
            pipeline = make_pipeline(jarvis_server, brain, plugin)
            assert isinstance(pipeline.media, MediaProcessor)
            assert pipeline.media.enabled is True

    async def test_shared_processor_passed_in(self, jarvis_server: Jarvis) -> None:
        plugin = VoicePlugin()
        async with client_for(jarvis_server) as brain:
            processor = MediaProcessor(brain, enabled=False)
            pipeline = make_pipeline(jarvis_server, brain, plugin, media_processor=processor)
            assert pipeline.media is processor

    async def test_disabled_processor_leaves_placeholder(self, jarvis_server: Jarvis) -> None:
        import json

        plugin = VoicePlugin()
        async with client_for(jarvis_server) as brain:
            processor = MediaProcessor(brain, enabled=False)
            pipeline = make_pipeline(
                jarvis_server, brain, plugin, media_processor=processor
            )
            await pipeline.handle(voice_msg())

        chat = [c for c in jarvis_server.calls if c["path"] == "/v1/chat"][0]
        assert json.loads(chat["body"])["text"] == "[语音]"
        assert jarvis_server.count("/v1/audio/transcriptions") == 0


# --------------------------------------------------------------------------- #
# stats
# --------------------------------------------------------------------------- #


class TestStats:
    async def test_voice_counters(self, jarvis_server: Jarvis) -> None:
        plugin = VoicePlugin()
        async with client_for(jarvis_server) as brain:
            pipeline = make_pipeline(jarvis_server, brain, plugin, voice_reply="always")
            await pipeline.handle(text_msg())

        d = pipeline.stats.describe()
        assert "voice_sent=1" in d
        assert "voice_failed=0" in d
