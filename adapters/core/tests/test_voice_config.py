"""``voice_reply`` 配置、``AudioConfig``、以及消息契约的向后兼容。

分三块：

1. **``BehaviorConfig``**：``voice_reply`` 的合法/非法值，``wants_voice_reply``。
2. **``AudioConfig`` + TOML**：``[core.behavior] voice_reply`` 与
   ``[core.audio]`` 的解析（含环境变量覆盖）。
3. **消息契约**：``attachments`` 默认空、老代码一字不改仍能跑。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from jarvis_adapter.config import AudioConfig, load_config
from jarvis_adapter.message import (
    MEDIA_KINDS,
    IncomingMessage,
    MediaAttachment,
    OutgoingMessage,
)
from jarvis_adapter.router import (
    DEFAULT_VOICE_REPLY,
    VOICE_REPLY_MODES,
    BehaviorConfig,
)


# --------------------------------------------------------------------------- #
# 1. BehaviorConfig.voice_reply
# --------------------------------------------------------------------------- #


class TestVoiceReplyField:
    def test_default_is_never(self) -> None:
        """默认发文字：语音会花钱、加延迟、可能惹人烦，默认关更健康。"""
        assert BehaviorConfig().voice_reply == "never"
        assert DEFAULT_VOICE_REPLY == "never"

    @pytest.mark.parametrize("mode", sorted(VOICE_REPLY_MODES))
    def test_all_modes_accepted(self, mode: str) -> None:
        assert BehaviorConfig(voice_reply=mode).voice_reply == mode

    def test_invalid_rejected(self) -> None:
        with pytest.raises(ValueError) as exc:
            BehaviorConfig(voice_reply="sometimes")
        assert "voice_reply" in str(exc.value)
        # 报错必须列出可选值——这是用户唯一能看到「该写什么」的地方
        for mode in VOICE_REPLY_MODES:
            assert mode in str(exc.value)

    def test_case_sensitive_at_dataclass_level(self) -> None:
        """dataclass 层不做归一化，配置层做。直接构造要写对小写。"""
        with pytest.raises(ValueError):
            BehaviorConfig(voice_reply="ALWAYS")


class TestWantsVoiceReply:
    def _voice_msg(self) -> IncomingMessage:
        return IncomingMessage(
            platform="t",
            channel_id="c",
            user_id="u",
            text="[语音]",
            attachments=(MediaAttachment(kind="audio", data=b"x"),),
        )

    def _text_msg(self) -> IncomingMessage:
        return IncomingMessage(platform="t", channel_id="c", user_id="u", text="hi")

    def test_never(self) -> None:
        cfg = BehaviorConfig(voice_reply="never")
        assert cfg.wants_voice_reply(self._voice_msg()) is False
        assert cfg.wants_voice_reply(self._text_msg()) is False

    def test_always(self) -> None:
        cfg = BehaviorConfig(voice_reply="always")
        assert cfg.wants_voice_reply(self._voice_msg()) is True
        assert cfg.wants_voice_reply(self._text_msg()) is True

    def test_when_input_is_voice(self) -> None:
        cfg = BehaviorConfig(voice_reply="when_input_is_voice")
        assert cfg.wants_voice_reply(self._voice_msg()) is True
        assert cfg.wants_voice_reply(self._text_msg()) is False

    def test_placeholder_text_is_not_voice(self) -> None:
        """正文写 ``[语音]`` 但没有附件：不算语音输入。"""
        cfg = BehaviorConfig(voice_reply="when_input_is_voice")
        fake = IncomingMessage(
            platform="t", channel_id="c", user_id="u", text="[语音] 假装"
        )
        assert cfg.wants_voice_reply(fake) is False

    def test_video_is_not_voice(self) -> None:
        cfg = BehaviorConfig(voice_reply="when_input_is_voice")
        msg = IncomingMessage(
            platform="t",
            channel_id="c",
            user_id="u",
            text="[视频]",
            attachments=(MediaAttachment(kind="video", data=b"x"),),
        )
        assert cfg.wants_voice_reply(msg) is False


# --------------------------------------------------------------------------- #
# 2. 配置解析
# --------------------------------------------------------------------------- #


def write_toml(tmp_path: Path, content: str) -> Path:
    p = tmp_path / "config.toml"
    p.write_text(content, encoding="utf-8")
    return p


class TestVoiceReplyParsing:
    def test_from_toml(self, tmp_path: Path) -> None:
        cfg = load_config(
            write_toml(
                tmp_path,
                '[core.behavior]\nvoice_reply = "when_input_is_voice"\n',
            ),
            env={},
        )
        assert cfg.core.behavior.voice_reply == "when_input_is_voice"

    def test_default_when_absent(self, tmp_path: Path) -> None:
        cfg = load_config(write_toml(tmp_path, "[core.behavior]\n"), env={})
        assert cfg.core.behavior.voice_reply == "never"

    def test_from_env(self) -> None:
        cfg = load_config(
            None, env={"jarvis_adapter__CORE__BEHAVIOR__VOICE_REPLY": "always"}
        )
        assert cfg.core.behavior.voice_reply == "always"

    def test_uppercase_normalized(self, tmp_path: Path) -> None:
        """手写配置常写成大写，归一化后再校验。"""
        cfg = load_config(
            write_toml(tmp_path, '[core.behavior]\nvoice_reply = "ALWAYS"\n'), env={}
        )
        assert cfg.core.behavior.voice_reply == "always"

    def test_hyphen_normalized(self) -> None:
        """``when-input-is-voice`` 是从 CLI/URL 抄过来的形态。"""
        cfg = load_config(
            None,
            env={
                "jarvis_adapter__CORE__BEHAVIOR__VOICE_REPLY": "when-input-is-voice"
            },
        )
        assert cfg.core.behavior.voice_reply == "when_input_is_voice"

    def test_quoted_value_normalized(self, tmp_path: Path) -> None:
        cfg = load_config(
            write_toml(tmp_path, "[core.behavior]\nvoice_reply = '\"always\"'\n"),
            env={},
        )
        assert cfg.core.behavior.voice_reply == "always"

    def test_invalid_raises_with_options(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError) as exc:
            load_config(
                write_toml(tmp_path, '[core.behavior]\nvoice_reply = "maybe"\n'),
                env={},
            )
        msg = str(exc.value)
        assert "voice_reply" in msg
        assert "when_input_is_voice" in msg

    def test_describe_mentions_mode(self, tmp_path: Path) -> None:
        cfg = load_config(
            write_toml(tmp_path, '[core.behavior]\nvoice_reply = "always"\n'), env={}
        )
        assert "voice_reply=always" in cfg.describe()


class TestAudioConfigParsing:
    def test_defaults(self) -> None:
        a = AudioConfig()
        assert a.stt_enabled is True
        assert a.max_audio_bytes == 25 * 1024 * 1024
        assert a.stt_timeout_seconds == 60.0
        assert a.tts_timeout_seconds == 90.0
        assert a.stt_language == ""
        assert a.tts_voice == ""

    def test_from_toml(self, tmp_path: Path) -> None:
        cfg = load_config(
            write_toml(
                tmp_path,
                """\
