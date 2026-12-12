"""宿主协议测试：全部走真实 stdin/stdout 管道。

只测函数会漏掉"日志漏进 stdout""忘了 flush"这类 bug，那恰好是这套协议
最容易踩的坑。所以核心路径一律起子进程。
"""

from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import support
from support import (
    HELLO_V2,
    HostSession,
    HostTestCase,
    assert_no_log_leak,
    chat_frame,
    lines_of,
    run_host,
    write_plugin,
)

import host as host_mod


class HandshakeTests(HostTestCase):
    def test_matching_version_returns_ready(self) -> None:
        self.make_good_plugin()
        run = run_host(lines_of(HELLO_V2), plugins_dir=self.plugins_dir)
        self.assertEqual(run.returncode, 0, run.err_text)
        ready = run.first("ready")
        self.assertEqual(ready["protocol_version"], 4)
        self.assertEqual(ready["loaded"], ["good"])
        self.assertIn("host_id", ready)
        self.assertTrue(ready["host_id"])
        assert_no_log_leak(self, run)

    def test_ready_reflects_loaded_plugins(self) -> None:
        self.make_good_plugin("a", plugin_id="a")
        self.make_good_plugin("b", plugin_id="b")
        run = run_host(lines_of(HELLO_V2), plugins_dir=self.plugins_dir)
        self.assertEqual(run.first("ready")["loaded"], ["a", "b"])

    def test_version_mismatch_fails_with_note(self) -> None:
        run = run_host(
            lines_of({"type": "hello", "protocol_version": 99, "wants": []}),
            plugins_dir=self.plugins_dir,
        )
        # 版本不匹配要在握手阶段暴露，用非 0 退出
        self.assertNotEqual(run.returncode, 0, run.err_text)
        ready = run.first("ready")
        self.assertEqual(ready["loaded"], [])
        self.assertTrue(any("99" in note for note in ready["notes"]), ready["notes"])
        self.assertIn("版本不匹配", run.err_text)

    def test_old_version_1_rejected_clearly(self) -> None:
        run = run_host(
            lines_of({"type": "hello", "protocol_version": 1, "wants": ["chat"]}),
            plugins_dir=self.plugins_dir,
        )
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("1", run.first("ready")["notes"][0])

    def test_hello_without_wants_accepted(self) -> None:
        self.make_good_plugin()
        run = run_host(lines_of({"type": "hello", "protocol_version": 2}), plugins_dir=self.plugins_dir)
        self.assertEqual(run.returncode, 0, run.err_text)
        self.assertEqual(run.first("ready")["loaded"], ["good"])

    def test_wants_filter_is_reported_not_fatal(self) -> None:
        self.make_good_plugin()
        run = run_host(
            lines_of({"type": "hello", "protocol_version": 2, "wants": ["tools"]}),
            plugins_dir=self.plugins_dir,
        )
        ready = run.first("ready")
        # 插件仍然加载（加载与"这轮要什么"是两件事），但 notes 里说清能力状态。
        #
        # 断言「notes 里提到了 tools 这个能力」而不是某个具体措辞 ——
        # 原来这里断言 "v3" in note，靠的是当时那句「帧协议待内核 v3」的提示。
        # 那句提示在 v3 定稿后已经过期删掉，字符串断言就跟着假失败。
        # 要验的是「内核能知道这个能力没有可用插件」，不是文案长什么样。
        self.assertEqual(ready["loaded"], ["good"])
        self.assertTrue(
            any("tools" in note for note in ready["notes"]),
            f"notes 应当说明 tools 能力的状态，实际: {ready['notes']}",
        )


