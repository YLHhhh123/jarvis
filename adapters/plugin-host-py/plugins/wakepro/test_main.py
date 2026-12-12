"""wakepro 的单元测试。

七块：

1. 文本工具 —— 指令名、前缀、机器人号段、复读归一化
2. 语义打分 —— 五张词表的阈值行为、否定/反问降权、兴趣/相关性
3. 状态 —— 会话状态、成员上限、Bot 消息队列、历史队列
4. 七个阶段各自的判定 —— 防抖、阻塞、提及、智能唤醒、JEV、指令、沉默
5. 流水线短路顺序 —— 谁先跑、谁 `abort`、`abort` 之后谁不跑
6. 防抖时间窗 —— 用假时钟推进验证「窗口内合并 / 窗口外不合并」
7. 钩子与工具 —— 三个钩子 + 五个工具

加载方式：`plugin_test_support.load_plugin_module()`；注册表隔离。
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent.parent
for candidate in (str(HOST_DIR), str(HERE)):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

import plugin_api  # noqa: E402
import plugin_test_support as sup  # noqa: E402

wp = sup.load_plugin_module(HERE, alias="wakepro")


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


class HookCtx:
    def __init__(self, hook: str, payload: dict) -> None:
        self.hook = hook
        self.payload = payload

    def get(self, key, default=None):
        return self.payload.get(key, default)


def hook_call(instance, method: str, payload: dict):
    return plugin_api.run_sync(plugin_api.invoke(getattr(instance, method), HookCtx("", payload)))


def call(instance, method: str, args: dict | None = None):
    return plugin_api.run_sync(plugin_api.invoke(getattr(instance, method), args or {}))


class FakeClock:
    """可推进的假时钟（`time.monotonic` 的替身）。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.value = float(start)

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += float(seconds)


def payload(text: str, *, session: str = "qq:100", sender: str = "42", admin: bool = False) -> dict:
    body: dict = {"user_text": text}
    ident: dict = {}
    if session:
        ident["session_id"] = session
    if sender:
        ident["sender_id"] = sender
    if ident:
        body["ident"] = ident
    if admin:
        body["is_admin"] = True
    return body


class WakeCase(unittest.TestCase):
    """每个用例一个干净的插件实例（默认把会干扰的阶段关掉）。"""

    def setUp(self) -> None:
        self.clock = FakeClock()
        self._reg = plugin_api.Registry()
        self._reg_ctx = plugin_api.use_registry(self._reg)
        self._reg_ctx.__enter__()
        self.addCleanup(self._reg_ctx.__exit__, None, None, None)

    def make(self, **config) -> "wp.WakeProPlugin":
        merged = {
            "clock": self.clock,
            "log_debug": False,
            "debounce": {"listen_seconds": 0},
            "wake": {"prob": 0},
        }
        for key, value in config.items():
            if isinstance(value, dict) and isinstance(merged.get(key), dict):
                merged[key] = {**merged[key], **value}
            else:
                merged[key] = value
        return wp.WakeProPlugin(merged)

    def ctx(self, inst, text: str, **kwargs) -> "wp.Ctx":
        return inst.build_ctx(payload(text, **kwargs))


# ---------------------------------------------------------------------------
# 1. 文本工具
# ---------------------------------------------------------------------------


class TextToolTest(unittest.TestCase):
    def test_command_name_halfwidth(self):
        self.assertEqual(wp.command_name("/抽卡"), "抽卡")
        self.assertEqual(wp.command_name("!签到"), "签到")
        self.assertEqual(wp.command_name("#help"), "help")

    def test_command_name_fullwidth(self):
        self.assertEqual(wp.command_name("／抽卡"), "抽卡")
        self.assertEqual(wp.command_name("！签到"), "签到")
        self.assertEqual(wp.command_name("＃help"), "help")

    def test_command_name_bare_prefix_is_not_command(self):
        for raw in ("/", "!", "  /  ", ""):
            with self.subTest(raw=raw):
                self.assertEqual(wp.command_name(raw), "")

    def test_command_name_plain_text(self):
        self.assertEqual(wp.command_name("今天天气不错"), "")
        self.assertEqual(wp.command_name(""), "")

    def test_starts_with_prefix(self):
        self.assertTrue(wp.starts_with_prefix("!聊天 你好"))
        self.assertFalse(wp.starts_with_prefix("!  "))
        self.assertFalse(wp.starts_with_prefix("你好"))

    def test_is_qqbot_ranges(self):
        for uid in ("2854196301", "2854216399", "3889000001", "4010000000", "66600000"):
            with self.subTest(uid=uid):
                self.assertTrue(wp.is_qqbot(uid))
        for uid in ("2854196300", "2854216400", "12345", "openid-abc", "", None):
            with self.subTest(uid=uid):
                self.assertFalse(wp.is_qqbot(uid))

    def test_normalize_text(self):
        self.assertEqual(wp.normalize_text("你好，世界！"), "你好世界")
        self.assertEqual(wp.normalize_text("ABC!!!"), "abc")
        self.assertEqual(wp.normalize_text(""), "")


# ---------------------------------------------------------------------------
# 2. 语义打分
# ---------------------------------------------------------------------------


class SentimentTest(unittest.TestCase):
    def test_shut_strong(self):
        self.assertGreater(wp.sentiment_shut("闭嘴"), 0.9)
        self.assertLess(wp.sentiment_shut("今天天气不错"), 0.1)

    def test_shut_weak_below_strong(self):
        self.assertGreater(wp.sentiment_shut("闭嘴"), wp.sentiment_shut("好吵"))

    def test_insult(self):
        self.assertGreater(wp.sentiment_insult("你个傻逼"), 0.9)
        self.assertLess(wp.sentiment_insult("你好"), 0.1)

    def test_insult_negation_damped(self):
        """否定词把权重压到 0.3 / 强度压到 0.5 —— 明显低于原句。"""

        plain = wp.sentiment_insult("傻逼")
        negated = wp.sentiment_insult("不傻逼")
        self.assertLess(negated, plain)

    def test_bored(self):
        self.assertGreater(wp.sentiment_bored("好无聊啊"), 0.6)
        self.assertLess(wp.sentiment_bored("我们讨论算法"), 0.2)

    def test_ask(self):
        self.assertGreater(wp.sentiment_ask("请问这个怎么解决"), 0.9)
        self.assertLess(wp.sentiment_ask("好的"), 0.2)

    def test_ai(self):
        self.assertGreater(wp.sentiment_is_ai("作为一个ai助手"), 0.9)
        self.assertLess(wp.sentiment_is_ai("吃了吗"), 0.1)

    def test_empty_text_scores_zero(self):
        for fn in (wp.sentiment_shut, wp.sentiment_insult, wp.sentiment_bored,
                   wp.sentiment_ask, wp.sentiment_is_ai):
            with self.subTest(fn=fn.__name__):
                self.assertEqual(fn(""), 0.0)

    def test_score_capped(self):
        self.assertLessEqual(wp.sentiment_shut("闭嘴闭嘴闭嘴闭嘴"), 0.99)

    def test_longer_keyword_wins(self):
        """「无聊死了」不该被「无聊」先吃掉。"""

        hits = wp.find_word_hits("无聊死了", wp.BORED_WORDS)
        self.assertEqual(hits[0][0], "无聊死了")


