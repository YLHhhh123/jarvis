"""帧编解码测试：往返、缺省、坏帧报错。"""

from __future__ import annotations

import json
import os
import sys
import unittest

# 让 `python -m unittest tests.test_frames` 与
# `python -m unittest discover -s tests` 两种跑法都能找到 support。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import support  # noqa: F401 - 把宿主目录加进 sys.path

import frames as f


def roundtrip(frame: f.Frame) -> f.Frame:
    line = f.encode_frame(frame)
    decoded = f.parse_line(line)
    assert decoded is not None
    return decoded


class RoundtripTests(unittest.TestCase):
    """每种帧都要能原样往返。"""

    def test_hello(self) -> None:
        frame = f.Hello(protocol_version=2, wants=["chat"])
        self.assertEqual(roundtrip(frame), frame)
        self.assertEqual(json.loads(f.encode_frame(frame))["type"], "hello")

    def test_ready(self) -> None:
        frame = f.Ready(
            protocol_version=2, host_id="host-1", loaded=["a", "b"], notes=["note"]
        )
        self.assertEqual(roundtrip(frame), frame)

    def test_chat(self) -> None:
        frame = f.Chat(
            request_id="r-1",
            messages=[f.ChatMessage(role="user", content="你好")],
            json_mode=True,
            stream=True,
        )
        self.assertEqual(roundtrip(frame), frame)

    def test_chat_ok(self) -> None:
        frame = f.ChatOk(
            request_id="r-1",
            content="收到",
            usage=f.WireUsage(
                prompt_tokens=10, completion_tokens=2, reasoning_tokens=0, cache_hit_tokens=5
            ),
            model="test-model",
        )
        self.assertEqual(roundtrip(frame), frame)

    def test_chat_err(self) -> None:
        frame = f.ChatErr(request_id="r-9", kind="network", message="连不上")
        self.assertEqual(roundtrip(frame), frame)

    def test_chat_chunk(self) -> None:
        frame = f.ChatChunk(request_id="r-2", delta="一批增量")
        self.assertEqual(roundtrip(frame), frame)

    def test_chat_done(self) -> None:
        frame = f.ChatDone(
            request_id="r-2",
            content="完整正文",
            usage=f.WireUsage(prompt_tokens=3, completion_tokens=4),
            model="m",
            saw_finish=True,
            frames=7,
        )
        self.assertEqual(roundtrip(frame), frame)

    def test_bye(self) -> None:
        frame = f.Bye(reason="shutdown")
        self.assertEqual(roundtrip(frame), frame)


class WireFormatTests(unittest.TestCase):
    """线上形态必须稳定 —— 它是跨二进制的契约。"""

    def test_chat_err_matches_rust_shape(self) -> None:
        # 对应 plugin.rs 的 wire_format_is_stable
        line = f.encode_frame(f.ChatErr(request_id="r-9", kind="network", message="连不上"))
        self.assertIn('"type":"chat_err"', line)
        self.assertIn('"request_id":"r-9"', line)
        self.assertIn('"kind":"network"', line)

    def test_all_variant_names_are_snake_case(self) -> None:
        expected = {
            f.Hello: "hello",
            f.Ready: "ready",
            f.Chat: "chat",
            f.ChatOk: "chat_ok",
            f.ChatErr: "chat_err",
            f.ChatChunk: "chat_chunk",
            f.ChatDone: "chat_done",
            f.Bye: "bye",
        }
        for cls, name in expected.items():
            self.assertEqual(cls.TYPE, name, f"{cls.__name__} 的 type 值不对")

    def test_protocol_version_matches_kernel(self) -> None:
        # 与 crates/jarvis-proto/src/plugin.rs 的 PROTOCOL_VERSION 对齐。
        # 5 = 宿主能力位（HostCall / HostResult）；4 = 平台能力位。
        self.assertEqual(f.PROTOCOL_VERSION, 5)
        # 2/3/4/5 都收：老内核只发更少的帧，能力表空 = 合法降级
        self.assertEqual(f.SUPPORTED_PROTOCOL_VERSIONS, frozenset({2, 3, 4, 5}))

    def test_encode_line_is_single_line_with_lf(self) -> None:
        payload = f.encode_line(f.ChatChunk(request_id="r", delta="多行\n内容"))
        self.assertTrue(payload.endswith(b"\n"))
        # 内容里的换行必须被 JSON 转义，不能真的换行
        self.assertEqual(payload.count(b"\n"), 1)

    def test_chat_ok_includes_default_usage(self) -> None:
        payload = json.loads(f.encode_frame(f.ChatOk(request_id="r", content="x")))
        self.assertEqual(
            payload["usage"],
            {"prompt_tokens": 0, "completion_tokens": 0, "reasoning_tokens": 0, "cache_hit_tokens": 0},
        )
        self.assertEqual(payload["model"], "")