class ChatNonStreamTests(HostTestCase):
    def test_chat_ok_roundtrip(self) -> None:
        self.make_good_plugin()
        run = run_host(
            lines_of(HELLO_V2, chat_frame("r-1", "你好")), plugins_dir=self.plugins_dir
        )
        self.assertEqual(run.returncode, 0, run.err_text)
        ok = run.first("chat_ok")
        self.assertEqual(ok["request_id"], "r-1")
        self.assertEqual(ok["content"], "[good] 你好")
        self.assertEqual(ok["model"], "good-model")
        self.assertEqual(ok["usage"]["prompt_tokens"], 0)

    def test_two_requests_get_matching_ids(self) -> None:
        self.make_good_plugin()
        run = run_host(
            lines_of(HELLO_V2, chat_frame("a", "一"), chat_frame("b", "二")),
            plugins_dir=self.plugins_dir,
        )
        oks = run.of_type("chat_ok")
        self.assertEqual(len(oks), 2)
        by_id = {frame["request_id"]: frame["content"] for frame in oks}
        self.assertEqual(by_id["a"], "[good] 一")
        self.assertEqual(by_id["b"], "[good] 二")

    def test_no_provider_returns_chat_err(self) -> None:
        # 空插件目录：不是崩，是一条 chat_err
        run = run_host(lines_of(HELLO_V2, chat_frame("r-x")), plugins_dir=self.plugins_dir)
        self.assertEqual(run.returncode, 0, run.err_text)
        err = run.first("chat_err")
        self.assertEqual(err["request_id"], "r-x")
        self.assertEqual(err["kind"], "network")
        self.assertIn("ChatProvider", err["message"])

    def test_provider_exception_becomes_panic_err(self) -> None:
        write_plugin(
            self.plugins_dir,
            "boom",
            plugin_id="boom",
            main_source=(
                "from plugin_api import chat_provider, plugin\n"
                "@plugin(id='boom')\n"
                "class P:\n"
                "    @chat_provider\n"
                "    async def complete(self, request):\n"
                "        raise ValueError('业务炸了')\n"
            ),
        )
        run = run_host(lines_of(HELLO_V2, chat_frame("r-1")), plugins_dir=self.plugins_dir)
        # 插件异常不该杀宿主
        self.assertEqual(run.returncode, 0, run.err_text)
        err = run.first("chat_err")
        self.assertEqual(err["kind"], "panic")
        self.assertIn("业务炸了", err["message"])

    def test_provider_fallback_on_failure(self) -> None:
        write_plugin(
            self.plugins_dir,
            "aaa-fail",
            plugin_id="aaa-fail",
            main_source=(
                "from plugin_api import chat_provider, plugin\n"
                "@plugin(id='aaa-fail')\n"
                "class P:\n"
                "    @chat_provider(priority=1)\n"
                "    async def complete(self, request):\n"
                "        raise RuntimeError('第一个坏了')\n"
            ),
        )
        write_plugin(
            self.plugins_dir,
            "zzz-ok",
            plugin_id="zzz-ok",
            main_source=(
                "from plugin_api import ChatReply, chat_provider, plugin\n"
                "@plugin(id='zzz-ok')\n"
                "class P:\n"
                "    @chat_provider(priority=100)\n"
                "    async def complete(self, request):\n"
                "        return ChatReply(content='备用顶上')\n"
            ),
        )
        run = run_host(lines_of(HELLO_V2, chat_frame("r-1")), plugins_dir=self.plugins_dir)
        self.assertEqual(run.returncode, 0, run.err_text)
        self.assertEqual(run.first("chat_ok")["content"], "备用顶上")

    def test_string_return_is_accepted(self) -> None:
        write_plugin(
            self.plugins_dir,
            "plain",
            plugin_id="plain",
            main_source=(
                "from plugin_api import chat_provider, plugin\n"
                "@plugin(id='plain')\n"
                "class P:\n"
                "    @chat_provider\n"
                "    def complete(self, request):\n"
                "        return '纯字符串'\n"
            ),
        )
        run = run_host(lines_of(HELLO_V2, chat_frame("r-1")), plugins_dir=self.plugins_dir)
        self.assertEqual(run.first("chat_ok")["content"], "纯字符串")