class InterestTest(unittest.TestCase):
    def test_hit(self):
        interest = wp.Interest([["变量", "函数", "循环"]])
        self.assertGreater(interest.calc_interest("这个变量怎么写"), 0.2)
        self.assertEqual(interest.calc_interest("嗯"), 0.0)

    def test_noise(self):
        interest = wp.Interest([["变量"]])
        for raw in ("", "嗯", "啊", "哈哈", "!!!", "  "):
            with self.subTest(raw=raw):
                self.assertEqual(interest.calc_interest(raw), 0.0)

    def test_keyword_weight_by_length(self):
        self.assertEqual(wp.Interest.keyword_weight("a"), 0.8)
        self.assertEqual(wp.Interest.keyword_weight("ab"), 1.2)
        self.assertEqual(wp.Interest.keyword_weight("abc"), 1.5)
        self.assertEqual(wp.Interest.keyword_weight("abcd"), 1.8)

    def test_position_weight_favors_leading(self):
        interest = wp.Interest([["变量"]])
        leading = interest.match_strength("变量", "变量怎么写")
        trailing = interest.match_strength("变量", "这个问题关于变量")
        self.assertGreater(leading, trailing)

    def test_partial_hit(self):
        interest = wp.Interest([["算法"]])
        self.assertLess(interest.match_strength("算法", "算了一下"), 0.4)
        self.assertGreater(interest.match_strength("算法", "算了一下"), 0.0)


class SimilarityTest(unittest.TestCase):
    def test_identical_scores_high(self):
        sim = wp.Similarity()
        value = sim.similarity("s1", "今天天气真不错啊", ["今天天气真不错啊"])
        self.assertGreater(value, 0.9)

    def test_unrelated_scores_low(self):
        sim = wp.Similarity()
        value = sim.similarity("s1", "数据库索引优化", ["今天吃了火锅"])
        self.assertLess(value, 0.3)

    def test_scope_isolation(self):
        sim = wp.Similarity()
        sim.similarity("a", "今天天气真不错啊", ["今天天气真不错啊"])
        # 换个 scope：IDF 表互不影响
        value = sim.similarity("b", "数据库索引优化", ["今天吃了火锅"])
        self.assertLess(value, 0.3)

    def test_noise(self):
        for raw in ("", "!!!", "123。。。", "[CQ:reply,id=1]"):
            with self.subTest(raw=raw):
                self.assertTrue(wp.Similarity.is_noise(raw))
        self.assertFalse(wp.Similarity.is_noise("正常一句话"))

    def test_template_messages_filtered(self):
        """太短（template 阈值以下）的 Bot 消息不该当参照物。"""

        sim = wp.Similarity(bot_template_threshold=2)
        self.assertEqual(sim.preprocess_bot_msgs(["嗯", ""]), [])

    def test_empty_user_text(self):
        sim = wp.Similarity()
        self.assertEqual(sim.similarity("s", "", ["随便"]), 0.0)


# ---------------------------------------------------------------------------
# 3. 状态
# ---------------------------------------------------------------------------


class StateTest(unittest.TestCase):
    def test_member_created_lazily(self):
        state = wp.SessionState(session_id="s")
        member_a = state.member("a")
        member_b = state.member("a")
        self.assertIs(member_a, member_b)
        self.assertEqual(member_a.uid, "a")

    def test_member_limit_evicts_oldest(self):
        state = wp.SessionState(session_id="s")
        for index in range(wp.SessionState.MEMBER_LIMIT):
            state.member(f"u{index}")
        self.assertEqual(len(state.members), wp.SessionState.MEMBER_LIMIT)
        state.member("new")
        self.assertEqual(len(state.members), wp.SessionState.MEMBER_LIMIT)
        self.assertNotIn("u0", state.members)
        self.assertIn("new", state.members)

    def test_bot_msg_queue_capped(self):
        state = wp.SessionState(session_id="s")
        for index in range(10):
            state.push_bot_msg(f"m{index}")
        self.assertEqual(len(state.bot_msgs), wp.SessionState.BOT_MSG_LIMIT)
        self.assertEqual(state.bot_msgs[-1], "m9")

    def test_history_queue_capped(self):
        state = wp.SessionState(session_id="s")
        for index in range(50):
            state.push_history({"message_id": str(index)})
        self.assertEqual(len(state.history), wp.SessionState.HISTORY_LIMIT)
        self.assertEqual(state.history[-1]["message_id"], "49")

    def test_session_state_created_on_demand(self):
        inst = WakeProPluginFactory().build()
        self.assertIsNone(inst.session_state(""))
        state = inst.session_state("qq:1")
        self.assertIsNotNone(state)
        self.assertIs(state, inst.session_state("qq:1"))

    def test_reset_clears_everything(self):
        inst = WakeProPluginFactory().build()
        inst.session_state("qq:1").member("u")
        inst._stats["turns"] = 3
        inst.reset()
        self.assertEqual(inst._sessions, {})
        self.assertEqual(inst._stats["turns"], 0)


class WakeProPluginFactory:
    def build(self, **config):
        merged = {"clock": FakeClock(), "log_debug": False, "debounce": {"listen_seconds": 0}}
        merged.update(config)
        return wp.WakeProPlugin(merged)


# ---------------------------------------------------------------------------
# 4. 阶段判定
# ---------------------------------------------------------------------------


