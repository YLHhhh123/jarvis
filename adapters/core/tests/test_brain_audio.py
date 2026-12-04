"""``brain.py`` 的语音端点：``transcribe`` / ``synthesize``。

关键验证点
----------
1. **multipart 格式**：字段名必须是 ``file``（含 filename 与 Content-Type）、
   还有 ``model`` —— 只在字节层面可验证，所以用真的 HTTP server 收原始 body。
2. **二进制出参**：``synthesize`` 拿到的不是 JSON，Header 的 MIME 要能判对。
3. **4xx 必须抛**：语音失败会被上层降级，但降级的前提是错误能传出来。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from aiohttp import web

from jarvis_adapter.brain import (
    DEFAULT_AUDIO_MIME,
    MIN_AUDIO_OUTPUT_BYTES,
    BrainClient,
    mime_for_audio,
)
from jarvis_adapter.errors import (
    BrainBadRequest,
    BrainProtocolError,
    BrainServerError,
    BrainUnavailable,
)

#: 一段合法的 WAV 头 + 填充。长度要 >= MIN_AUDIO_OUTPUT_BYTES。
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 64


class AudioJarvis:
    """能收二进制、能回二进制的 Jarvis 桩。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.transcribe_response: Any = (200, {"text": "你好"})
        self.speech_response: Any = (200, WAV, "audio/wav")
        self.delay: float = 0.0
        self._runner: web.AppRunner | None = None
        self.base_url = ""

    async def __aenter__(self) -> "AudioJarvis":
        app = web.Application()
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

    async def _transcribe(self, request: web.Request) -> web.Response:
        raw = await request.read()
        self.calls.append(
            {"path": request.url.path, "body": raw, "headers": dict(request.headers)}
        )
        if self.delay:
            await asyncio.sleep(self.delay)
        status, payload = self.transcribe_response
        if isinstance(payload, bytes):
            # 模拟「无视 response_format 回纯文本」
            return web.Response(body=payload, status=status, content_type="text/plain")
        return web.json_response(payload, status=status)

    async def _speech(self, request: web.Request) -> web.Response:
        raw = await request.read()
        self.calls.append(
            {"path": request.url.path, "body": raw, "headers": dict(request.headers)}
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
# 8. transcribe：multipart 格式
# --------------------------------------------------------------------------- #


class TestTranscribeMultipart:
    async def test_fields_and_boundary(self, audio_Jarvis: AudioJarvis) -> None:
        audio = b"RIFFfakewavbytes"
        async with client_for(audio_Jarvis) as brain:
            text = await brain.transcribe(audio, "voice.wav")

        assert text == "你好"
        assert audio_Jarvis.call_count == 1
        call = audio_Jarvis.calls[0]
        assert call["path"] == "/v1/audio/transcriptions"

        ctype = call["headers"]["Content-Type"]
        assert ctype.startswith("multipart/form-data; boundary=")
        boundary = ctype.split("boundary=", 1)[1]

        body: bytes = call["body"]
        text_body = body.decode("utf-8", errors="replace")
        assert text_body.startswith(f"--{boundary}\r\n")
        assert text_body.rstrip().endswith(f"--{boundary}--")

        # file part：名字、filename、Content-Type 三样都要对
        assert 'Content-Disposition: form-data; name="file"; filename="voice.wav"' in text_body
        assert "Content-Type: audio/wav" in text_body
        assert audio in body, "原始音频字节必须原样出现在 multipart 里"

        # model 字段（OpenAI 规范必填）
        assert 'Content-Disposition: form-data; name="model"' in text_body

    async def test_language_field_only_when_given(self, audio_Jarvis: AudioJarvis) -> None:
        async with client_for(audio_Jarvis) as brain:
            await brain.transcribe(b"RIFFxx", "a.wav")
            await brain.transcribe(b"RIFFxx", "a.wav", "zh")

        first = audio_Jarvis.calls[0]["body"].decode("utf-8", errors="replace")
        second = audio_Jarvis.calls[1]["body"].decode("utf-8", errors="replace")
        assert 'name="language"' not in first
        assert 'name="language"' in second
        assert "\r\n\r\nzh" in second

    async def test_mime_follows_extension(self, audio_Jarvis: AudioJarvis) -> None:
        async with client_for(audio_Jarvis) as brain:
            await brain.transcribe(b"ID3xx", "a.mp3")
            await brain.transcribe(b"OggSxx", "b.ogg")
            await brain.transcribe(b"#!AMRxx", "c.amr")

        bodies = [
            c["body"].decode("utf-8", errors="replace") for c in audio_Jarvis.calls
        ]
        assert "Content-Type: audio/mpeg" in bodies[0]
        assert "Content-Type: audio/ogg" in bodies[1]
        assert "Content-Type: audio/amr" in bodies[2]

    async def test_no_extension_gets_wav(self, audio_Jarvis: AudioJarvis) -> None:
        """没扩展名要补一个：上游靠扩展名 + Content-Type 双判容器。"""
        async with client_for(audio_Jarvis) as brain:
            await brain.transcribe(b"RIFFxx", "noext")

        body = audio_Jarvis.calls[0]["body"].decode("utf-8", errors="replace")
        assert 'filename="noext.wav"' in body

    async def test_quotes_in_filename_neutralized(self, audio_Jarvis: AudioJarvis) -> None:
        """文件名里的引号会把 multipart 解析截断，必须换掉。"""
        async with client_for(audio_Jarvis) as brain:
            await brain.transcribe(b"RIFFxx", 'we"ird_name.wav')

        body = audio_Jarvis.calls[0]["body"].decode("utf-8", errors="replace")
        assert 'filename="we"ird' not in body
        assert 'filename="we_ird_name.wav"' in body

    async def test_crlf_in_filename_neutralized(self, audio_Jarvis: AudioJarvis) -> None:
        """CRLF 能把一个 part 提前结束掉，是 header 注入的经典入口。"""
        async with client_for(audio_Jarvis) as brain:
            await brain.transcribe(b"RIFFxx", "a\r\nX-Evil: 1.wav")

        body = audio_Jarvis.calls[0]["body"].decode("utf-8", errors="replace")
        assert "X-Evil" in body  # 变成了文件名的一部分
        assert "\r\nX-Evil" not in body, "不得作为独立 header 出现"

    async def test_path_stripped_from_filename(self, audio_Jarvis: AudioJarvis) -> None:
        """插件可能把整个本地路径当文件名传进来。"""
        async with client_for(audio_Jarvis) as brain:
            await brain.transcribe(b"RIFFxx", "/tmp/secret/voice.wav")
            await brain.transcribe(b"RIFFxx", r"C:\Users\me\voice2.wav")

        body = audio_Jarvis.calls[0]["body"].decode("utf-8", errors="replace")
        assert 'filename="voice.wav"' in body
        assert "secret" not in body

        # Windows 路径：反斜杠也是分隔符
        body2 = audio_Jarvis.calls[1]["body"].decode("utf-8", errors="replace")
        assert 'filename="voice2.wav"' in body2
        assert "Users" not in body2


# --------------------------------------------------------------------------- #
# transcribe：返回体形态
# --------------------------------------------------------------------------- #


class TestTranscribeResponse:
    async def test_plain_text_body(self, audio_Jarvis: AudioJarvis) -> None:
        """有的渠道无视 response_format 直接回纯文本。"""
        audio_Jarvis.transcribe_response = (200, "纯文本转写".encode())
        async with client_for(audio_Jarvis) as brain:
            assert await brain.transcribe(b"RIFFxx", "a.wav") == "纯文本转写"

    async def test_nested_text_field(self, audio_Jarvis: AudioJarvis) -> None:
        """``{"data": {"text": ...}}`` 这种包装也要认。"""
        audio_Jarvis.transcribe_response = (200, {"data": {"text": "嵌套"}})
        async with client_for(audio_Jarvis) as brain:
            assert await brain.transcribe(b"RIFFxx", "a.wav") == "嵌套"

    async def test_whitespace_trimmed(self, audio_Jarvis: AudioJarvis) -> None:
        audio_Jarvis.transcribe_response = (200, {"text": "  有空格  \n"})
        async with client_for(audio_Jarvis) as brain:
            assert await brain.transcribe(b"RIFFxx", "a.wav") == "有空格"


# --------------------------------------------------------------------------- #
# 9. synthesize：二进制 + content_type
# --------------------------------------------------------------------------- #


class TestSynthesize:
    async def test_returns_bytes_and_ctype(self, audio_Jarvis: AudioJarvis) -> None:
        async with client_for(audio_Jarvis) as brain:
            audio, ctype = await brain.synthesize("你好")

        assert audio == WAV
        assert ctype == "audio/wav"
        assert len(audio) >= MIN_AUDIO_OUTPUT_BYTES

    async def test_request_body_is_json(self, audio_Jarvis: AudioJarvis) -> None:
        import json

        async with client_for(audio_Jarvis) as brain:
            await brain.synthesize("要合成的话")

        import json as _json

        body = _json.loads(audio_Jarvis.calls[0]["body"])
        assert body["input"] == "要合成的话"
        assert "model" in body
        assert "voice" not in body, "没给 voice 时不该出现该字段"

    async def test_voice_is_sent_when_given(self, audio_Jarvis: AudioJarvis) -> None:
        import json as _json

        async with client_for(audio_Jarvis) as brain:
            await brain.synthesize("话", "zhide")

        body = _json.loads(audio_Jarvis.calls[0]["body"])
        assert body["voice"] == "zhide"

    async def test_accept_header(self, audio_Jarvis: AudioJarvis) -> None:
        async with client_for(audio_Jarvis) as brain:
            await brain.synthesize("x")

        assert "audio/*" in audio_Jarvis.calls[0]["headers"]["Accept"]

    async def test_mime_from_magic_when_header_missing(
        self, audio_Jarvis: AudioJarvis
    ) -> None:
        """header 被吞成 octet-stream 时看字节魔数。"""
        mp3 = b"ID3\x04\x00\x00" + b"\x00" * 60
        audio_Jarvis.speech_response = (200, mp3, "application/octet-stream")
        async with client_for(audio_Jarvis) as brain:
            audio, ctype = await brain.synthesize("x")

        assert ctype == "audio/mpeg"
        assert audio == mp3

    async def test_mime_falls_back_to_wav(self, audio_Jarvis: AudioJarvis) -> None:
        """两头都判不出时兜底 WAV（OpenAI 缺省就是 wav）。"""
        blob = b"\x00" * 100
        audio_Jarvis.speech_response = (200, blob, "application/octet-stream")
        async with client_for(audio_Jarvis) as brain:
            _, ctype = await brain.synthesize("x")

        assert ctype == DEFAULT_AUDIO_MIME

    async def test_empty_text_rejected_locally(self, audio_Jarvis: AudioJarvis) -> None:
        async with client_for(audio_Jarvis) as brain:
            with pytest.raises(BrainBadRequest):
                await brain.synthesize("   ")
        assert audio_Jarvis.call_count == 0

    async def test_json_200_is_protocol_error(self, audio_Jarvis: AudioJarvis) -> None:
        """200 但回 JSON = 上游把错误塞进成功响应（额度不足之类）。"""
        audio_Jarvis.speech_response = (
            200,
            b'{"error":{"message":"quota exceeded"}}',
            "application/json",
        )
        async with client_for(audio_Jarvis) as brain:
            with pytest.raises(BrainProtocolError) as exc:
                await brain.synthesize("x")
        assert "quota" in str(exc.value)

    async def test_tiny_body_is_protocol_error(self, audio_Jarvis: AudioJarvis) -> None:
        """20 字节不可能是正常音频。"""
        audio_Jarvis.speech_response = (200, b"tiny", "audio/wav")
        async with client_for(audio_Jarvis) as brain:
            with pytest.raises(BrainProtocolError):
                await brain.synthesize("x")

    async def test_empty_body_is_protocol_error(self, audio_Jarvis: AudioJarvis) -> None:
        audio_Jarvis.speech_response = (200, b"", "audio/wav")
        async with client_for(audio_Jarvis) as brain:
            with pytest.raises(BrainProtocolError):
                await brain.synthesize("x")


# --------------------------------------------------------------------------- #
# 10. 4xx 抛异常（两个端点）
# --------------------------------------------------------------------------- #


class TestUpstreamErrors:
    async def test_transcribe_4xx_raises_bad_request(
        self, audio_Jarvis: AudioJarvis
    ) -> None:
        audio_Jarvis.transcribe_response = (400, {"error": "unsupported format"})
        async with client_for(audio_Jarvis) as brain:
            with pytest.raises(BrainBadRequest) as exc:
                await brain.transcribe(b"RIFFxx", "a.wav")
        assert "400" in str(exc.value)
        assert audio_Jarvis.call_count == 1, "4xx 不该重试"

    async def test_transcribe_401_raises(self, audio_Jarvis: AudioJarvis) -> None:
        audio_Jarvis.transcribe_response = (401, {"error": "bad key"})
        async with client_for(audio_Jarvis) as brain:
            with pytest.raises(BrainBadRequest):
                await brain.transcribe(b"RIFFxx", "a.wav")

    async def test_transcribe_5xx_raises_server_error(
        self, audio_Jarvis: AudioJarvis
    ) -> None:
        audio_Jarvis.transcribe_response = (503, {"error": "down"})
        async with client_for(audio_Jarvis) as brain:
            with pytest.raises(BrainServerError):
                await brain.transcribe(b"RIFFxx", "a.wav")

    async def test_synthesize_4xx_raises(self, audio_Jarvis: AudioJarvis) -> None:
        audio_Jarvis.speech_response = (400, b'{"error":"bad"}', "application/json")
        async with client_for(audio_Jarvis) as brain:
            with pytest.raises(BrainBadRequest):
                await brain.synthesize("x")

    async def test_synthesize_5xx_raises_server_error(
        self, audio_Jarvis: AudioJarvis
    ) -> None:
        audio_Jarvis.speech_response = (500, b'{"error":"boom"}', "application/json")
        async with client_for(audio_Jarvis) as brain:
            with pytest.raises(BrainServerError):
                await brain.synthesize("x")

    async def test_timeout_raises_unavailable(self, audio_Jarvis: AudioJarvis) -> None:
        audio_Jarvis.delay = 1.0
        async with client_for(audio_Jarvis) as brain:
            with pytest.raises(BrainUnavailable):
                await brain.transcribe(b"RIFFxx", "a.wav", timeout=0.2)

    async def test_connection_refused_raises_unavailable(self) -> None:
        brain = BrainClient("http://127.0.0.1:1", max_retries=0)
        try:
            with pytest.raises(BrainUnavailable):
                await brain.transcribe(b"RIFFxx", "a.wav", timeout=1.0)
            with pytest.raises(BrainUnavailable):
                await brain.synthesize("x", timeout=1.0)
        finally:
            await brain.aclose()


# --------------------------------------------------------------------------- #
# 本地校验
# --------------------------------------------------------------------------- #


class TestLocalValidation:
    async def test_empty_audio_rejected(self, audio_Jarvis: AudioJarvis) -> None:
        async with client_for(audio_Jarvis) as brain:
            with pytest.raises(BrainBadRequest):
                await brain.transcribe(b"", "a.wav")
        assert audio_Jarvis.call_count == 0, "本地能判的错不该发出去"

    async def test_oversized_audio_rejected(self, audio_Jarvis: AudioJarvis) -> None:
        from jarvis_adapter.brain import MAX_TRANSCRIBE_BYTES

        async with client_for(audio_Jarvis) as brain:
            with pytest.raises(BrainBadRequest) as exc:
                await brain.transcribe(b"x" * (MAX_TRANSCRIBE_BYTES + 1), "a.wav")
        assert "上限" in str(exc.value)
        assert audio_Jarvis.call_count == 0

    async def test_bad_timeout_rejected(self, audio_Jarvis: AudioJarvis) -> None:
        async with client_for(audio_Jarvis) as brain:
            with pytest.raises(ValueError):
                await brain.transcribe(b"RIFFxx", "a.wav", timeout=0)
            with pytest.raises(ValueError):
                await brain.synthesize("x", timeout=-1)


# --------------------------------------------------------------------------- #
# mime_for_audio 单元
# --------------------------------------------------------------------------- #


class TestMime:
    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("a.wav", "audio/wav"),
            ("A.MP3", "audio/mpeg"),
            ("b.ogg", "audio/ogg"),
            ("c.amr", "audio/amr"),
            ("d.silk", "audio/silk"),
            ("dots.in.name.flac", "audio/flac"),
            ("noext", DEFAULT_AUDIO_MIME),
            ("weird.xyz", DEFAULT_AUDIO_MIME),
        ],
    )
    def test_by_extension(self, name: str, expected: str) -> None:
        assert mime_for_audio(name) == expected
