"""``bot-guard`` 的测试。

覆盖：身份解析（ident 三规则）、主动行为三条降级判据、去重（含环形淘汰与
秒级时间）、滑窗计数与裁剪、验证码状态机（通过/答错/超时/判 bot）、
bot 标记与永久禁 LLM、每日一次通知、两个钩子的结论形状、四个工具、持久化。

**不发任何外部 HTTP**，也不依赖 Pillow。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

_PLUGIN_DIR = Path(__file__).resolve().parent
_HOST_ROOT = _PLUGIN_DIR.parent.parent
_SHARED = _PLUGIN_DIR.parent / "_shared"
for _p in (str(_HOST_ROOT), str(_PLUGIN_DIR), str(_SHARED)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import plugin_api  # noqa: E402
import plugin_test_support  # noqa: E402

bg = plugin_test_support.load_plugin_module(_PLUGIN_DIR)


# ---------------------------------------------------------------------------
# 现场
# ---------------------------------------------------------------------------


class HookCtx:
    """宿主 `_HookContext` 的最小同形物。"""

    def __init__(self, hook: str, payload: dict) -> None:
        self.hook = hook
        self.payload = payload

    def get(self, key, default=None):
        return self.payload.get(key, default)


def call(instance, method: str, args: dict | None = None):
    return plugin_api.run_sync(plugin_api.invoke(getattr(instance, method), args or {}))


def hook_result(instance, method: str, payload: dict) -> dict:
    """跑一个钩子方法，把结论转成线上 JSON 形态。"""
    outcome = plugin_api.run_sync(plugin_api.invoke(getattr(instance, method), HookCtx(method, payload)))
    if hasattr(outcome, "to_json"):
        return outcome.to_json()
    raise AssertionError(f"钩子返回了非结论对象: {type(outcome).__name__}")


def ident(sender: str = "42", **extra) -> dict:
    out = {"sender_id": sender, "session_id": f"qq:{sender}", "platform": "qq"}
    out.update(extra)
    return out


class GuardCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="bot-guard-")
        self.root = Path(self._tmp.name)
        self.plugin = bg.BotGuardPlugin()
        self.plugin.state = bg.BotState(self.root / "state.json").load()
        self.plugin.notify = bg.NotifyLog(self.root / "notify.json").load()
        self.plugin.cfg.update(
            {
                "enabled": True,
                "hourly_limit": 3,
                "captcha_ttl": 180,
                "captcha_length": 4,
                "max_fails": 2,
                "log_blocked": False,
            }
        )
        self.now = 1000.0
        # 假时钟：工具（tool_status）内部也读时钟，所以要让它走同一条假时间轴。
        self.plugin.clock = lambda: self.now

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def evaluate(self, text: str, **idkw) -> dict:
        payload = {"user_text": text, "ident": ident(**idkw)}
        return self.plugin.evaluate(payload, now=self.now)

    def tick(self, seconds: float = 1.0) -> None:
        self.now += seconds
    def exhaust(self, key: str = "42") -> dict:
        """把某人的主动计数顶到阈值，返回出验证码那次的判定。"""
        out = {}
        for i in range(self.plugin.hourly_limit()):
            self.tick()
            out = self.evaluate(f"第 {i} 条", sender_id=key)
        return out

    @property
    def code(self) -> str:
        pending = next(iter(self.plugin.state.pending.values()))
        return pending.code


# ---------------------------------------------------------------------------
# 身份
# ---------------------------------------------------------------------------


class IdentTest(unittest.TestCase):
    def test_only_present_keys(self) -> None:
        out = bg.ident_of({"ident": {"sender_id": "42", "group_id": None, "session_id": "", "platform": "qq"}})
        self.assertEqual(out, {"sender_id": "42", "platform": "qq"})
        self.assertNotIn("group_id", out, "空值不能写成空字符串")
        self.assertNotIn("session_id", out)

    def test_missing_ident_is_empty(self) -> None:
        self.assertEqual(bg.ident_of({"user_text": "x"}), {})
        self.assertEqual(bg.ident_of(None), {})
        self.assertEqual(bg.ident_of({"ident": "not-a-dict"}), {})

    def test_legacy_flat_keys(self) -> None:
        """老内核 / 手写 payload 把 id 放顶层也能认。"""
        self.assertEqual(bg.ident_of({"sender_id": "7", "platform": "tg"}), {"sender_id": "7", "platform": "tg"})

    def test_identity_key_prefers_session(self) -> None:
        self.assertEqual(bg.identity_key({"session_id": "qq:1", "sender_id": "1"}), "qq:1")

    def test_identity_key_falls_back_to_sender(self) -> None:
        self.assertEqual(bg.identity_key({"sender_id": "1", "platform": "qq"}), "qq:1")
        self.assertEqual(bg.identity_key({"sender_id": "1"}), "1")

    def test_identity_key_global_bucket(self) -> None:
        self.assertEqual(bg.identity_key({}), "_", "全空退回单桶，而不是空字符串")

    def test_user_key_ignores_session(self) -> None:
        """标记按人不按会话：同一个 sender 在群和私聊是同一个键。"""
        self.assertEqual(bg.user_key({"sender_id": "1", "platform": "qq"}), "qq:1")
        self.assertEqual(bg.user_key({"session_id": "qq:1"}), "")


# ---------------------------------------------------------------------------
# 主动行为判定
# ---------------------------------------------------------------------------


class ProactiveTest(unittest.TestCase):
    def test_command_prefix(self) -> None:
        for prefix in ("/", "!", "#", "／", "！", "＃"):
            with self.subTest(prefix=prefix):
                ok, signal = bg.is_proactive(f"{prefix}抽卡", {"sender_id": "1", "group_id": "9"})
                self.assertTrue(ok)
                self.assertEqual(signal, "command")

    def test_at_marker(self) -> None:
        ok, signal = bg.is_proactive("@全体成员 开会", {"sender_id": "1", "group_id": "9"})
        self.assertTrue(ok)
        self.assertEqual(signal, "at")
        ok2, _ = bg.is_proactive("@12345 你好", {"sender_id": "1", "group_id": "9"})
        self.assertTrue(ok2)

    def test_private_when_group_absent(self) -> None:
        ok, signal = bg.is_proactive("随便聊聊", {"sender_id": "1"})
        self.assertTrue(ok)
        self.assertEqual(signal, "private")

    def test_group_chat_plain_text_is_passive(self) -> None:
        """群聊里没有指令/艾特的普通文本 = 被动触发，不计入限流。"""
        ok, signal = bg.is_proactive("随便聊聊", {"sender_id": "1", "group_id": "9"})
        self.assertFalse(ok)
        self.assertEqual(signal, "")

    def test_empty_text_is_passive(self) -> None:
        ok, _ = bg.is_proactive("   ", {"sender_id": "1"})
        self.assertFalse(ok)

    def test_reply_signal_is_absent(self) -> None:
        """引用消息判不出来（payload 没有组件）—— 如实：算被动。"""
        ok, _ = bg.is_proactive("好的", {"sender_id": "1", "group_id": "9"})
        self.assertFalse(ok)


# ---------------------------------------------------------------------------
# 去重
# ---------------------------------------------------------------------------


class SeenSetTest(unittest.TestCase):
    def test_check_and_add(self) -> None:
        seen = bg.SeenSet(limit=3)
        self.assertFalse(seen.check_and_add("a"))
        self.assertTrue(seen.check_and_add("a"))
        self.assertEqual(len(seen), 1)

    def test_ring_eviction(self) -> None:
        seen = bg.SeenSet(limit=2)
        for item in ("a", "b", "c"):
            seen.add(item)
        self.assertEqual(seen.to_list(), ["b", "c"])
        self.assertNotIn("a", seen)

    def test_roundtrip(self) -> None:
        seen = bg.SeenSet.from_list(["a", "b", "a"])
        self.assertEqual(seen.to_list(), ["a", "b"])


class MessageIdTest(unittest.TestCase):
    def test_prefers_explicit_message_id(self) -> None:
        mid = bg.message_id_of("x", {"sender_id": "1", "message_id": "777"})
        self.assertEqual(mid, "mid:777")

    def test_same_second_same_text_collides(self) -> None:
        """这正是「bridge 多实例重复上报」要挡的场景。"""
        a = bg.message_id_of("x", ident(), now=1000.9)
        b = bg.message_id_of("x", ident(), now=1000.1)
        self.assertEqual(a, b)

    def test_different_second_differs(self) -> None:
        a = bg.message_id_of("x", ident(), now=1000)
        b = bg.message_id_of("x", ident(), now=1001)
        self.assertNotEqual(a, b)

    def test_different_user_differs(self) -> None:
        a = bg.message_id_of("x", ident("1"), now=1000)
        b = bg.message_id_of("x", ident("2"), now=1000)
        self.assertNotEqual(a, b)


# ---------------------------------------------------------------------------
# 滑窗
# ---------------------------------------------------------------------------


class SlidingWindowTest(unittest.TestCase):
    def test_counts_within_window(self) -> None:
        window = bg.SlidingWindow(window=10)
        self.assertEqual(window.record("k", 100), 1)
        self.assertEqual(window.record("k", 105), 2)
        self.assertEqual(window.count("k", 108), 2)

    def test_old_entries_expire(self) -> None:
        window = bg.SlidingWindow(window=10)
        window.record("k", 100)
        window.record("k", 105)
        self.assertEqual(window.count("k", 111), 1, "100 已出窗")
        self.assertEqual(window.count("k", 120), 0)

    def test_boundary_is_exclusive(self) -> None:
        """正好等于窗口下界的条目算出窗（原实现是 `>` 而不是 `>=` 的等价形态）。"""
        window = bg.SlidingWindow(window=10)
        window.record("k", 100)
        self.assertEqual(window.count("k", 110), 0)

    def test_reset(self) -> None:
        window = bg.SlidingWindow(window=10)
        window.record("k", 100)
        window.reset("k")
        self.assertEqual(window.count("k", 100), 0)

    def test_maxlen_trims(self) -> None:
        window = bg.SlidingWindow(window=10_000, maxlen=2)
        for i in range(5):
            window.record("k", 100 + i)
        self.assertEqual(len(window.snapshot()["k"]), 2)

    def test_prune_drops_dead_buckets(self) -> None:
        window = bg.SlidingWindow(window=10)
        window.record("a", 100)
        window.record("b", 200)
        self.assertEqual(window.prune(205), 1)
        self.assertNotIn("a", window.snapshot())


# ---------------------------------------------------------------------------
# 验证码状态机
# ---------------------------------------------------------------------------


class CaptchaTest(GuardCase):
    def test_threshold_issues_captcha(self) -> None:
        out = self.exhaust()
        self.assertEqual(out["kind"], "captcha_issued")
        self.assertEqual(out["decision"], "blocked")
        self.assertIn("验证", out["reason"])
        self.assertEqual(len(self.plugin.state.pending), 1)

    def test_correct_answer_passes_and_resets(self) -> None:
        self.exhaust()
        code = self.code
        self.tick()
        out = self.evaluate(code, sender_id="42")
        self.assertEqual(out["kind"], "captcha_ok")
        self.assertEqual(out["decision"], "continue")
        self.assertIn("验证通过", out["notice"])
        self.assertEqual(self.plugin.state.pending, {})
        self.assertFalse(self.plugin.is_marked("qq:42"))

    def test_answer_tolerates_extra_text(self) -> None:
        """原实现 `re.sub(r"\\D", "", text)` —— 「是 3841 吧」也算对。"""
        self.exhaust()
        code = self.code
        self.tick()
        out = self.evaluate(f"是 {code} 吧", sender_id="42")
        self.assertEqual(out["kind"], "captcha_ok")

    def test_wrong_answer_reissues_with_fewer_chances(self) -> None:
        self.exhaust()
        self.tick()
        out = self.evaluate("0000" if self.code != "0000" else "1111", sender_id="42")
        self.assertEqual(out["kind"], "captcha_retry")
        self.assertIn("还剩 1 次机会", out["reason"])
        self.assertEqual(next(iter(self.plugin.state.pending.values())).fails, 1)

    def test_two_wrong_answers_mark_bot(self) -> None:
        self.exhaust()
        for _ in range(2):
            self.tick()
            wrong = "0000" if self.code != "0000" else "1111"
            out = self.evaluate(wrong, sender_id="42")
        self.assertEqual(out["kind"], "captcha_failed_marked")
        self.assertTrue(self.plugin.is_marked("qq:42"))
        self.assertEqual(self.plugin.state.pending, {})

    def test_timeout_reissues(self) -> None:
        self.exhaust()
        old = self.code
        self.now += self.plugin.captcha_ttl() + 1
        out = self.evaluate(old, sender_id="42")
        self.assertEqual(out["kind"], "captcha_timeout")
        self.assertIn("超时", out["reason"])
        self.assertEqual(len(self.plugin.state.pending), 1)

    def test_pending_reply_not_deduped(self) -> None:
        """连续输错不能被去重吞掉 —— 否则 fail 计数永远到不了阈值。"""
        self.exhaust()
        for _ in range(2):
            self.tick()
            wrong = "0000" if self.code != "0000" else "1111"
            out = self.evaluate(wrong, sender_id="42")
        self.assertEqual(out["kind"], "captcha_failed_marked")

    def test_render_captcha_spaces_digits(self) -> None:
        rendered = bg.render_captcha("1234")
        self.assertIn("1 2 3 4", rendered)
        self.assertIn("4 位", rendered)

    def test_make_code_length(self) -> None:
        self.assertEqual(len(bg.make_code(6)), 6)
        self.assertTrue(bg.make_code(6).isdigit())

    def test_digits_of(self) -> None:
        self.assertEqual(bg.digits_of("是 3a8b4c1吧"), "3841")
        self.assertEqual(bg.digits_of(""), "")


# ---------------------------------------------------------------------------
# 标记 / 永久禁 LLM / 每日通知
# ---------------------------------------------------------------------------


class MarkedTest(GuardCase):
    def test_marked_user_is_blocked(self) -> None:
        self.plugin.mark("qq:42", reason="测试")
        out = self.evaluate("你好", sender_id="42")
        self.assertEqual(out["kind"], "marked")
        self.assertEqual(out["decision"], "blocked")
        self.assertIn("永久限制", out["reason"])

    def test_marked_second_time_same_day_is_silent(self) -> None:
        self.plugin.mark("qq:42", reason="测试")
        first = self.evaluate("你好", sender_id="42")
        second = self.evaluate("再试一次", sender_id="42")
        self.assertTrue(first["reason"], "第一次给文案")
        self.assertEqual(second["reason"], "", "同一天不再重复提醒")
        self.assertTrue(second.get("silent"))

    def test_daily_notice_resets_next_day(self) -> None:
        self.plugin.mark("qq:42", reason="测试")
        self.evaluate("你好", sender_id="42")
        self.plugin.state.notified_day.clear()
        self.plugin.notify.sent_day.clear()
        again = self.evaluate("隔天", sender_id="42")
        self.assertTrue(again["reason"])

    def test_release_restores(self) -> None:
        self.plugin.mark("qq:42", reason="测试")
        self.assertTrue(self.plugin.release("qq:42"))
        out = self.evaluate("我又来了", sender_id="42")
        self.assertEqual(out["kind"], "normal")

    def test_release_unknown_returns_false(self) -> None:
        self.assertFalse(self.plugin.release("qq:nobody"))

    def test_mark_clears_counter_and_pending(self) -> None:
        self.exhaust()
        self.plugin.mark("qq:42", reason="测试")
        self.assertEqual(self.plugin.state.pending, {})
        self.assertEqual(self.plugin.state.window.count("qq:42", self.now), 0)

    def test_notice_log_is_separate_file(self) -> None:
        self.plugin.mark("qq:42", reason="测试")
        self.evaluate("你好", sender_id="42")
        self.assertTrue(self.plugin.notify.path.is_file())
        self.assertTrue(self.plugin.state.path.is_file())
        self.assertNotEqual(self.plugin.notify.path, self.plugin.state.path)


# ---------------------------------------------------------------------------
# 完整判定流程
# ---------------------------------------------------------------------------


class EvaluateTest(GuardCase):
    def test_disabled_passes_everything(self) -> None:
        self.plugin.cfg["enabled"] = False
        out = self.evaluate("随便", sender_id="42")
        self.assertEqual(out["kind"], "disabled")
        self.assertEqual(out["decision"], "continue")

    def test_duplicate_blocked_silently(self) -> None:
        first = self.evaluate("同一句", sender_id="42")
        self.tick(0.1)
        second = self.evaluate("同一句", sender_id="42")
        self.assertEqual(first["kind"], "normal")
        self.assertEqual(second["kind"], "duplicate")
        self.assertTrue(second["duplicate"])
        self.assertEqual(second["decision"], "blocked")

    def test_passive_not_counted(self) -> None:
        out = self.evaluate("闲聊一句", sender_id="42", group_id="9")
        self.assertEqual(out["kind"], "passive")
        self.assertEqual(out["count"], 0)
        self.assertEqual(self.plugin.state.window.count("qq:42", self.now), 0)

    def test_counter_keyed_by_session(self) -> None:
        self.plugin.cfg["hourly_limit"] = 100
        self.evaluate("/a", sender_id="42", session_id="qq:42")
        self.evaluate("/b", sender_id="42", session_id="qq:42#g9")
        self.assertEqual(self.plugin.state.window.count("qq:42", self.now), 1)
        self.assertEqual(self.plugin.state.window.count("qq:42#g9", self.now), 1)

    def test_no_identity_uses_global_bucket(self) -> None:
        self.plugin.cfg["hourly_limit"] = 100
        out = self.plugin.evaluate({"user_text": "/x"}, now=self.now)
        self.assertFalse(out["identity_available"])
        self.assertEqual(out["key"], "_")


# ---------------------------------------------------------------------------
# 钩子结论
# ---------------------------------------------------------------------------


class HookTest(GuardCase):
    def test_continue_shape(self) -> None:
        out = hook_result(self.plugin, "gate_turn", {"user_text": "你好", "ident": ident()})
        self.assertEqual(out, {"decision": "continue"})

    def test_blocked_shape_has_readable_reason(self) -> None:
        self.plugin.mark("qq:42", reason="测试")
        out = hook_result(self.plugin, "gate_turn", {"user_text": "你好", "ident": ident()})
        self.assertEqual(out["decision"], "blocked")
        self.assertIn("永久限制", out["reason"])

    def test_silent_path_gives_empty_reason(self) -> None:
        """静默意图：reason 空串（宿主没实现 silent 字段时的最近近似）。"""
        self.plugin.mark("qq:42", reason="测试")
        hook_result(self.plugin, "gate_turn", {"user_text": "第一次", "ident": ident()})
        self.tick(1)
        out = hook_result(self.plugin, "gate_turn", {"user_text": "第二次", "ident": ident()})
        self.assertEqual(out["decision"], "blocked")
        self.assertEqual(out["reason"], "")

    def test_llm_request_falls_back_to_messages(self) -> None:
        """`on_llm_request` 的 payload 可能只有 messages，没有 user_text。"""
        self.plugin.mark("qq:42", reason="测试")
        out = hook_result(
            self.plugin,
            "gate_request",
            {"stage": "decide", "messages": [{"role": "user", "content": "你好"}], "ident": ident()},
        )
        self.assertEqual(out["decision"], "blocked")

    def test_llm_request_skips_summarize(self) -> None:
        """summarize 阶段不重复拦 —— 那一轮 decide 已放行过。"""
        self.plugin.mark("qq:42", reason="测试")
        out = hook_result(
            self.plugin,
            "gate_request",
            {"stage": "summarize", "messages": [], "ident": ident()},
        )
        self.assertEqual(out, {"decision": "continue"})

    def test_hooks_registered_with_priority(self) -> None:
        registry = plugin_api.default_registry()
        for name in ("on_turn_begin", "on_llm_request"):
            records = [r for r in registry.hooks.get(name, []) if r.plugin_id == "bot-guard"]
            self.assertTrue(records, f"{name} 未注册")
            self.assertLess(records[0].priority, 100, "要抢在默认优先级之前")


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


class ToolTest(GuardCase):
    def test_status_reports_degradations(self) -> None:
        out = call(self.plugin, "tool_status", {"user_id": "qq:42"})
        self.assertTrue(out["ok"])
        self.assertFalse(out["captcha_gif_supported"])
        self.assertEqual(out["captcha_kind"], "text")
        self.assertFalse(out["group_scoped"])
        self.assertFalse(out["silent_supported"])
        self.assertTrue(out["proactive_signals"])

    def test_status_for_user(self) -> None:
        self.exhaust()
        out = call(self.plugin, "tool_status", {"user_id": "qq:42"})
        self.assertTrue(out["user"]["pending"])
        self.assertEqual(out["user"]["count"], self.plugin.hourly_limit())

    def test_list_empty(self) -> None:
        out = call(self.plugin, "tool_list")
        self.assertEqual(out["count"], 0)

    def test_list_after_mark(self) -> None:
        self.plugin.mark("qq:42", reason="刷屏")
        out = call(self.plugin, "tool_list")
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["users"][0]["key"], "qq:42")

    def test_release_tool(self) -> None:
        self.plugin.mark("qq:42", reason="刷屏")
        out = call(self.plugin, "tool_release", {"user_id": "qq:42"})
        self.assertTrue(out["ok"])
        self.assertFalse(self.plugin.is_marked("qq:42"))

    def test_release_unknown(self) -> None:
        out = call(self.plugin, "tool_release", {"user_id": "qq:nobody"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "not_marked")

    def test_release_needs_id(self) -> None:
        out = call(self.plugin, "tool_release", {})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "bad_id")

    def test_mark_tool(self) -> None:
        out = call(self.plugin, "tool_mark", {"user_id": "qq:42", "reason": "人工确认"})
        self.assertTrue(out["ok"])
        self.assertTrue(self.plugin.is_marked("qq:42"))

    def test_reset_tool(self) -> None:
        self.exhaust()
        out = call(self.plugin, "tool_reset", {"user_id": "qq:42"})
        self.assertTrue(out["ok"])
        self.assertEqual(self.plugin.state.window.count("qq:42", self.now), 0)
        self.assertEqual(self.plugin.state.pending, {})


# ---------------------------------------------------------------------------
# 持久化
# ---------------------------------------------------------------------------


class PersistTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="bot-guard-state-")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_state_roundtrip(self) -> None:
        path = self.root / "state.json"
        state = bg.BotState(path).load()
        state.window.record("qq:1", 1000)
        state.marked["qq:1"] = {"marked_at": 1.0, "reason": "r", "sender_name": "n"}
        state.pending["qq:2"] = bg.Pending(code="1234", ts=1000.0, fails=1)
        state.notified_day["qq:1"] = "2026-01-01"
        state.seen.add("h:abc")
        state.save()

        again = bg.BotState(path).load()
        self.assertEqual(again.window.count("qq:1", 1000), 1)
        self.assertIn("qq:1", again.marked)
        self.assertEqual(again.pending["qq:2"].code, "1234")
        self.assertEqual(again.pending["qq:2"].fails, 1)
        self.assertEqual(again.notified_day["qq:1"], "2026-01-01")
        self.assertIn("h:abc", again.seen)

    def test_corrupt_state_degrades(self) -> None:
        path = self.root / "state.json"
        path.write_bytes(b"{not json")
        state = bg.BotState(path).load()
        self.assertIn("读不出来", state.load_error)
        self.assertEqual(state.marked, {})
        self.assertEqual(len(state.seen), 0)

    def test_seen_trimmed_on_save(self) -> None:
        path = self.root / "state.json"
        state = bg.BotState(path).load()
        for i in range(bg.SEEN_LIMIT + 50):
            state.seen.add(f"id{i}")
        state.save()
        again = bg.BotState(path).load()
        self.assertEqual(len(again.seen), bg.SEEN_LIMIT)

    def test_notify_log_roundtrip(self) -> None:
        path = self.root / "notify.json"
        log = bg.NotifyLog(path).load()
        self.assertTrue(log.should_notify("qq:1", "2026-01-01"))
        self.assertFalse(log.should_notify("qq:1", "2026-01-01"))
        log.save()
        again = bg.NotifyLog(path).load()
        self.assertFalse(again.should_notify("qq:1", "2026-01-01"))
        self.assertTrue(again.should_notify("qq:1", "2026-01-02"))

    def test_corrupt_notify_log_degrades(self) -> None:
        path = self.root / "notify.json"
        path.write_bytes(b"[]")
        log = bg.NotifyLog(path).load()
        self.assertEqual(log.sent_day, {})

    def test_pending_from_json_rejects_garbage(self) -> None:
        self.assertIsNone(bg.Pending.from_json({}))
        self.assertIsNone(bg.Pending.from_json({"code": "", "ts": 1}))


# ---------------------------------------------------------------------------
# 注册
# ---------------------------------------------------------------------------


class RegistrationTest(unittest.TestCase):
    def test_registered(self) -> None:
        registry = plugin_api.default_registry()
        self.assertIn("bot-guard", registry.plugins)
        self.assertEqual(registry.plugins["bot-guard"].capabilities, frozenset({"hooks", "tools"}))
        expected = {"botguard_status", "botguard_list", "botguard_release", "botguard_mark", "botguard_reset"}
        self.assertTrue(expected.issubset(set(registry.tools)))

    def test_tools_documented(self) -> None:
        registry = plugin_api.default_registry()
        for name, record in registry.tools.items():
            if record.plugin_id != "bot-guard":
                continue
            with self.subTest(tool=name):
                self.assertTrue(record.description)
                self.assertEqual(record.schema.get("type"), "object")


if __name__ == "__main__":
    unittest.main()