class DebounceStepTest(WakeCase):
    def test_disabled_when_window_zero(self):
        inst = self.make()  # listen_seconds=0
        ctx = self.ctx(inst, "第一句")
        self.assertIsNone(inst.step_debounce(ctx).wake)

    def test_no_sender_skips(self):
        inst = self.make(debounce={"listen_seconds": 5})
        ctx = inst.build_ctx({"user_text": "hi"})
        self.assertIsNone(inst.step_debounce(ctx).wake)

    def test_merge_within_window(self):
        inst = self.make(debounce={"listen_seconds": 5})
        first = self.ctx(inst, "第一句")
        inst._activate_window(first)

        self.clock.advance(1.0)
        second = self.ctx(inst, "第二句")
        result = inst.step_debounce(second)
        self.assertTrue(result.wake)
        self.assertTrue(second.debounce_follow_up)
        self.assertEqual(second.text, "第一句\n第二句")
        self.assertEqual(second.debounce_merged_count, 2)

    def test_no_merge_outside_window(self):
        inst = self.make(debounce={"listen_seconds": 5})
        first = self.ctx(inst, "第一句")
        inst._activate_window(first)

        self.clock.advance(6.0)
        second = self.ctx(inst, "第二句")
        result = inst.step_debounce(second)
        self.assertIsNone(result.wake)
        self.assertFalse(second.debounce_follow_up)
        self.assertEqual(second.text, "第二句")

    def test_merge_count_limit(self):
        inst = self.make(debounce={"listen_seconds": 5, "max_merge_count": 2})
        first = self.ctx(inst, "a")
        inst._activate_window(first)

        self.clock.advance(0.5)
        second = self.ctx(inst, "b")
        result = inst.step_debounce(second)
        self.assertTrue(result.wake)
        self.assertIn("达上限", result.msg)
        # 达上限后不该再挂新窗口
        key = inst.pending_key(second.session_id, second.sender_id)
        self.assertNotIn(key, inst._pending)

    def test_ctrl_recomputes_command(self):
        inst = self.make(debounce={"listen_seconds": 5})
        first = self.ctx(inst, "普通")
        inst._activate_window(first)
        self.clock.advance(0.5)
        second = self.ctx(inst, "/抽卡")
        result = inst.step_debounce(second)
        self.assertTrue(result.wake)
        self.assertEqual(second.cmd, "")

    def test_message_type_filter(self):
        """`message_types` 不含 normal 时，普通消息不挂窗口。"""

        inst = self.make(debounce={"listen_seconds": 5, "message_types": ["at"]})
        first = self.ctx(inst, "普通消息")
        inst._activate_window(first)
        key = inst.pending_key(first.session_id, first.sender_id)
        self.assertNotIn(key, inst._pending)


class BlockStepTest(WakeCase):
    def test_wake_cd(self):
        inst = self.make(block={"wake_cd": 2.0})
        ctx = self.ctx(inst, "你好")
        ctx.member.last_wake = self.clock.value
        result = inst.step_block(ctx)
        self.assertFalse(result.wake)
        self.assertTrue(result.abort)
        self.assertIn("冷却", result.msg)

    def test_wake_cd_expired(self):
        inst = self.make(block={"wake_cd": 2.0})
        ctx = self.ctx(inst, "你好")
        ctx.member.last_wake = self.clock.value - 5
        self.assertIsNone(inst.step_block(ctx).wake)

    def test_wake_cd_bypassed_by_debounce(self):
        inst = self.make(block={"wake_cd": 2.0})
        ctx = self.ctx(inst, "你好")
        ctx.member.last_wake = self.clock.value
        ctx.debounce_follow_up = True
        self.assertIsNone(inst.step_block(ctx).wake)

    def test_qqbot_filtered(self):
        inst = self.make()
        ctx = self.ctx(inst, "你好", sender="2854196301")
        result = inst.step_block(ctx)
        self.assertFalse(result.wake)
        self.assertIn("机器人", result.msg)

    def test_qqbot_filter_can_be_disabled(self):
        inst = self.make(block={"block_qqbot": False})
        ctx = self.ctx(inst, "你好", sender="2854196301")
        self.assertIsNone(inst.step_block(ctx).wake)

    def test_reread_blocked(self):
        inst = self.make()
        ctx = self.ctx(inst, "你好呀")
        ctx.state.push_bot_msg("你好呀！")
        result = inst.step_block(ctx)
        self.assertFalse(result.wake)
        self.assertIn("复读", result.msg)

    def test_reread_different_text_passes(self):
        inst = self.make()
        ctx = self.ctx(inst, "另一个人说话")
        ctx.state.push_bot_msg("你好呀")
        self.assertIsNone(inst.step_block(ctx).wake)

    def test_keywords(self):
        inst = self.make(block={"keywords": ["广告", "刷单"]})
        ctx = self.ctx(inst, "这是广告贴")
        result = inst.step_block(ctx)
        self.assertFalse(result.wake)
        self.assertIn("违禁词", result.msg)

    def test_no_text_passes(self):
        inst = self.make(block={"keywords": ["广告"]})
        ctx = self.ctx(inst, "")
        self.assertIsNone(inst.step_block(ctx).wake)


class MentionStepTest(WakeCase):
    def test_at_bot(self):
        inst = self.make(bot_id="999")
        ctx = self.ctx(inst, "@999 帮我看看")
        result = inst.step_mention(ctx)
        self.assertTrue(result.wake)
        self.assertTrue(result.prolong)
        self.assertIn("提及", result.msg)

    def test_at_wake_word(self):
        inst = self.make(mention={"names": ["小助手"]})
        ctx = self.ctx(inst, "@小助手 在吗")
        self.assertTrue(inst.step_mention(ctx).wake)

    def test_at_other_is_not_wake(self):
        """文本里 @ 了别人 —— payload 没有组件，判不出「是不是我」，只能放行。"""

        inst = self.make(bot_id="999")
        ctx = self.ctx(inst, "@888 你好")
        self.assertIsNone(inst.step_mention(ctx).wake)

    def test_common_wake_word(self):
        inst = self.make(mention={"names": ["小助手"]})
        ctx = self.ctx(inst, "小助手在吗")
        result = inst.step_mention(ctx)
        self.assertTrue(result.wake)
        self.assertIn("通用唤醒词", result.msg)

    def test_admin_wake_word(self):
        inst = self.make(mention={"admin_names": ["宝贝"]})
        ctx = self.ctx(inst, "宝贝你好", admin=True)
        self.assertTrue(inst.step_mention(ctx).wake)
        # 非管理员不认
        ctx2 = self.ctx(inst, "宝贝你好", admin=False)
        self.assertIsNone(inst.step_mention(ctx2).wake)

    def test_command_skips_mention(self):
        inst = self.make(mention={"names": ["小助手"]})
        ctx = self.ctx(inst, "/小助手")  # 前缀开头 -> 是命令
        result = inst.step_mention(ctx)
        self.assertIsNone(result.wake)
        self.assertIn("指令", result.msg)

    def test_debounce_follow_up_skips(self):
        inst = self.make(mention={"names": ["小助手"]})
        ctx = self.ctx(inst, "小助手在吗")
        ctx.debounce_follow_up = True
        result = inst.step_mention(ctx)
        self.assertIsNone(result.wake)
        self.assertIn("防抖", result.msg)


