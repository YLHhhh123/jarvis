"""wx-binder 的单元测试。

五块：

1. **意图识别** —— 原正则逐字搬来（含「想要|想要」那个重复与大小写混写），
   私聊限定、100 字上限、防抖
2. **建档** —— ``微信_<owner 后 4 位>`` 命名、清空 ``sync_buf`` /
   ``context_tokens``（继承上个账号的游标会串号）
3. **身份备注** —— 双向幂等合并，空 id 不写
4. **扫码状态机** —— pending / created / expired / denied / timeout，轮询异常不终止
5. **工具层** —— 缺能力抛异常；配置预览不落盘；备注落盘可读
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent.parent
for candidate in (str(HOST_DIR), str(HERE)):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

import platform_api  # noqa: E402
import plugin_api  # noqa: E402
import plugin_test_support as sup  # noqa: E402

wx = sup.load_plugin_module(HERE, alias="wx_binder")


class IntentTest(unittest.TestCase):
    """意图识别：原正则 + 私聊 + 长度上限。"""

    def test_each_original_alternative(self):
        cases = [
            "想要你的微信",
            "求微信",
            "加你微信",
            "加个微信吧",
            "微信多少",
            "wx呢",
            "想和你微信",
            "加上你微信",
        ]
        for text in cases:
            with self.subTest(text=text):
                self.assertTrue(wx.is_wx_intent(text), text)

    def test_original_regex_gaps_preserved(self):
        """原正则中间只允许 ``[你妳的]?`` 一个可选字 —— 「发个微信号」其实不命中。

        这条**不是** bug 修复：保留原样是为了让行为可预期。
        想放宽就得改 ``WX_INTENT_PATTERN``，而那是产品决定，不是移植决定。
        """
        self.assertFalse(wx.is_wx_intent("发个微信号"))
        self.assertTrue(wx.is_wx_intent("发微信号"))

    def test_not_private_never_matches(self):
        self.assertFalse(wx.is_wx_intent("想要你的微信", is_private=False))

    def test_over_length_limit(self):
        text = "想要你的微信" + "x" * 100
        self.assertFalse(wx.is_wx_intent(text))

    def test_empty(self):
        for value in ("", "   ", None):
            with self.subTest(value=value):
                self.assertFalse(wx.is_wx_intent(value))

    def test_unrelated_text(self):
        self.assertFalse(wx.is_wx_intent("今天天气不错"))

    def test_pattern_kept_verbatim(self):
        """原实现的重复分支是历史产物，保留原样（说明移植没"顺手优化"）。"""
        self.assertIn("(想要|想要|求|要|给|发|加)", wx.WX_INTENT_PATTERN)
        self.assertIn("VX|WX", wx.WX_INTENT_PATTERN)

    def test_regex_compiled(self):
        self.assertIsInstance(wx.WX_INTENT_RE, type(wx.re.compile("x")))


class DebounceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = sup.fake_clock(start=100.0)
        self.debounce = wx.IntentDebounce(60, clock=self.clock)

    def test_first_allowed(self):
        self.assertTrue(self.debounce.allow("u1"))

    def test_second_blocked(self):
        self.assertTrue(self.debounce.allow("u1"))
        self.assertFalse(self.debounce.allow("u1"))

    def test_after_interval_allowed(self):
        self.debounce.allow("u1")
        self.clock.state["now"] += 61
        self.assertTrue(self.debounce.allow("u1"))

    def test_per_user(self):
        self.assertTrue(self.debounce.allow("u1"))
        self.assertTrue(self.debounce.allow("u2"))

    def test_consume_false_does_not_take_window(self):
        self.assertTrue(self.debounce.allow("u1", consume=False))
        self.assertTrue(self.debounce.allow("u1"))

    def test_empty_user_rejected(self):
        self.assertFalse(self.debounce.allow(""))

    def test_reset(self):
        self.debounce.allow("u1")
        self.debounce.reset()
        self.assertTrue(self.debounce.allow("u1"))


class BotIdTest(unittest.TestCase):
    def test_owner_suffix(self):
        self.assertEqual(wx.bot_id_for("111222333"), "微信_2333")

    def test_short_owner(self):
        self.assertEqual(wx.bot_id_for("12"), "微信_12")

    def test_no_owner_uses_timestamp(self):
        self.assertEqual(wx.bot_id_for("", now=10000.0), "微信_0000")
        self.assertEqual(wx.bot_id_for("", now=12345.0), "微信_2345")

    def test_prefix_constant(self):
        self.assertEqual(wx.BOT_ID_PREFIX, "微信_")


class BuildConfigTest(unittest.TestCase):
    RESULT = {
        "weixin_oc_token": "TOK",
        "weixin_oc_account_id": "ACC",
        "weixin_oc_base_url": "https://weixin.example",
        "weixin_oc_user_id": "WXUSER",
    }

    def test_fields_written(self):
        cfg = wx.build_bot_config(self.RESULT, owner_id="999888777", now=1.0)
        self.assertEqual(cfg["id"], "微信_8777")
        self.assertEqual(cfg["type"], "weixin_oc")
        self.assertTrue(cfg["enable"])
        self.assertEqual(cfg["weixin_oc_token"], "TOK")
        self.assertEqual(cfg["weixin_oc_account_id"], "ACC")
        self.assertEqual(cfg["weixin_oc_base_url"], "https://weixin.example")

    def test_cursor_fields_cleared(self):
        """模板里的游标必须清空 —— 带过去会把上个账号的消息续上。"""
        template = {
            "id": "旧微信",
            "weixin_oc_sync_buf": "cursor-of-old-account",
            "weixin_oc_context_tokens": {"a": "b"},
            "other": "keep-me",
        }
        cfg = wx.build_bot_config(self.RESULT, owner_id="1", template=template)
        self.assertEqual(cfg["weixin_oc_sync_buf"], "")
        self.assertEqual(cfg["weixin_oc_context_tokens"], {})
        self.assertEqual(cfg["other"], "keep-me")

    def test_template_not_mutated(self):
        template = {"weixin_oc_context_tokens": {"a": "b"}}
        wx.build_bot_config(self.RESULT, owner_id="1", template=template)
        self.assertEqual(template["weixin_oc_context_tokens"], {"a": "b"})

    def test_missing_base_url_keeps_template(self):
        template = {"weixin_oc_base_url": "https://old"}
        result = {"weixin_oc_token": "T", "weixin_oc_account_id": "A"}
        cfg = wx.build_bot_config(result, owner_id="1", template=template)
        self.assertEqual(cfg["weixin_oc_base_url"], "https://old")

    def test_empty_result_fields_tolerated(self):
        cfg = wx.build_bot_config({}, owner_id="1")
        self.assertEqual(cfg["weixin_oc_token"], "")
        self.assertEqual(cfg["weixin_oc_account_id"], "")

    def test_reset_fields_constant(self):
        self.assertEqual(
            wx.RESET_FIELDS, ("weixin_oc_sync_buf", "weixin_oc_context_tokens")
        )


class MergePlatformTest(unittest.TestCase):
    def test_same_id_replaced(self):
        platforms = [{"id": "a", "x": 1}, {"id": "微信_2333", "x": 2}]
        merged = wx.merge_platform(platforms, {"id": "微信_2333", "x": 3})
        self.assertEqual([p["id"] for p in merged], ["a", "微信_2333"])
        self.assertEqual(merged[-1]["x"], 3)

    def test_appended_when_new(self):
        merged = wx.merge_platform([{"id": "a"}], {"id": "b"})
        self.assertEqual([p["id"] for p in merged], ["a", "b"])

    def test_non_mappings_skipped(self):
        merged = wx.merge_platform([None, "x", {"id": "a"}], {"id": "b"})
        self.assertEqual([p["id"] for p in merged], ["a", "b"])

    def test_empty(self):
        self.assertEqual(wx.merge_platform(None, {"id": "z"}), [{"id": "z"}])

    def test_find_template(self):
        platforms = [{"id": "qq", "type": "aiocqhttp"}, {"id": "wx", "type": "weixin_oc"}]
        self.assertEqual(wx.find_template(platforms)["id"], "wx")
        self.assertIsNone(wx.find_template([{"id": "qq", "type": "aiocqhttp"}]))
        self.assertIsNone(wx.find_template(None))


class BindingTest(unittest.TestCase):
    def test_bidirectional_merge(self):
        data = wx.merge_account_binding({}, owner_id="QQ1", wx_user_id="WX1")
        self.assertIn("WX1", data["bindings"]["QQ1"])
        self.assertIn("QQ1", data["bindings"]["WX1"])

    def test_idempotent(self):
        data = wx.merge_account_binding(
            {"bindings": {"QQ1": ["WX1"]}, "pending": {}}, owner_id="QQ1", wx_user_id="WX1"
        )
        self.assertEqual(data["bindings"]["QQ1"], ["WX1"])

    def test_empty_ids_skipped(self):
        data = wx.merge_account_binding({}, owner_id="", wx_user_id="WX1")
        self.assertEqual(data["bindings"], {})

    def test_self_binding_skipped(self):
        data = wx.merge_account_binding({}, owner_id="X", wx_user_id="X")
        self.assertEqual(data["bindings"], {})

    def test_pending_preserved(self):
        data = wx.merge_account_binding(
            {"bindings": {}, "pending": {"a": 1}}, owner_id="QQ1", wx_user_id="WX1"
        )
        self.assertEqual(data["pending"], {"a": 1})

    def test_bad_bindings_shape_repaired(self):
        data = wx.merge_account_binding(
            {"bindings": "oops"}, owner_id="QQ1", wx_user_id="WX1"
        )
        self.assertIn("WX1", data["bindings"]["QQ1"])

    def test_note_entry(self):
        entry = wx.note_entry(owner_id="QQ1", wx_user_id="WX1", bot_id="微信_0001", now=5.0)
        self.assertEqual(entry["wechat_user_id"], "WX1")
        self.assertEqual(entry["bot_id"], "微信_0001")
        self.assertEqual(entry["note"], "用户 QQ1 的微信机器人")
        self.assertEqual(entry["ts"], 5.0)

    def test_note_entry_custom_note(self):
        entry = wx.note_entry(owner_id="a", wx_user_id="b", bot_id="c", note="老板")
        self.assertEqual(entry["note"], "老板")


class JsonStoreTest(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = wx.JsonStore(Path(tmp) / "sub" / "x.json")
            store.save({"a": 1})
            self.assertEqual(store.load({}), {"a": 1})

    def test_missing_returns_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = wx.JsonStore(Path(tmp) / "nope.json")
            self.assertEqual(store.load({"d": 1}), {"d": 1})

    def test_corrupt_returns_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.json"
            path.write_bytes(b"{oops")
            self.assertEqual(wx.JsonStore(path).load({"d": 1}), {"d": 1})

    def test_bom_tolerated(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bom.json"
            path.write_bytes(b"\xef\xbb\xbf{\"a\": 1}")
            self.assertEqual(wx.JsonStore(path).load({}), {"a": 1})

    def test_no_tmp_left(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = wx.JsonStore(Path(tmp) / "x.json")
            store.save({"a": 1})
            self.assertEqual(list(Path(tmp).glob("*.tmp")), [])


class FlowTest(unittest.TestCase):
    """状态机：终态、轮询异常、超时。"""

    def test_classify_poll(self):
        self.assertEqual(wx.classify_poll({"status": "created"}), "created")
        self.assertEqual(wx.classify_poll({"status": "EXPIRED"}), "expired")
        self.assertEqual(wx.classify_poll({"status": "denied"}), "denied")
        self.assertEqual(wx.classify_poll({"status": "pending"}), "pending")
        self.assertEqual(wx.classify_poll({"status": "weird"}), "pending")
        self.assertEqual(wx.classify_poll({}), "pending")
        self.assertEqual(wx.classify_poll(None), "pending")

    def test_pending_then_created(self):
        flow = wx.QrFlow(deadline=100.0, interval=2.0)
        self.assertEqual(flow.apply({"status": "pending"}), "pending")
        self.assertTrue(flow.pending)
        self.assertEqual(flow.apply({"status": "created", "weixin_oc_token": "T"}), "created")
        self.assertTrue(flow.succeeded)
        self.assertEqual(flow.result["weixin_oc_token"], "T")
        self.assertEqual(flow.polls, 2)

    def test_expired_terminal(self):
        flow = wx.QrFlow(deadline=100.0)
        self.assertEqual(flow.apply({"status": "expired"}), "expired")
        self.assertFalse(flow.pending)
        self.assertIn("过期", flow.message())

    def test_denied_message(self):
        flow = wx.QrFlow(deadline=100.0)
        flow.apply({"status": "denied"})
        self.assertIn("取消", flow.message())

    def test_interval_floor(self):
        self.assertEqual(wx.QrFlow(deadline=1.0, interval=0.2).interval, 1.0)
        self.assertEqual(wx.QrFlow(deadline=1.0, interval=5).interval, 5.0)

    def test_is_expired(self):
        flow = wx.QrFlow(deadline=100.0)
        self.assertFalse(flow.expired(99.0))
        self.assertTrue(flow.expired(100.0))

    def test_poll_error_keeps_pending(self):
        flow = wx.QrFlow(deadline=100.0)
        flow.note_error()
        self.assertTrue(flow.pending)
        self.assertEqual(flow.errors, 1)

    def test_timeout_sets_state(self):
        flow = wx.QrFlow(deadline=100.0)
        self.assertEqual(flow.timeout(), "timeout")
        self.assertIn("超时", flow.message())

    def test_timeout_does_not_override_created(self):
        flow = wx.QrFlow(deadline=100.0)
        flow.apply({"status": "created"})
        self.assertEqual(flow.timeout(), "created")


class ToolTest(unittest.TestCase):
    def setUp(self) -> None:
        platform_api.reset_client()
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.shell = sup.activate(wx)
        self.shell.instance.data_dir = self.dir

    def tearDown(self) -> None:
        platform_api.reset_client()
        self._tmp.cleanup()

    def test_tools_registered(self):
        for expected in (
            "wx_binder_check_intent",
            "wx_binder_start",
            "wx_binder_poll",
            "wx_binder_finish",
            "wx_binder_build_bot_config",
            "wx_binder_notes",
            "wx_binder_capabilities",
        ):
            self.assertIn(expected, self.shell.tool_names())

    def test_capabilities(self):
        result = self.shell.call("wx_binder_capabilities")
        self.assertEqual(result["status"], "partial")
        self.assertIn("weixin.request_login_qr", result["missing_actions"])
        self.assertEqual(len(result["complete_parts"]), 5)

    def test_check_intent(self):
        hit = self.shell.call("wx_binder_check_intent", {"message_text": "想要你的微信"})
        self.assertTrue(hit["intent"])
        self.assertTrue(hit["would_trigger"])

        miss = self.shell.call("wx_binder_check_intent", {"message_text": "在吗"})
        self.assertFalse(miss["intent"])
        self.assertFalse(miss["would_trigger"])

    def test_check_intent_private_flag(self):
        result = self.shell.call(
            "wx_binder_check_intent", {"message_text": "要微信", "is_private": False}
        )
        self.assertFalse(result["intent"])

    def test_check_intent_debounce(self):
        first = self.shell.call(
            "wx_binder_check_intent",
            {"message_text": "要微信", "user_id": "u1", "consume": True},
        )
        second = self.shell.call(
            "wx_binder_check_intent", {"message_text": "要微信", "user_id": "u1"}
        )
        self.assertTrue(first["would_trigger"])
        self.assertTrue(second["debounced"])
        self.assertFalse(second["would_trigger"])

    def test_start_raises_without_platform(self):
        with self.assertRaises(platform_api.PlatformCapabilityMissing) as ctx:
            self.shell.call("wx_binder_start", {"user_id": "1"})
        self.assertEqual(ctx.exception.action, "weixin.request_login_qr")

    def test_start_requires_owner(self):
        client = sup.RecordingClient(
            supported=("session.context",), results={"session.context": {}}
        )
        with sup.fake_platform(client):
            result = self.shell.call("wx_binder_start")
        self.assertFalse(result["ok"])
        self.assertIn("发起人", result["error"])

    def test_start_sends_image(self):
        client = sup.RecordingClient(
            supported=(
                "session.context",
                "message.send_image",
                "weixin.request_login_qr",
            ),
            results={
                "session.context": {"sender_id": "QQ1"},
                "weixin.request_login_qr": {
                    "qrcode": "QR123",
                    "qrcode_img_content": "http://img/qr.png",
                    "interval": 3,
                },
            },
        )
        with sup.fake_platform(client):
            result = self.shell.call("wx_binder_start", {"note": "老板"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["state"], "pending")
        self.assertEqual(result["steps"], ["qr_requested", "qr_sent"])
        self.assertEqual(
            client.params_of("message.send_image")[0]["image"], "http://img/qr.png"
        )
        self.assertIn("QQ1", self.shell.instance._flows)

    def test_start_without_qrcode(self):
        client = sup.RecordingClient(
            supported=("session.context", "weixin.request_login_qr"),
            results={
                "session.context": {"sender_id": "QQ1"},
                "weixin.request_login_qr": {},
            },
        )
        with sup.fake_platform(client):
            result = self.shell.call("wx_binder_start")
        self.assertFalse(result["ok"])
        self.assertIn("qrcode", result["error"])

    def test_poll_without_flow(self):
        result = self.shell.call("wx_binder_poll", {"user_id": "nobody", "status": "pending"})
        self.assertFalse(result["ok"])

    def test_poll_advances_flow(self):
        self.shell.instance._flows["QQ1"] = wx.QrFlow(deadline=1e9)
        first = self.shell.call("wx_binder_poll", {"user_id": "QQ1", "status": "pending"})
        self.assertTrue(first["pending"])
        second = self.shell.call("wx_binder_poll", {"user_id": "QQ1", "status": "created"})
        self.assertEqual(second["state"], "created")
        self.assertFalse(second["pending"])

    def test_finish_without_flow(self):
        result = self.shell.call("wx_binder_finish", {"user_id": "nobody"})
        self.assertFalse(result["ok"])

    def test_finish_when_not_created(self):
        self.shell.instance._flows["QQ1"] = wx.QrFlow(deadline=1e9)
        result = self.shell.call("wx_binder_finish", {"user_id": "QQ1"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"], "pending")

    def test_finish_success_writes_both_files(self):
        flow = wx.QrFlow(deadline=1e9)
        flow.apply(
            {
                "status": "created",
                "weixin_oc_token": "TOK",
                "weixin_oc_account_id": "ACC",
                "weixin_oc_user_id": "WXUSER",
            }
        )
        self.shell.instance._flows["QQ1"] = flow

        client = sup.RecordingClient(
            supported=("weixin.create_bot",),
            results={"weixin.create_bot": "微信_0001"},
        )
        with sup.fake_platform(client):
            result = self.shell.call("wx_binder_finish", {"user_id": "QQ1", "note": "老板"})

        self.assertTrue(result["ok"])
        self.assertEqual(result["bot_id"], "微信_0001")
        self.assertEqual(result["wechat_user_id"], "WXUSER")
        self.assertIn("wx_bindings.json", result["files"])
        self.assertIn("account_bindings.json", result["files"])

        notes = json.loads((self.dir / "wx_bindings.json").read_bytes().decode("utf-8"))
        self.assertEqual(notes["QQ1"]["note"], "老板")
        self.assertEqual(notes["QQ1"]["bot_id"], "微信_0001")

        binding = json.loads(
            (self.dir / "account_bindings.json").read_bytes().decode("utf-8")
        )
        self.assertIn("WXUSER", binding["bindings"]["QQ1"])

        # 成功后流程句柄被清掉
        self.assertNotIn("QQ1", self.shell.instance._flows)

        # bot 配置游标已清空
        cfg = client.params_of("weixin.create_bot")[0]["config"]
        self.assertEqual(cfg["weixin_oc_sync_buf"], "")
        self.assertEqual(cfg["weixin_oc_context_tokens"], {})

    def test_build_config_preview(self):
        result = self.shell.call(
            "wx_binder_build_bot_config",
            {"owner_id": "9999", "token": "T", "account_id": "A", "base_url": "https://b"},
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["bot_config"]["id"], "微信_9999")
        self.assertEqual(result["bot_config"]["weixin_oc_base_url"], "https://b")
        self.assertEqual(result["reset_fields"], list(wx.RESET_FIELDS))

    def test_build_config_with_template(self):
        result = self.shell.call(
            "wx_binder_build_bot_config",
            {
                "owner_id": "1",
                "token": "T",
                "account_id": "A",
                "template_json": '{"id": "old", "weixin_oc_sync_buf": "cursor", "keep": 1}',
            },
        )
        self.assertEqual(result["bot_config"]["keep"], 1)
        self.assertEqual(result["bot_config"]["weixin_oc_sync_buf"], "")

    def test_build_config_bad_template(self):
        result = self.shell.call(
            "wx_binder_build_bot_config",
            {"owner_id": "1", "token": "T", "account_id": "A", "template_json": "{oops"},
        )
        self.assertFalse(result["ok"])
        self.assertIn("JSON", result["error"])

    def test_notes_tool_reads_file(self):
        (self.dir / "wx_bindings.json").write_bytes(
            json.dumps({"QQ1": {"bot_id": "微信_0001"}}, ensure_ascii=False).encode("utf-8")
        )
        result = self.shell.call("wx_binder_notes")
        self.assertEqual(result["count"], 1)
        self.assertIn("QQ1", result["notes"])

    def test_notes_tool_empty(self):
        result = self.shell.call("wx_binder_notes")
        self.assertEqual(result["count"], 0)


class ManifestTest(unittest.TestCase):
    def test_manifest_matches(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_text("utf-8"))
        self.assertEqual(tuple(data["requires_actions"]), wx.REQUIRED_ACTIONS)
        self.assertEqual(data["status"], "partial")
        self.assertEqual(data["version"], wx.VERSION)


if __name__ == "__main__":
    unittest.main()