class DefaultFieldTests(unittest.TestCase):
    """缺省字段的宽容度 —— 老内核发的帧不该炸。"""

    def test_missing_optional_fields_tolerated(self) -> None:
        # 对应 plugin.rs 的 missing_optional_fields_tolerated
        frame = f.decode_frame({"type": "chat_ok", "request_id": "r", "content": "hi"})
        assert isinstance(frame, f.ChatOk)
        self.assertEqual(frame.usage.prompt_tokens, 0)
        self.assertEqual(frame.model, "")

    def test_chat_without_stream_defaults_false(self) -> None:
        # 版本 1 的内核不发 stream
        frame = f.decode_frame(
            {"type": "chat", "request_id": "r", "messages": [{"role": "user", "content": "x"}]}
        )
        assert isinstance(frame, f.Chat)
        self.assertFalse(frame.stream)
        self.assertFalse(frame.json_mode)

    def test_hello_without_wants_defaults_empty(self) -> None:
        frame = f.decode_frame({"type": "hello", "protocol_version": 2})
        assert isinstance(frame, f.Hello)
        self.assertEqual(frame.wants, [])

    def test_chat_done_missing_usage_frames(self) -> None:
        frame = f.decode_frame({"type": "chat_done", "request_id": "r", "content": "hi"})
        assert isinstance(frame, f.ChatDone)
        self.assertEqual(frame.usage.completion_tokens, 0)
        self.assertEqual(frame.frames, 0)
        self.assertFalse(frame.saw_finish)

    def test_unknown_extra_fields_ignored(self) -> None:
        # 内核先升级、宿主没升：多了字段不该炸（serde 默认行为）
        frame = f.decode_frame({"type": "hello", "protocol_version": 2, "future_field": {"a": 1}})
        assert isinstance(frame, f.Hello)


class BadFrameTests(unittest.TestCase):
    """坏帧必须报明确错误：带帧名和字段名。"""

    def test_missing_required_field(self) -> None:
        with self.assertRaises(f.MissingField) as ctx:
            f.decode_frame({"type": "chat", "request_id": "r"})
        self.assertEqual(ctx.exception.frame, "chat")
        self.assertEqual(ctx.exception.field, "messages")
        self.assertIn("messages", str(ctx.exception))

    def test_missing_type(self) -> None:
        with self.assertRaises(f.MissingField) as ctx:
            f.decode_frame({"request_id": "r"})
        self.assertEqual(ctx.exception.field, "type")

    def test_unknown_frame_type(self) -> None:
        with self.assertRaises(f.UnknownFrameType) as ctx:
            f.decode_frame({"type": "no_such_frame", "hook": "x"})
        self.assertEqual(ctx.exception.frame, "no_such_frame")
        self.assertIn("no_such_frame", str(ctx.exception))

    def test_wrong_scalar_type(self) -> None:
        with self.assertRaises(f.FieldTypeError) as ctx:
            f.decode_frame({"type": "hello", "protocol_version": "2"})
        self.assertEqual(ctx.exception.field, "protocol_version")
        self.assertIn("u32", str(ctx.exception))

    def test_bool_is_not_int(self) -> None:
        # True 是 int 的子类，不排掉会被当成 protocol_version=1
        with self.assertRaises(f.FieldTypeError):
            f.decode_frame({"type": "hello", "protocol_version": True})

    def test_u32_overflow(self) -> None:
        with self.assertRaises(f.FieldTypeError):
            f.decode_frame({"type": "hello", "protocol_version": 2**32})
        with self.assertRaises(f.FieldTypeError):
            f.decode_frame({"type": "hello", "protocol_version": -1})

    def test_messages_not_a_list(self) -> None:
        with self.assertRaises(f.FieldTypeError):
            f.decode_frame({"type": "chat", "request_id": "r", "messages": {"role": "user"}})

    def test_message_item_not_object(self) -> None:
        with self.assertRaises(f.FieldTypeError):
            f.decode_frame({"type": "chat", "request_id": "r", "messages": ["裸字符串"]})

    def test_message_role_wrong_type(self) -> None:
        with self.assertRaises(f.FieldTypeError) as ctx:
            f.decode_frame(
                {"type": "chat", "request_id": "r", "messages": [{"role": 1, "content": "x"}]}
            )
        self.assertIn("role", ctx.exception.field)

    def test_str_list_items_must_be_str(self) -> None:
        with self.assertRaises(f.FieldTypeError):
            f.decode_frame({"type": "hello", "protocol_version": 2, "wants": ["chat", 3]})

    def test_usage_wrong_type(self) -> None:
        with self.assertRaises(f.FieldTypeError):
            f.decode_frame({"type": "chat_ok", "request_id": "r", "content": "x", "usage": "bad"})

    def test_malformed_json_line(self) -> None:
        with self.assertRaises(f.MalformedJSON):
            f.parse_line('{"type": "hello", ')

    def test_non_object_line(self) -> None:
        with self.assertRaises(f.MalformedJSON):
            f.parse_line("[1, 2, 3]")

    def test_non_utf8_line(self) -> None:
        with self.assertRaises(f.MalformedJSON):
            f.parse_line(b"\xff\xfe\x00")

    def test_blank_line_is_none(self) -> None:
        self.assertIsNone(f.parse_line("\n"))
        self.assertIsNone(f.parse_line("   "))

    def test_error_is_value_error(self) -> None:
        # 调用方可以按 ValueError 统一兜
        self.assertTrue(issubclass(f.FrameError, ValueError))