class WakeStepTest(WakeCase):
    def test_shutup_blocks(self):
        inst = self.make()
        ctx = self.ctx(inst, "你好")
        ctx.state.shutup_until = self.clock.value + 100
        result = inst.step_wake(ctx)
        self.assertFalse(result.wake)
        self.assertIn("会话", result.msg)

    def test_member_silence_blocks(self):
        inst = self.make()
        ctx = self.ctx(inst, "你好")
        ctx.member.silence_until = self.clock.value + 100
        result = inst.step_wake(ctx)
        self.assertFalse(result.wake)
        self.assertIn("用户", result.msg)

    def test_command_skipped(self):
        inst = self.make()
        ctx = self.ctx(inst, "/抽卡")
        result = inst.step_wake(ctx)
        self.assertIsNone(result.wake)
        self.assertIn("指令", result.msg)

    def test_prolong(self):
        inst = self.make(wake={"prolong": 10})
        ctx = self.ctx(inst, "随便说点什么")
        ctx.member.can_prolong = True
        ctx.member.last_reply = self.clock.value - 2
        result = inst.step_wake(ctx)
        self.assertTrue(result.wake)
        self.assertIn("延长", result.msg)

    def test_prolong_expired(self):
        inst = self.make(wake={"prolong": 10})
        ctx = self.ctx(inst, "随便说点什么")
        ctx.member.can_prolong = True
        ctx.member.last_reply = self.clock.value - 100
        self.assertIsNone(inst.step_wake(ctx).wake)

    def test_ask_signal(self):
        inst = self.make(wake={"ask": 0.8, "bored": 1, "interest": 1})
        ctx = self.ctx(inst, "请问这个怎么解决")
        result = inst.step_wake(ctx)
        self.assertTrue(result.wake)
        self.assertIn("答疑", result.msg)

    def test_bored_signal(self):
        inst = self.make(wake={"ask": 1, "bored": 0.5, "interest": 1})
        ctx = self.ctx(inst, "好无聊啊")
        result = inst.step_wake(ctx)
        self.assertTrue(result.wake)
        self.assertIn("无聊", result.msg)

    def test_interest_signal(self):
        inst = self.make(
            wake={
                "ask": 1,
                "bored": 1,
                "interest": 0.3,
                "interest_words_str": ["变量 函数"],
            }
        )
        ctx = self.ctx(inst, "变量怎么写")
        result = inst.step_wake(ctx)
        self.assertTrue(result.wake)
        self.assertIn("兴趣", result.msg)

    def test_similarity_signal(self):
        inst = self.make(wake={"similar": 0.3, "ask": 1, "bored": 1, "interest": 1})
        ctx = self.ctx(inst, "今天天气真不错啊")
        ctx.state.push_bot_msg("今天天气真不错啊")
        result = inst.step_wake(ctx)
        self.assertTrue(result.wake)
        self.assertIn("相关性", result.msg)

    def test_prob_signal(self):
        inst = self.make(wake={"prob": 1.0, "ask": 1, "bored": 1, "interest": 1})
        ctx = self.ctx(inst, "完全无关的一句话")
        result = inst.step_wake(ctx)
        self.assertTrue(result.wake)
        self.assertIn("概率", result.msg)

    def test_nothing_matched(self):
        inst = self.make(wake={"prob": 0, "ask": 1, "bored": 1, "interest": 1})
        ctx = self.ctx(inst, "随便说说")
        self.assertIsNone(inst.step_wake(ctx).wake)

    def test_order_prolong_before_similarity(self):
        """原实现里 prolong 在相关性之前 —— 两者都能命中时 prolong 先赢。"""

        inst = self.make(
            wake={"prolong": 10, "similar": 0.3, "ask": 1, "bored": 1, "interest": 1}
        )
        ctx = self.ctx(inst, "今天天气真不错啊")
        ctx.state.push_bot_msg("今天天气真不错啊")
        ctx.member.can_prolong = True
        ctx.member.last_reply = self.clock.value - 1
        result = inst.step_wake(ctx)
        self.assertIn("延长", result.msg)


class CommandStepTest(WakeCase):
    def test_block_builtin(self):
        inst = self.make(command={"block_builtin": True, "builtin_cmds": ["llm"]})
        ctx = self.ctx(inst, "/llm 你好")
        result = inst.step_command(ctx)
        self.assertFalse(result.wake)
        self.assertIn("已被禁用", result.msg)

    def test_builtin_wakes_by_default(self):
        """未被禁用的前缀指令走「前缀唤醒」—— 与原实现一致。"""

        inst = self.make()
        ctx = self.ctx(inst, "/llm 你好")
        result = inst.step_command(ctx)
        self.assertTrue(result.wake)
        self.assertIn("前缀", result.msg)

    def test_block_prefix_cmd(self):
        """「前缀指令」只认 `builtin_cmds` 清单里的名字（没有命令注册表）。"""

        inst = self.make(command={"block_prefix_cmd": True, "builtin_cmds": ["llm"]})
        ctx = self.ctx(inst, "!llm 你好")
        result = inst.step_command(ctx)
        self.assertFalse(result.wake)
        self.assertIn("前缀指令", result.msg)

    def test_prefix_cmd_unknown_name_wakes(self):
        inst = self.make(command={"block_prefix_cmd": True, "builtin_cmds": ["llm"]})
        ctx = self.ctx(inst, "!签到")
        result = inst.step_command(ctx)
        self.assertTrue(result.wake)
        self.assertIn("前缀", result.msg)

    def test_block_prefix_llm(self):
        inst = self.make(command={"block_prefix_llm": True})
        ctx = self.ctx(inst, "!聊天 你好啊")
        result = inst.step_command(ctx)
        self.assertFalse(result.wake)
        self.assertIn("LLM", result.msg)

    def test_prefix_wake(self):
        inst = self.make(command={"block_prefix_cmd": False, "block_prefix_llm": False})
        ctx = self.ctx(inst, "!签到")
        result = inst.step_command(ctx)
        self.assertTrue(result.wake)
        self.assertIn("前缀", result.msg)

    def test_no_prefix_passes(self):
        inst = self.make(command={"block_prefix_cmd": True, "block_prefix_llm": True})
        ctx = self.ctx(inst, "普通聊天")
        self.assertIsNone(inst.step_command(ctx).wake)

    def test_debounce_follow_up_skips(self):
        inst = self.make(command={"block_prefix_cmd": True})
        ctx = self.ctx(inst, "!签到")
        ctx.debounce_follow_up = True
        result = inst.step_command(ctx)
        self.assertIsNone(result.wake)
        self.assertIn("防抖", result.msg)