class ChatStreamTests(HostTestCase):
    def test_stream_emits_chunks_then_done(self) -> None:
        # 用中文字符造长回复：中文按字切，跨帧效果明显。
        # （"A"*50 会被当做一个英文单词 token，切不出多帧。）
        prefix = "字" * 50
        self.make_good_plugin(prefix=prefix)
        run = run_host(
            lines_of(HELLO_V2, chat_frame("r-s", "x", stream=True)), plugins_dir=self.plugins_dir
        )
        self.assertEqual(run.returncode, 0, run.err_text)
        # stdin EOF 后宿主会补一条 bye 收尾，业务帧都在它之前。
        types = [t for t in run.types() if t != "bye"]
        self.assertEqual(types[0], "ready")
        self.assertEqual(types[-1], "chat_done")
        chunks = run.of_type("chat_chunk")
        self.assertGreaterEqual(len(chunks), 2, types)
        done = run.first("chat_done")
        self.assertEqual(done["request_id"], "r-s")
        self.assertTrue(done["saw_finish"])
        self.assertEqual(done["frames"], len(chunks))
        # 增量拼起来必须等于完整正文
        self.assertEqual("".join(c["delta"] for c in chunks), done["content"])
        self.assertEqual(done["content"], prefix + "x")
        # 流式不该再发 chat_ok
        self.assertEqual(run.of_type("chat_ok"), [])

    def test_chunk_batching_respects_size(self) -> None:
        # 20 个 token 一帧：51 个字符 + 干扰 = 至少 2 帧且不超过 ceil(n/20)
        self.make_good_plugin(prefix="")
        content = "中" * 41
        run = run_host(
            lines_of(HELLO_V2, chat_frame("r", content, stream=True)),
            plugins_dir=self.plugins_dir,
            args=["--chunk-size", "20"],
        )
        chunks = run.of_type("chat_chunk")
        self.assertEqual(len(chunks), 3, [c["delta"] for c in chunks])
        self.assertEqual("".join(c["delta"] for c in chunks), content)

    def test_empty_reply_still_sends_done(self) -> None:
        write_plugin(
            self.plugins_dir,
            "empty",
            plugin_id="empty",
            main_source=(
                "from plugin_api import ChatReply, chat_provider, plugin\n"
                "@plugin(id='empty')\n"
                "class P:\n"
                "    @chat_provider\n"
                "    async def complete(self, request):\n"
                "        return ChatReply(content='')\n"
            ),
        )
        run = run_host(
            lines_of(HELLO_V2, chat_frame("r", "x", stream=True)), plugins_dir=self.plugins_dir
        )
        self.assertEqual(run.of_type("chat_chunk"), [])
        done = run.first("chat_done")
        self.assertEqual(done["content"], "")
        self.assertEqual(done["frames"], 0)

    def test_async_generator_provider(self) -> None:
        write_plugin(
            self.plugins_dir,
            "gen",
            plugin_id="gen",
            main_source=(
                "from plugin_api import chat_provider, plugin\n"
                "@plugin(id='gen')\n"
                "class P:\n"
                "    @chat_provider\n"
                "    async def complete(self, request):\n"
                "        async def stream():\n"
                "            yield '第一段'\n"
                "            yield '第二段'\n"
                "        return stream()\n"
            ),
        )
        run = run_host(
            lines_of(HELLO_V2, chat_frame("r", "x", stream=True)), plugins_dir=self.plugins_dir
        )
        self.assertEqual(run.returncode, 0, run.err_text)
        done = run.first("chat_done")
        self.assertEqual(done["content"], "第一段第二段")
        # 两个增量小于 20，合成一帧
        self.assertEqual(len(run.of_type("chat_chunk")), 1)