class RegistryExtensionTests(unittest.TestCase):
    """帧类型注册表 —— 内核 v3 钩子帧的扩展点。"""

    def test_register_custom_frame(self) -> None:
        # 帧类必须是 dataclass：from_json 用关键字参数构造它。
        import dataclasses

        @dataclasses.dataclass
        class Dummy(f.Frame):
            TYPE = "test_dummy"
            FIELDS = (f._f("value", "str", required=True),)

            value: str = ""

        f.register_frame_type(Dummy)
        try:
            decoded = f.decode_frame({"type": "test_dummy", "value": "hi"})
            self.assertIsInstance(decoded, Dummy)
            self.assertEqual(decoded.value, "hi")  # type: ignore[attr-defined]
        finally:
            f.FRAME_TYPES.pop("test_dummy", None)

    def test_duplicate_registration_rejected(self) -> None:
        class Dup(f.Frame):
            TYPE = "bye"
            FIELDS = ()

        with self.assertRaises(ValueError):
            f.register_frame_type(Dup)

    def test_all_eight_v2_frames_registered(self) -> None:
        v2 = {"hello", "ready", "chat", "chat_ok", "chat_err", "chat_chunk", "chat_done", "bye"}
        self.assertTrue(v2 <= set(f.FRAME_TYPES), set(f.FRAME_TYPES))

    def test_all_eighteen_frames_registered(self) -> None:
        """v2 的 8 个 + v3 的钩子/工具 8 个 + v4 的平台动作 2 个 + v5 的宿主能力 2 个。"""
        import frames_v3  # noqa: F401 - 副作用就是注册
        import frames_v4  # noqa: F401
        import frames_v5  # noqa: F401

        self.assertEqual(len(f.FRAME_TYPES), 20)


class IsResponseTests(unittest.TestCase):
    def test_response_classification(self) -> None:
        self.assertTrue(f.Ready(protocol_version=2, host_id="h").is_response())
        self.assertTrue(f.ChatOk(request_id="r", content="x").is_response())
        self.assertTrue(f.ChatErr(request_id="r", kind="x", message="y").is_response())
        self.assertFalse(f.Hello(protocol_version=2).is_response())
        self.assertFalse(f.Bye(reason="x").is_response())

    def test_get_request_id(self) -> None:
        self.assertEqual(f.Chat(request_id="abc").get_request_id(), "abc")
        self.assertEqual(f.ChatChunk(request_id="c").get_request_id(), "c")
        self.assertIsNone(f.Bye(reason="x").get_request_id())


if __name__ == "__main__":
    unittest.main()