class SilenceStepTest(WakeCase):
    def test_only_after_wake(self):
        inst = self.make()
        ctx = self.ctx(inst, "闭嘴")
        ctx.awake = False
        self.assertIsNone(inst.step_silence(ctx).wake)
        self.assertEqual(ctx.state.shutup_until, 0.0)

    def test_shutup_triggered(self):
        inst = self.make(silence={"shutup": 0.6, "multiple": 100})
        ctx = self.ctx(inst, "闭嘴")
        ctx.awake = True
        result = inst.step_silence(ctx)
        self.assertTrue(result.abort)
        self.assertGreater(ctx.state.shutup_until, self.clock.value)
        self.assertIn("会话级", result.msg)

    def test_insult_triggered(self):
        inst = self.make(silence={"shutup": 1, "insult": 0.6, "multiple": 100})
        ctx = self.ctx(inst, "你个傻逼")
        ctx.awake = True
        result = inst.step_silence(ctx)
        self.assertTrue(result.abort)
        self.assertGreater(ctx.member.silence_until, self.clock.value)
        self.assertIn("用户级", result.msg)

    def test_ai_triggered(self):
        inst = self.make(silence={"shutup": 1, "insult": 1, "ai": 0.6, "multiple": 100})
        ctx = self.ctx(inst, "作为一个ai助手")
        ctx.awake = True
        result = inst.step_silence(ctx)
        self.assertTrue(result.abort)
        self.assertIn("人机级", result.msg)

    def test_nothing_triggered(self):
        inst = self.make()
        ctx = self.ctx(inst, "你好")
        ctx.awake = True
        self.assertFalse(inst.step_silence(ctx).abort)

    def test_seconds_scale_with_multiple(self):
        inst = self.make(silence={"shutup": 0.6, "multiple": 10})
        ctx = self.ctx(inst, "闭嘴")
        ctx.awake = True
        inst.step_silence(ctx)
        low = ctx.state.shutup_until - self.clock.value

        inst2 = self.make(silence={"shutup": 0.6, "multiple": 100})
        ctx2 = self.ctx(inst2, "闭嘴")
        ctx2.awake = True
        inst2.step_silence(ctx2)
        high = ctx2.state.shutup_until - self.clock.value
        self.assertGreater(high, low)


class JevStepTest(WakeCase):
    def test_skipped_when_not_configured(self):
        inst = self.make()
        ctx = self.ctx(inst, "普通消息")
        result = plugin_api.run_sync(inst.step_jev(ctx))
        self.assertIsNone(result.wake)

    def test_skipped_when_already_awake(self):
        inst = self.make(jev={"jev_api_key": "k", "jev_api_url": "http://x"})
        ctx = self.ctx(inst, "普通消息")
        ctx.awake = True
        result = plugin_api.run_sync(inst.step_jev(ctx))
        self.assertIsNone(result.wake)

    def test_threshold_hit(self):
        inst = self.make(jev={"jev_api_key": "k", "jev_api_url": "http://x", "jev_threshold": 0.5})
        inst.jev.judge_sync = lambda history, candidate, bot_id, names: 0.9
        ctx = self.ctx(inst, "普通消息")
        result = plugin_api.run_sync(inst.step_jev(ctx))
        self.assertTrue(result.wake)
        self.assertIn("JEV", result.msg)

    def test_threshold_miss(self):
        inst = self.make(jev={"jev_api_key": "k", "jev_api_url": "http://x", "jev_threshold": 0.9})
        inst.jev.judge_sync = lambda history, candidate, bot_id, names: 0.5
        ctx = self.ctx(inst, "普通消息")
        result = plugin_api.run_sync(inst.step_jev(ctx))
        self.assertIsNone(result.wake)

    def test_invalid_threshold_skips(self):
        inst = self.make(jev={"jev_api_key": "k", "jev_api_url": "http://x", "jev_threshold": 1.5})
        ctx = self.ctx(inst, "普通消息")
        result = plugin_api.run_sync(inst.step_jev(ctx))
        self.assertIsNone(result.wake)
        self.assertIn("非法", result.msg)

    def test_network_failure_skips(self):
        inst = self.make(jev={"jev_api_key": "k", "jev_api_url": "http://x"})
        inst.jev.judge_sync = lambda *a, **k: None
        ctx = self.ctx(inst, "普通消息")
        result = plugin_api.run_sync(inst.step_jev(ctx))
        self.assertIsNone(result.wake)