[core.audio]
stt_enabled = false
max_audio_bytes = 1024
stt_timeout_seconds = 10
stt_language = "zh"
tts_timeout_seconds = 20
tts_voice = "zhide"
""",
            ),
            env={},
        )
        a = cfg.core.audio
        assert a.stt_enabled is False
        assert a.max_audio_bytes == 1024
        assert a.stt_timeout_seconds == 10.0
        assert a.stt_language == "zh"
        assert a.tts_timeout_seconds == 20.0
        assert a.tts_voice == "zhide"

    def test_from_env(self) -> None:
        cfg = load_config(
            None,
            env={
                "jarvis_adapter__CORE__AUDIO__STT_ENABLED": "0",
                "jarvis_adapter__CORE__AUDIO__MAX_AUDIO_BYTES": "2048",
                "jarvis_adapter__CORE__AUDIO__TTS_VOICE": "alloy",
            },
        )
        assert cfg.core.audio.stt_enabled is False
        assert cfg.core.audio.max_audio_bytes == 2048
        assert cfg.core.audio.tts_voice == "alloy"

    def test_defaults_when_section_absent(self, tmp_path: Path) -> None:
        cfg = load_config(write_toml(tmp_path, "[core.behavior]\n"), env={})
        assert cfg.core.audio == AudioConfig()

    def test_zero_bytes_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError):
            load_config(
                write_toml(tmp_path, "[core.audio]\nmax_audio_bytes = 0\n"), env={}
            )

    def test_zero_timeout_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError):
            load_config(
                write_toml(tmp_path, "[core.audio]\nstt_timeout_seconds = 0\n"), env={}
            )
        with pytest.raises(ValueError):
            load_config(
                write_toml(tmp_path, "[core.audio]\ntts_timeout_seconds = -1\n"),
                env={},
            )

    def test_describe(self) -> None:
        d = AudioConfig(stt_language="zh", tts_voice="zhide").describe()
        assert "stt=" in d
        assert "lang=zh" in d
        assert "voice=zhide" in d


# --------------------------------------------------------------------------- #
# 3. 消息契约向后兼容
# --------------------------------------------------------------------------- #


class TestBackwardCompatibility:
    def test_incoming_without_attachments(self) -> None:
        """老代码不传 attachments：行为一字不变。"""
        msg = IncomingMessage(
            platform="qq", channel_id="g", user_id="u", text="[语音]"
        )
        assert msg.attachments == ()
        assert msg.has_voice is False
        assert msg.text == "[语音]"

    def test_outgoing_without_as_voice(self) -> None:
        out = OutgoingMessage(channel_id="c", text="hi")
        assert out.as_voice is False

    def test_all_old_fields_still_work(self) -> None:
        msg = IncomingMessage(
            platform="qq",
            channel_id="g",
            user_id="u",
            text="x",
            is_group=True,
            mentions_me=True,
            is_command=True,
            user_name="名",
            message_id="m",
            reply_to_id="r",
            raw={"a": 1},
            timestamp_ms=123,
        )
        assert msg.display_name == "名"
        assert msg.is_empty is False

    def test_list_attachments_coerced_to_tuple(self) -> None:
        """插件很自然会传 list，必须能接住。"""
        msg = IncomingMessage(
            platform="t",
            channel_id="c",
            user_id="u",
            text="",
            attachments=[MediaAttachment(kind="audio")],
        )
        assert isinstance(msg.attachments, tuple)

    def test_frozen(self) -> None:
        msg = IncomingMessage(platform="t", channel_id="c", user_id="u", text="x")
        with pytest.raises(Exception):
            msg.text = "y"  # type: ignore[misc]


class TestMediaAttachmentValidation:
    def test_kind_must_be_known(self) -> None:
        with pytest.raises(Exception) as exc:
            MediaAttachment(kind="hologram")
        assert "kind" in str(exc.value)

    @pytest.mark.parametrize("kind", sorted(MEDIA_KINDS))
    def test_all_kinds_accepted(self, kind: str) -> None:
        assert MediaAttachment(kind=kind).kind == kind

    def test_kind_must_be_str(self) -> None:
        with pytest.raises(Exception):
            MediaAttachment(kind=1)  # type: ignore[arg-type]

    def test_data_must_be_bytes(self) -> None:
        with pytest.raises(Exception):
            MediaAttachment(kind="audio", data="text")  # type: ignore[arg-type]

    def test_bytearray_converted(self) -> None:
        """bytearray 是可变对象，进 frozen 类会留后门。"""
        att = MediaAttachment(kind="audio", data=bytearray(b"abc"))
        assert isinstance(att.data, bytes)

    def test_negative_size_rejected(self) -> None:
        with pytest.raises(Exception):
            MediaAttachment(kind="audio", size=-1)
        with pytest.raises(Exception):
            MediaAttachment(kind="audio", duration_ms=-5)

    def test_bool_size_rejected(self) -> None:
        """``True`` 是 int 的子类，几乎一定是写错了。"""
        with pytest.raises(Exception):
            MediaAttachment(kind="audio", size=True)  # type: ignore[arg-type]

    def test_all_empty_is_valid(self) -> None:
        """「知道有媒体但拿不到」是真实存在的降级状态。"""
        att = MediaAttachment(kind="audio")
        assert att.url == ""
        assert att.data == b""
        assert att.is_fetchable is False

    def test_has_bytes_and_is_fetchable(self) -> None:
        with_data = MediaAttachment(kind="audio", data=b"x")
        assert with_data.has_bytes is True
        assert with_data.is_fetchable is True

        with_url = MediaAttachment(kind="audio", url="http://x")
        assert with_url.has_bytes is False
        assert with_url.is_fetchable is True

    def test_describe_hides_url(self) -> None:
        """URL 里可能带签名参数，不该整条进日志。"""
        att = MediaAttachment(
            kind="audio",
            url="http://x/a.wav?sign=SECRET",
            size=100,
            content_type="audio/wav",
        )
        d = att.describe()
        assert "SECRET" not in d
        assert "audio" in d

    def test_attachments_of_filters(self) -> None:
        msg = IncomingMessage(
            platform="t",
            channel_id="c",
            user_id="u",
            text="",
            attachments=(
                MediaAttachment(kind="image"),
                MediaAttachment(kind="audio"),
                MediaAttachment(kind="audio"),
            ),
        )
        assert len(msg.attachments_of("audio")) == 2
        assert len(msg.attachments_of("image")) == 1
        assert msg.attachments_of("video") == ()

    def test_replace_text_keeps_everything_else(self) -> None:
        att = MediaAttachment(kind="audio", data=b"x")
        msg = IncomingMessage(
            platform="t",
            channel_id="c",
            user_id="u",
            text="old",
            is_group=True,
            mentions_me=True,
            message_id="m1",
            attachments=(att,),
        )
        new = msg.replace_text("new")
        assert new.text == "new"
        assert new.attachments == (att,)
        assert new.message_id == "m1"
        assert new.mentions_me is True
        assert new.is_group is True
        assert new.platform == "t"