class LifecycleTests(HostTestCase):
    def test_bye_exits_cleanly(self) -> None:
        self.make_good_plugin()
        run = run_host(
            lines_of(HELLO_V2, {"type": "bye", "reason": "shutdown"}), plugins_dir=self.plugins_dir
        )
        self.assertEqual(run.returncode, 0, run.err_text)
        self.assertIn("bye", run.err_text)

    def test_eof_exits_cleanly_and_sends_bye(self) -> None:
        self.make_good_plugin()
        run = run_host(lines_of(HELLO_V2), plugins_dir=self.plugins_dir)
        self.assertEqual(run.returncode, 0, run.err_text)
        # stdin 关了 = 内核走了，宿主发 Bye 说明自己干净退出
        self.assertEqual(run.types()[-1], "bye")

    def test_bad_json_is_reported_not_silently_skipped(self) -> None:
        self.make_good_plugin()
        run = run_host(
            lines_of(HELLO_V2, "{not json", chat_frame("r-1", "还能继续")),
            plugins_dir=self.plugins_dir,
        )
        self.assertEqual(run.returncode, 0, run.err_text)
        # 坏帧要进 stderr
        self.assertIn("frame-error", run.err_text)
        # 而且不拖垮后面的正常请求
        self.assertEqual(run.first("chat_ok")["content"], "[good] 还能继续")

    def test_unknown_frame_type_is_reported(self) -> None:
        run = run_host(
            lines_of(HELLO_V2, {"type": "no_such_frame", "hook": "x"}), plugins_dir=self.plugins_dir
        )
        self.assertIn("no_such_frame", run.err_text)
        self.assertIn("未知帧类型", run.err_text)

    def test_frame_with_missing_field_reports_field_name(self) -> None:
        run = run_host(lines_of(HELLO_V2, {"type": "chat", "request_id": "r"}), plugins_dir=self.plugins_dir)
        self.assertIn("messages", run.err_text)
        self.assertIn("chat", run.err_text)

    def test_blank_lines_ignored(self) -> None:
        self.make_good_plugin()
        run = run_host(
            lines_of(HELLO_V2, "", "   ", chat_frame("r-1")), plugins_dir=self.plugins_dir
        )
        self.assertEqual(run.returncode, 0, run.err_text)
        self.assertEqual(run.first("chat_ok")["request_id"], "r-1")

    def test_garbage_flood_triggers_nonzero_exit(self) -> None:
        # 连续坏帧说明管道被接错了，宿主该主动退出让内核重启
        garbage = [f'{{"type":"nope","i":{i}}}' for i in range(20)]
        run = run_host(lines_of(HELLO_V2, *garbage), plugins_dir=self.plugins_dir)
        self.assertNotEqual(run.returncode, 0, run.err_text)


class PurityTests(HostTestCase):
    """stdout 纯净性 —— 这套协议最容易踩的坑。"""

    def test_stdout_contains_only_frames(self) -> None:
        self.make_good_plugin()
        write_plugin(
            self.plugins_dir,
            "noisy",
            plugin_id="noisy",
            main_source=(
                "print('这行 print 会污染 stdout')\n"
                "import sys\n"
                "sys.stdout.write('更要命的直接写 stdout\\n')\n"
                "from plugin_api import ChatReply, chat_provider, plugin\n"
                "@plugin(id='noisy')\n"
                "class P:\n"
                "    @chat_provider\n"
                "    async def complete(self, request):\n"
                "        return ChatReply(content='x')\n"
            ),
        )
        run = run_host(lines_of(HELLO_V2, chat_frame("r")), plugins_dir=self.plugins_dir)
        # 插件自己 print 到 stdout 是插件作者的错，但宿主自己的帧不能受影响：
        # 至少要能从 stdout 里筛出合法帧，且 ready/chat_ok 都在。
        text = run.out_text
        self.assertIn('"type":"ready"', text)
        self.assertIn('"type":"chat_ok"', text)
        # 日志（含插件加载信息）必须全在 stderr
        self.assertIn("[load]", run.err_text)

    def test_no_log_lines_in_stdout(self) -> None:
        self.make_good_plugin()
        run = run_host(
            lines_of(HELLO_V2, chat_frame("r", "x", stream=True)), plugins_dir=self.plugins_dir
        )
        for line in run.out_text.splitlines():
            if not line.strip():
                continue
            payload = json.loads(line)  # 不是 JSON 就直接抛
            self.assertIn("type", payload)

    def test_frames_are_flushed_immediately(self) -> None:
        """写一帧读一帧 —— 证明不是攒到 EOF 才吐。"""
        self.make_good_plugin()
        with HostSession(plugins_dir=self.plugins_dir) as session:
            session.send(HELLO_V2)
            ready = session.read_frame(timeout=15)
            self.assertEqual(ready["type"], "ready")
            session.send(chat_frame("live", "实时"))
            ok = session.read_frame(timeout=15)
            self.assertEqual(ok["type"], "chat_ok")
            self.assertEqual(ok["request_id"], "live")
            session.send({"type": "bye", "reason": "shutdown"})
            code, err = session.close()
        self.assertEqual(code, 0, err)