class JevClientTest(unittest.TestCase):
    def build(self, **overrides):
        config = {
            "jev_api_key": "key",
            "jev_api_url": "http://example.invalid/v1/systemone",
            "jev_model": "jev-latest",
            "jev_threshold": 0.7,
            "history_messages": 3,
        }
        config.update(overrides)
        return wp.JevClient(config)

    def test_configured(self):
        self.assertTrue(self.build().configured)
        self.assertFalse(self.build(jev_api_key="").configured)
        self.assertFalse(self.build(jev_api_url="").configured)

    def test_payload_shape(self):
        client = self.build()
        payload = client.build_payload(
            [{"message_id": "m1", "sender_id": "u1", "text": "hi", "is_bot": False, "bot_id": "b"}],
            {"message_id": "m2", "sender_id": "u2", "text": "yo", "is_bot": False, "bot_id": "b"},
            "b",
            ["名字"],
        )
        self.assertEqual(payload["model"], "jev-latest")
        self.assertEqual(payload["state"]["bot"]["id"], "b")
        self.assertEqual(payload["state"]["bot"]["names"], ["名字"])
        self.assertEqual(payload["questions"]["q0"]["type"], "noul")
        self.assertEqual(payload["questions"]["q0"]["instructions"]["target_message_id"], "m2")
        # bot_id / is_bot 不该进线上
        self.assertNotIn("bot_id", payload["state"]["candidates"][0])
        self.assertNotIn("is_bot", payload["state"]["history"][0])

    def test_bot_names_deduped(self):
        client = self.build()
        payload = client.build_payload([], {"message_id": "m"}, "b", ["a", "a", "b"])
        self.assertEqual(payload["state"]["bot"]["names"], ["a", "b"])

    def test_fits_budget(self):
        client = self.build()
        payload = client.build_payload([], {"message_id": "m", "text": "x"}, "b", [])
        self.assertTrue(client.fits(payload))

    def test_oversized_history_trimmed(self):
        """历史超预算时从最早的开始丢，直到装得下。**不发起任何网络请求**。"""

        client = self.build(history_messages=50)
        huge = [{"message_id": f"m{index}", "text": "字" * 5000} for index in range(50)]
        captured: list[dict] = []

        def fake_post(payload):
            captured.append(payload)
            return {"answers": {"q0": {"type": "noul", "noul": 0.5}}}

        client._post = fake_post
        value = client.judge_sync(huge, {"message_id": "target", "text": "x"}, "b", [])
        self.assertEqual(value, 0.5)
        self.assertTrue(captured)
        # 裁剪过的历史必须真的变短，且整包仍在预算内
        self.assertLess(len(captured[0]["state"]["history"]), len(huge))
        self.assertTrue(client.fits(captured[0]))

    def test_candidate_alone_exceeds_budget(self):
        client = self.build()
        client._post = lambda payload: {"answers": {"q0": {"type": "noul", "noul": 0.5}}}
        with self.assertRaises(ValueError):
            client.judge_sync([], {"message_id": "t", "text": "字" * 60000}, "b", [])

    def test_bad_response_shapes_rejected(self):
        client = self.build(jev_retries=0)
        bad_shapes = [
            {},
            {"answers": None},
            {"answers": {"q0": {"type": "wrong", "noul": 0.5}}},
            {"answers": {"q0": {"type": "noul", "noul": True}}},
            {"answers": {"q0": {"type": "noul", "noul": "0.5"}}},
            {"answers": {"q0": {"type": "noul", "noul": 1.5}}},
        ]
        for shape in bad_shapes:
            with self.subTest(shape=shape):
                client._post = lambda payload, _s=shape: _s
                self.assertIsNone(client.judge_sync([], {"message_id": "t", "text": "x"}, "b", []))

    def test_retries_then_gives_up(self):
        client = self.build(jev_retries=2)
        calls: list[int] = []

        def boom(payload):
            calls.append(1)
            raise RuntimeError("network down")

        client._post = boom
        self.assertIsNone(client.judge_sync([], {"message_id": "t", "text": "x"}, "b", []))
        self.assertEqual(len(calls), 3)  # 1 + retries


# ---------------------------------------------------------------------------
# 5. 流水线短路顺序
# ---------------------------------------------------------------------------


class PipelineTest(WakeCase):
    def test_order_is_fixed(self):
        self.assertEqual(
            wp.STEP_ORDER,
            ("debounce", "block", "mention", "wake", "jev", "command", "silence"),
        )

    def test_block_aborts_before_wake(self):
        inst = self.make(block={"wake_cd": 10.0})
        ctx = self.ctx(inst, "你好")
        ctx.member.last_wake = self.clock.value
        result = plugin_api.run_sync(inst.run_pipeline(ctx))
        self.assertFalse(result.wake)
        steps = [name for name, _detail in ctx.trace]
        self.assertIn("block", steps)
        self.assertNotIn("wake", steps)

    def test_mention_wake_continues(self):
        inst = self.make(mention={"names": ["小助手"]})
        ctx = self.ctx(inst, "小助手在吗")
        result = plugin_api.run_sync(inst.run_pipeline(ctx))
        self.assertTrue(result.wake)
        self.assertTrue(ctx.awake)
        steps = [name for name, _detail in ctx.trace]
        # mention 唤醒不该中断：后面的阶段还要跑（command 的阶段语义）
        self.assertIn("mention", steps)

    def test_disabled_step_is_skipped(self):
        inst = self.make(pipeline={"steps": ["mention"]}, mention={"names": ["小助手"]})
        ctx = self.ctx(inst, "小助手在吗")
        plugin_api.run_sync(inst.run_pipeline(ctx))
        steps = {name: detail for name, detail in ctx.trace}
        self.assertEqual(steps.get("block"), "未启用")
        self.assertIn("mention", steps)

    def test_step_whitelist_skips(self):
        inst = self.make(
            pipeline={
                "steps": ["block"],
                "whitelist": ["qq:100"],
                "whitelist_steps": ["block"],
            },
            block={"wake_cd": 10.0},
        )
        ctx = self.ctx(inst, "你好")
        ctx.member.last_wake = self.clock.value
        result = plugin_api.run_sync(inst.run_pipeline(ctx))
        self.assertNotEqual(result.wake, False)
        steps = {name: detail for name, detail in ctx.trace}
        self.assertIn("白名单", steps.get("block", ""))

    def test_step_blacklist_skips(self):
        inst = self.make(
            pipeline={
                "steps": ["mention"],
                "blacklist": ["qq:100"],
                "blacklist_steps": ["mention"],
            },
            mention={"names": ["小助手"]},
        )
        ctx = self.ctx(inst, "小助手在吗")
        result = plugin_api.run_sync(inst.run_pipeline(ctx))
        self.assertIsNone(result.wake)
        steps = {name: detail for name, detail in ctx.trace}
        self.assertIn("黑名单", steps.get("mention", ""))

    def test_awake_flag_recorded(self):
        inst = self.make(mention={"names": ["小助手"]})
        ctx = self.ctx(inst, "小助手在吗")
        plugin_api.run_sync(inst.run_pipeline(ctx))
        self.assertTrue(ctx.awake)
        self.assertGreater(ctx.member.last_wake, 0)

    def test_silence_after_wake(self):
        """沉默检测只在已唤醒时生效 —— 它排最后，正好用上前面阶段的结果。"""

        inst = self.make(
            mention={"names": ["小助手"]},
            silence={"shutup": 0.6, "multiple": 100},
        )
        ctx = self.ctx(inst, "小助手 闭嘴")
        result = plugin_api.run_sync(inst.run_pipeline(ctx))
        self.assertTrue(ctx.awake)
        self.assertGreater(ctx.state.shutup_until, self.clock.value)


# ---------------------------------------------------------------------------
# 6. 防抖时间窗（端到端）
# ---------------------------------------------------------------------------


class DebounceWindowTest(WakeCase):
    def test_full_window_flow(self):
        inst = self.make(debounce={"listen_seconds": 3}, mention={"names": ["小助手"]})

        first = hook_call(inst, "gate_turn", payload("小助手 帮我看看"))
        self.assertIsInstance(first, plugin_api.Continue)
        key = inst.pending_key("qq:100", "42")
        self.assertIn(key, inst._pending)

        # 窗口内：合并
        self.clock.advance(1.0)
        second = hook_call(inst, "gate_turn", payload("再补一句"))
        self.assertIsInstance(second, plugin_api.Modified)
        self.assertEqual(second.payload["user_text"], "小助手 帮我看看\n再补一句")

        # 窗口外：重新开窗，不合并
        self.clock.advance(10.0)
        third = hook_call(inst, "gate_turn", payload("新的一句"))
        self.assertIsInstance(third, plugin_api.Continue)

    def test_window_expires_silently(self):
        inst = self.make(debounce={"listen_seconds": 3}, mention={"names": ["小助手"]})
        hook_call(inst, "gate_turn", payload("小助手 帮我看看"))
        self.clock.advance(4.0)
        # 过期后 claim 返回 None 并清掉
        key = inst.pending_key("qq:100", "42")
        self.assertIsNone(inst._claim_pending(key, now=self.clock.value, window=3))
        self.assertNotIn(key, inst._pending)

    def test_different_users_isolated(self):
        inst = self.make(debounce={"listen_seconds": 3}, mention={"names": ["小助手"]})
        hook_call(inst, "gate_turn", payload("小助手 帮我看看", sender="1"))
        self.clock.advance(0.5)
        other = hook_call(inst, "gate_turn", payload("我也说一句", sender="2"))
        self.assertIsInstance(other, plugin_api.Continue)

    def test_different_sessions_isolated(self):
        inst = self.make(debounce={"listen_seconds": 3}, mention={"names": ["小助手"]})
        hook_call(inst, "gate_turn", payload("小助手 帮我看看", session="qq:1"))
        self.clock.advance(0.5)
        other = hook_call(inst, "gate_turn", payload("另一会话", session="qq:2"))
        self.assertIsInstance(other, plugin_api.Continue)

    def test_stats_counted(self):
        inst = self.make(debounce={"listen_seconds": 3}, mention={"names": ["小助手"]})
        hook_call(inst, "gate_turn", payload("小助手 帮我看看"))
        self.clock.advance(0.5)
        hook_call(inst, "gate_turn", payload("补充"))
        self.assertEqual(inst._stats["debounced"], 1)


# ---------------------------------------------------------------------------
# 7. 钩子与工具
# ---------------------------------------------------------------------------


class HookTest(WakeCase):
    def test_blocked_uses_silent(self):
        inst = self.make(block={"wake_cd": 10.0})
        # 先制造一次唤醒以置 last_wake
        ctx = self.ctx(inst, "你好")
        ctx.member.last_wake = self.clock.value
        inst._sessions[ctx.session_id] = ctx.state
        outcome = hook_call(inst, "gate_turn", payload("再来一句"))
        self.assertIsInstance(outcome, plugin_api.Blocked)
        self.assertTrue(outcome.to_json().get("silent"))

    def test_global_blacklist_blocks(self):
        inst = self.make(global_blacklist=["qq:100"])
        outcome = hook_call(inst, "gate_turn", payload("你好"))
        self.assertIsInstance(outcome, plugin_api.Blocked)
        self.assertTrue(outcome.to_json().get("silent"))

    def test_global_blacklist_by_sender(self):
        inst = self.make(global_blacklist=["42"])
        outcome = hook_call(inst, "gate_turn", payload("你好"))
        self.assertIsInstance(outcome, plugin_api.Blocked)

    def test_not_blacklisted_passes(self):
        inst = self.make(global_blacklist=["qq:999"])
        outcome = hook_call(inst, "gate_turn", payload("你好"))
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_llm_request_backs_up_blacklist(self):
        inst = self.make(global_blacklist=["qq:100"])
        outcome = hook_call(inst, "gate_request", {"user_text": "你好",
                                                   "ident": {"session_id": "qq:100"}})
        self.assertIsInstance(outcome, plugin_api.Blocked)

    def test_llm_request_passes(self):
        inst = self.make()
        outcome = hook_call(inst, "gate_request", {"user_text": "你好",
                                                   "ident": {"session_id": "qq:1"}})
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_response_records_bot_message(self):
        inst = self.make()
        hook_call(
            inst,
            "note_reply",
            {"text": "我说了一句话", "ident": {"session_id": "qq:1", "sender_id": "42"}},
        )
        state = inst._sessions["qq:1"]
        self.assertIn("我说了一句话", state.bot_msgs)
        self.assertGreater(state.members["42"].last_reply, 0)

    def test_response_without_session_ignored(self):
        inst = self.make()
        outcome = hook_call(inst, "note_reply", {"text": "x"})
        self.assertIsInstance(outcome, plugin_api.Continue)
        self.assertEqual(inst._sessions, {})

    def test_turn_end_records_reply_once(self):
        inst = self.make()
        hook_call(
            inst,
            "note_reply",
            {"text": "同一句", "ident": {"session_id": "qq:1", "sender_id": "42"}},
        )
        hook_call(
            inst,
            "note_turn_end",
            {"reply": "同一句", "spoken": True, "ident": {"session_id": "qq:1"}},
        )
        state = inst._sessions["qq:1"]
        self.assertEqual(state.bot_msgs.count("同一句"), 1)

    def test_turn_end_adds_missing_reply(self):
        inst = self.make()
        inst.session_state("qq:1")
        hook_call(
            inst,
            "note_turn_end",
            {"reply": "只在收尾出现", "ident": {"session_id": "qq:1"}},
        )
        self.assertIn("只在收尾出现", inst._sessions["qq:1"].bot_msgs)

    def test_stats(self):
        inst = self.make()
        hook_call(inst, "gate_turn", payload("你好"))
        hook_call(inst, "gate_turn", payload("你好", session="qq:200"))
        self.assertEqual(inst._stats["turns"], 2)