class ConfigTests(HostTestCase):
    def test_config_file_sets_plugins_dir(self) -> None:
        self.make_good_plugin()
        config = self.tmp_root / "host.json"
        config.write_bytes(
            json.dumps({"plugins_dir": str(self.plugins_dir), "chunk_size": 5}).encode("utf-8")
        )
        run = run_host(lines_of(HELLO_V2), args=["--config", str(config)])
        self.assertEqual(run.returncode, 0, run.err_text)
        self.assertEqual(run.first("ready")["loaded"], ["good"])

    def test_cli_overrides_config(self) -> None:
        other = self.tmp_root / "other"
        other.mkdir()
        self.make_good_plugin()
        config = self.tmp_root / "host.json"
        config.write_bytes(json.dumps({"plugins_dir": str(other)}).encode("utf-8"))
        run = run_host(
            lines_of(HELLO_V2), args=["--config", str(config), "--plugins-dir", str(self.plugins_dir)]
        )
        self.assertEqual(run.first("ready")["loaded"], ["good"])

    def test_bad_config_exits_usage(self) -> None:
        config = self.tmp_root / "bad.json"
        config.write_bytes(b"{not json")
        run = run_host(b"", args=["--config", str(config)])
        self.assertEqual(run.returncode, host_mod.EXIT_USAGE)

    def test_invalid_chunk_size_rejected(self) -> None:
        run = run_host(b"", args=["--chunk-size", "0"])
        self.assertEqual(run.returncode, host_mod.EXIT_USAGE)

    def test_print_protocol(self) -> None:
        run = run_host(b"", args=["--print-protocol"])
        self.assertEqual(run.returncode, 0)
        info = json.loads(run.out_text)
        self.assertEqual(info["protocol_version"], 4)
        self.assertEqual(len(info["frames"]), 18)


class TokenizeTests(unittest.TestCase):
    """``tokenize`` 必须无损 —— 否则流式正文与非流式不一致。"""

    def test_join_is_identity(self) -> None:
        for text in ("你好世界", "hello world", "混合 English 中文", "", "  \n\t ", "a1b2c3"):
            self.assertEqual("".join(host_mod.tokenize(text)), text, repr(text))

    def test_english_words_not_split(self) -> None:
        self.assertEqual(host_mod.tokenize("hello"), ["hello"])
        self.assertEqual(host_mod.tokenize("a b"), ["a", " ", "b"])

    def test_chinese_by_character(self) -> None:
        self.assertEqual(host_mod.tokenize("你好"), ["你", "好"])

    def test_batch(self) -> None:
        self.assertEqual(list(host_mod.batch(list("abcde"), 2)), [["a", "b"], ["c", "d"], ["e"]])
        self.assertEqual(list(host_mod.batch([], 2)), [])
        self.assertEqual(list(host_mod.batch(list("ab"), 0)), [["a", "b"]])


if __name__ == "__main__":
    unittest.main()