class ToolTest(WakeCase):
    def test_status_shape(self):
        inst = self.make()
        result = call(inst, "status")
        self.assertTrue(result["ok"])
        for key in ("steps", "debounce", "block", "mention", "wake", "jev",
                    "command", "silence", "stats", "silent_supported", "missing"):
            self.assertIn(key, result)
        self.assertFalse(result["silent_supported"])
        self.assertEqual(len(result["steps"]), len(wp.STEP_ORDER))

    def test_trace_is_pure_read(self):
        inst = self.make(mention={"names": ["小助手"]})
        before_sessions = dict(inst._sessions)
        result = call(inst, "trace", {"text": "小助手在吗", "session_id": "qq:1"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["decision"], "唤醒")
        self.assertIn("mention", [item["step"] for item in result["trace"]])
        # trace 不该留下副作用
        self.assertEqual(inst._pending, {})
        self.assertGreaterEqual(len(inst._sessions), len(before_sessions))

    def test_trace_discard(self):
        inst = self.make(global_blacklist=[])
        result = call(inst, "trace", {"text": "", "session_id": "qq:1"})
        self.assertFalse(result["ok"])

    def test_trace_blocked_decision(self):
        inst = self.make(block={"wake_cd": 10.0})
        # 手工把 last_wake 设到当前时刻，再 trace —— 唤醒 CD 内应判丢弃
        state = inst.session_state("qq:1")
        state.member("1").last_wake = self.clock.value
        result = call(inst, "trace", {"text": "第二句", "session_id": "qq:1", "sender_id": "1"})
        self.assertEqual(result["decision"], "丢弃")

    def test_trace_does_not_pollute_state(self):
        """试跑不能改动真实运行态：成员、沉默、Bot 消息、历史、防抖窗口。"""

        inst = self.make(
            mention={"names": ["小助手"]},
            silence={"shutup": 0.6, "multiple": 100},
        )
        state = inst.session_state("qq:1")
        state.member("1").last_wake = 123.0
        state.push_bot_msg("原有的一句")
        state.push_history({"message_id": "old"})
        before = (
            dict(state.member("1").__dict__),
            state.shutup_until,
            list(state.bot_msgs),
            list(state.history),
            dict(inst._pending),
        )

        call(inst, "trace", {"text": "小助手 闭嘴", "session_id": "qq:1", "sender_id": "1"})

        after = (
            dict(state.member("1").__dict__),
            state.shutup_until,
            list(state.bot_msgs),
            list(state.history),
            dict(inst._pending),
        )
        self.assertEqual(before, after)

    def test_session_show_and_reset(self):
        inst = self.make()
        inst.session_state("qq:1").member("42").silence_until = self.clock.value + 100
        shown = call(inst, "session", {"session_id": "qq:1"})
        self.assertTrue(shown["exists"])
        self.assertEqual(len(shown["members"]), 1)

        reset = call(inst, "session", {"action": "reset", "session_id": "qq:1"})
        self.assertTrue(reset["ok"])
        self.assertNotIn("qq:1", inst._sessions)

    def test_session_without_id(self):
        inst = self.make()
        result = call(inst, "session", {})
        self.assertFalse(result["ok"])

    def test_unsilence_session_and_user(self):
        inst = self.make()
        state = inst.session_state("qq:1")
        state.shutup_until = self.clock.value + 100
        state.member("42").silence_until = self.clock.value + 100

        out = call(inst, "unsilence", {"target": "session", "session_id": "qq:1"})
        self.assertTrue(out["ok"])
        self.assertEqual(state.shutup_until, 0.0)

        out = call(inst, "unsilence", {"target": "user", "session_id": "qq:1", "sender_id": "42"})
        self.assertTrue(out["ok"])
        self.assertEqual(state.members["42"].silence_until, 0.0)

    def test_unsilence_unknown_session(self):
        inst = self.make()
        result = call(inst, "unsilence", {"session_id": "qq:none"})
        self.assertFalse(result["ok"])

    def test_steps_list_and_toggle(self):
        inst = self.make()
        listed = call(inst, "steps")
        self.assertEqual(listed["order"], list(wp.STEP_ORDER))

        off = call(inst, "steps", {"step": "silence", "enabled": False})
        self.assertTrue(off["ok"])
        self.assertNotIn("silence", inst.enabled_steps)

        on = call(inst, "steps", {"step": "silence", "enabled": True})
        self.assertTrue(on["ok"])
        self.assertIn("silence", inst.enabled_steps)

    def test_steps_unknown(self):
        inst = self.make()
        self.assertFalse(call(inst, "steps", {"step": "nope", "enabled": True})["ok"])
        self.assertFalse(call(inst, "steps", {"step": "block", "enabled": "yes"})["ok"])


class ConfigTest(unittest.TestCase):
    def test_manifest_matches_source_defaults(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_bytes().decode("utf-8"))
        self.assertEqual(data["id"], wp.PLUGIN_ID)
        self.assertEqual(data["capabilities"], ["hooks", "tools"])
        config = data["config"]
        self.assertEqual(config["pipeline"]["steps"], [
            "debounce", "block", "mention", "wake", "jev", "command", "silence"
        ])
        self.assertEqual(config["debounce"]["listen_seconds"], 3.0)
        self.assertEqual(config["block"]["wake_cd"], 0.5)
        self.assertEqual(config["silence"]["multiple"], 500)
        self.assertEqual(config["jev"]["jev_model"], "jev-latest")

    def test_parse_step_list(self):
        self.assertEqual(
            wp.parse_step_list(["debounce(消息防抖)", " block ", "wake(JEV)"]),
            {"debounce", "block", "wake"},
        )
        self.assertEqual(wp.parse_step_list([]), set())
        self.assertEqual(wp.parse_step_list(None), set())

    def test_steps_default_to_all(self):
        inst = wp.WakeProPlugin({"pipeline": {"steps": []}, "debounce": {"listen_seconds": 0}})
        self.assertEqual(inst.enabled_steps, set(wp.ALL_STEPS))

    def test_unknown_step_dropped(self):
        inst = wp.WakeProPlugin({"pipeline": {"steps": ["mention", "乱写"]}})
        self.assertEqual(inst.enabled_steps, {"mention"})


class SilentOutcomeTest(unittest.TestCase):
    def test_serializes_flag(self):
        data = wp.SilentBlocked(reason="log only").to_json()
        self.assertTrue(data["silent"])
        self.assertEqual(data["reason"], "log only")
        self.assertIsInstance(wp.SilentBlocked(reason="x"), plugin_api.Blocked)

    def test_frame_encoding(self):
        import frames
        import frames_v3 as v3

        line = frames.encode_frame(
            v3.HookResult(request_id="r", outcome=wp.SilentBlocked(reason="x"))
        )
        payload = json.loads(line)
        self.assertTrue(payload["outcome"]["silent"])

    def test_non_silent_mode_emits_reason(self):
        inst = wp.WakeProPlugin(
            {"silent_block": False, "blocked_reply": "这句我不接", "debounce": {"listen_seconds": 0}}
        )
        outcome = inst._block_outcome("内部原因")
        self.assertFalse(outcome.to_json().get("silent"))
        self.assertEqual(outcome.reason, "这句我不接")


if __name__ == "__main__":
    unittest.main()
