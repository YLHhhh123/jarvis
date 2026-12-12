"""``context-pipeline`` 各阶段的单元测试。

# 怎么加载

``unittest discover -s plugins`` 把全部插件的测试放进同一个进程。本插件有 5 个
兄弟模块（``stages`` / ``history`` / ``worldbook`` / ``compress`` / ``runtime`` /
``stage_impl``），名字都是通用词，很可能与别的插件或测试撞上。

所以这里**只认 ``main.SIBLING_MODULES``** 里的那几个模块对象：它们就是插件运行时
用的同一份。自己去 ``import stages`` 会拿到另一个模块对象，``StageResult`` 的
类身份对不上，``isinstance`` 静默判假 —— 那类 bug 表现为「测试绿、线上不生效」，
必须从测试骨架这一层堵掉。

# 怎么造环境

每个用例一个临时目录 + 自己的 ``HistoryStore`` / ``PipelineEnv`` / ``StageRegistry``。
不碰真实 ``var/``，也不依赖 ``plugin.toml`` 的实际取值（配置显式传进去）。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent.parent
if str(HOST_DIR) not in sys.path:
    sys.path.insert(0, str(HOST_DIR))

import plugin_test_support  # noqa: E402

main = plugin_test_support.load_plugin_module(HERE, alias="context_pipeline_stages")

stages = main.stages_mod
history_mod = main.history_mod
worldbook_mod = main.worldbook_mod
compress_mod = main.compress_mod
runtime_mod = main.runtime_mod
impl = main.stage_impl_mod

StageResult = stages.StageResult
HistoryStore = history_mod.HistoryStore
PipelineEnv = runtime_mod.PipelineEnv
PipelineRequest = runtime_mod.PipelineRequest
resolve_scope = stages.resolve_scope
Lorebook = worldbook_mod.Lorebook


# ---------------------------------------------------------------------------
# 造现场的小工具
# ---------------------------------------------------------------------------


def make_env(tmpdir: Path, **overrides: Any) -> Any:
    """一个干净的环境：空历史、空世界书、确定性时钟与随机源。"""
    base: dict[str, Any] = {
        "gc_enabled": True,
        "gc_inject_count": 20,
        "gc_include_assistant": False,
        "gc_skip_if_builtin": True,
        "gc_note_degraded": True,
        "cgm_enabled": True,
        "cgm_user_inject_count": 10,
        "cgm_pair_inject_count": 6,
        "cgm_group_inject_count": 8,
        "cgm_max_total_inject": 30,
        "cgm_pair_window_seconds": 300,
        "wb_enabled": True,
        "wb_max_inject_count": 5,
        "wb_allow_same_priority": False,
        "perception_enabled": True,
        "perception_holiday": True,
        "perception_festival": True,
        "perception_solar_term": True,
        "perception_platform": True,
        "ap_enabled": True,
        "active_reply_prompt": "",
        "ap_force": False,
        "compress_enabled": True,
        "compress_gc_max_lines": 10,
        "compress_gc_max_chars": 1500,
        "compress_cgm_max_lines": 8,
        "compress_cgm_max_chars": 1200,
        "compress_sp_max_chars": 8000,
    }
    base.update(overrides)
    store = HistoryStore(tmpdir / "history", enabled=True)
    lorebook = Lorebook()
    env = PipelineEnv(
        config=base,
        history=store,
        lorebook=lorebook,
        sessions=worldbook_mod.SessionCache(),
        clock=lambda: 1_800_000_000.0,  # 2027-01-15 08:00 UTC
        rng=lambda: 0.0,  # 概率判定永远「命中」
    )
    return env


def make_request(
    scope_key: str,
    *,
    stage: str = "decide",
    messages: list[Any] | None = None,
    user_text: str = "",
    sender_id: str = "",
    group_id: str = "",
    session_id: str = "",
    platform: str = "qq",
    now: float = 1_800_000_000.0,
) -> Any:
    ident = {
        "sender_id": sender_id,
        "group_id": group_id,
        "session_id": session_id,
        "platform": platform,
    }
    ident = {k: v for k, v in ident.items() if v}
    scope = resolve_scope(ident)
    body = messages if messages is not None else [
        {"role": "system", "content": "你是助手"},
        {"role": "user", "content": user_text or "随便说说"},
    ]
    return PipelineRequest(
        messages=body,
        stage=stage,
        ident=ident,
        scope=scope,
        user_text=user_text or stages.user_text_of(body),
        now=now,
    )


def system_of(request: Any) -> str:
    return stages.system_text(request.messages)


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="cp-stage-")
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def env(self, **overrides: Any) -> Any:
        return make_env(self.tmp, **overrides)


# ---------------------------------------------------------------------------
# 1. group_context
# ---------------------------------------------------------------------------


class GroupContextStageTest(Base):
    def stage(self) -> Any:
        return impl.GroupContextStage()

    def test_injects_recent_records_into_system(self):
        env = self.env()
        request = make_request("group:789", user_text="现在呢", sender_id="43", group_id="789", session_id="qq:789")
        for text in ("今天开会", "明天放假"):
            env.history.append(key="group:789", role="user", text=text, sender_id="42")
        result = self.stage().apply(request, env)

        self.assertTrue(result.ok)
        self.assertFalse(result.skipped)
        body = system_of(request)
        self.assertIn(stages.GC_START_MARK, body)
        self.assertIn(stages.GC_END_MARK, body)
        self.assertIn("今天开会", body)
        self.assertIn("明天放假", body)
        self.assertGreater(result.injected_chars, 0)

    def test_consumptive_no_duplicate_on_second_call(self):
        """消费式：注入过的记录不再重复注入（原生环形缓冲的等价语义）。"""
        env = self.env()
        stage = self.stage()
        env.history.append(key="group:789", role="user", text="第一条", sender_id="42")

        first = make_request("group:789", user_text="A", group_id="789")
        self.assertFalse(stage.apply(first, env).skipped)
        self.assertIn("第一条", system_of(first))

        second = make_request("group:789", user_text="B", group_id="789")
        result = stage.apply(second, env)
        self.assertTrue(result.skipped)
        self.assertNotIn("第一条", system_of(second))

    def test_skips_assistant_by_default(self):
        env = self.env()
        env.history.append(key="group:789", role="assistant", text="机器人的话", nick="assistant")
        request = make_request("group:789", user_text="A", group_id="789")
        self.assertTrue(self.stage().apply(request, env).skipped)

    def test_include_assistant_when_configured(self):
        env = self.env(gc_include_assistant=True)
        env.history.append(key="group:789", role="assistant", text="机器人的话", nick="assistant")
        request = make_request("group:789", user_text="A", group_id="789")
        self.assertFalse(self.stage().apply(request, env).skipped)
        self.assertIn("机器人的话", system_of(request))

    def test_skips_when_builtin_group_icl_present(self):
        env = self.env()
        env.history.append(key="group:789", role="user", text="别人的话", sender_id="42")
        request = make_request(
            "group:789",
            group_id="789",
            messages=[
                {"role": "system", "content": "You are in a group chat. ..."},
                {"role": "user", "content": "现在呢"},
            ],
        )
        result = self.stage().apply(request, env)
        self.assertTrue(result.skipped)
        self.assertIn("group_icl", result.skipped)

    def test_excludes_current_user_text(self):
        """当前这句原话不该被当成「历史」再注入一遍。"""
        env = self.env()
        env.history.append(key="group:789", role="user", text="同一句话", sender_id="42")
        request = make_request("group:789", user_text="同一句话", group_id="789", sender_id="43")
        self.assertTrue(self.stage().apply(request, env).skipped)

    def test_respects_inject_count(self):
        env = self.env(gc_inject_count=2)
        for i in range(6):
            env.history.append(key="group:789", role="user", text=f"第{i}条", sender_id="42")
        request = make_request("group:789", user_text="现在", group_id="789")
        result = self.stage().apply(request, env)
        body = system_of(request)
        self.assertEqual(result.extra["count"], 2)
        self.assertIn("第5条", body)
        self.assertNotIn("第3条", body)

    def test_degraded_scope_is_annotated(self):
        """session 维度降级时，注入块必须写明「范围是会话，不是群」。"""
        env = self.env()
        env.history.append(key="session:qq:42", role="user", text="你好呀", sender_id="42")
        request = make_request("session:qq:42", user_text="在吗", session_id="qq:42")
        result = self.stage().apply(request, env)
        self.assertFalse(result.skipped)
        body = system_of(request)
        self.assertIn("不代表群内全部发言", body)
        self.assertEqual(result.extra["scope_kind"], "session")

    def test_none_scope_skips_with_reason(self):
        env = self.env()
        request = make_request("", user_text="在吗")
        result = self.stage().apply(request, env)
        self.assertTrue(result.skipped)
        self.assertIn("无法分桶", result.skipped)

    def test_disabled(self):
        env = self.env(gc_enabled=False)
        request = make_request("group:1", user_text="x", group_id="1")
        self.assertIn("gc_enabled", self.stage().apply(request, env).skipped)


# ---------------------------------------------------------------------------
# 2. cross_group_memory
# ---------------------------------------------------------------------------


class CrossGroupMemoryStageTest(Base):
    def stage(self) -> Any:
        return impl.CrossGroupMemoryStage()

    def test_injects_user_history_from_other_buckets(self):
        env = self.env()
        env.history.append(key="group:111", role="user", text="我在别的群说过这事", sender_id="42")
        env.history.append(key="group:789", role="user", text="本群的话", sender_id="42")
        request = make_request("group:789", user_text="继续", sender_id="42", group_id="789")
        result = self.stage().apply(request, env)

        self.assertFalse(result.skipped)
        body = system_of(request)
        self.assertIn(stages.CGM_START_MARK, body)
        self.assertIn(stages.CGM_END_MARK, body)
        self.assertIn("我在别的群说过这事", body)
        self.assertIn("群:111", body)

    def test_skips_without_sender_id(self):
        env = self.env()
        env.history.append(key="group:789", role="user", text="某人说的", sender_id="42")
        request = make_request("group:789", user_text="x", group_id="789", sender_id="")
        result = self.stage().apply(request, env)
        self.assertTrue(result.skipped)
        self.assertIn("sender_id", result.skipped)

    def test_pair_window_links_other_users(self):
        """时间窗内共现的人，其记录也会被带出来（原生 pair_recs 的等价物）。"""
        env = self.env(cgm_pair_window_seconds=300)
        env.history.append(key="group:789", role="user", text="甲说的话", sender_id="42", ts=1000.0)
        env.history.append(key="group:900", role="user", text="乙在别处说的", sender_id="77", ts=1050.0)
        env.history.append(key="group:900", role="user", text="甲也在那", sender_id="42", ts=1100.0)
        request = make_request("group:789", user_text="继续", sender_id="42", group_id="789", now=1200.0)
        result = self.stage().apply(request, env)
        body = system_of(request)
        self.assertIn("乙在别处说的", body)
        self.assertGreaterEqual(result.extra.get("pair_users", 0), 1)

    def test_outside_window_is_not_paired(self):
        """窗口外共处一室也不算互动 —— 判据是时间差，不是「在同一个桶里」。"""
        env = self.env(cgm_pair_window_seconds=60)
        env.history.append(key="group:789", role="user", text="甲说", sender_id="42", ts=1000.0)
        env.history.append(key="group:900", role="user", text="很久之后的乙", sender_id="77", ts=9999.0)
        env.history.append(key="group:900", role="user", text="甲的旧话", sender_id="42", ts=10000.0)
        request = make_request("group:789", user_text="继续", sender_id="42", group_id="789")
        result = self.stage().apply(request, env)
        # 甲在 group:900 的那条 ts=10000 与乙的 ts=9999 差 1 秒 → 仍在窗内。
        # 所以这里改成断言「跨桶但**不**在窗内的那个人不会被带出来」：
        # 把乙挪到 20000 秒之后，二者差 10000 秒 > 60。
        env2 = self.env(cgm_pair_window_seconds=60)
        env2.history.append(key="group:789", role="user", text="甲说", sender_id="42", ts=1000.0)
        env2.history.append(key="group:900", role="user", text="很远的乙", sender_id="77", ts=20000.0)
        env2.history.append(key="group:900", role="user", text="甲在那", sender_id="42", ts=10000.0)
        request2 = make_request("group:789", user_text="继续", sender_id="42", group_id="789")
        result2 = self.stage().apply(request2, env2)
        self.assertEqual(result2.extra.get("pair_users"), 0)
        self.assertNotIn("很远的乙", system_of(request2))
        self.assertGreaterEqual(result.extra.get("pair_users", 0), 1)

    def test_same_bucket_label_is_honest(self):
        """只有本会话记录时，标题不能吹成「跨群」。"""
        env = self.env()
        env.history.append(key="group:789", role="user", text="本群的话", sender_id="42")
        request = make_request("group:789", user_text="继续", sender_id="42", group_id="789")
        self.stage().apply(request, env)
        body = system_of(request)
        self.assertIn("同一会话内", body)
        self.assertNotIn("跨群 / 跨会话", body)

    def test_max_total_cap(self):
        env = self.env(cgm_max_total_inject=3, cgm_user_inject_count=10)
        for i in range(8):
            env.history.append(key="group:111", role="user", text=f"别处{i}", sender_id="42", ts=1000.0 + i)
        request = make_request("group:789", user_text="继续", sender_id="42", group_id="789")
        result = self.stage().apply(request, env)
        self.assertLessEqual(result.extra["count"], 3)


# ---------------------------------------------------------------------------
# 3. worldbook
# ---------------------------------------------------------------------------


class WorldbookStageTest(Base):
    def build(self, entries: list[dict[str, Any]]) -> Any:
        env = self.env()
        env.lorebook.register(entries)
        stage = impl.WorldbookStage(lorebook=env.lorebook, sessions=env.sessions)
        return env, stage

    def test_keyword_hit_injects_content(self):
        env, stage = self.build(
            [{"template": "resident", "name": "设定", "keywords": ["天气"], "content": "这个世界永远在下雨。"}]
        )
        request = make_request("group:789", user_text="今天天气如何", group_id="789")
        result = stage.apply(request, env)
        self.assertFalse(result.skipped, result.skipped)
        body = system_of(request)
        self.assertIn("## [设定]", body)
        self.assertIn("这个世界永远在下雨。", body)

    def test_no_keyword_hit_skips(self):
        env, stage = self.build(
            [{"template": "resident", "name": "设定", "keywords": ["天气"], "content": "下雨"}]
        )
        request = make_request("group:789", user_text="今天吃什么", group_id="789")
        self.assertTrue(stage.apply(request, env).skipped)

    def test_scope_group_mismatch_is_not_injected(self):
        """scope 里写群号时，别的群不该命中 —— 这也是 group_id 缺席时的实际表现。"""
        env, stage = self.build(
            [{"template": "group", "name": "本群", "scope": ["999"], "keywords": [".*"], "content": "仅群 999"}]
        )
        request = make_request("group:789", user_text="随便", group_id="789")
        self.assertTrue(stage.apply(request, env).skipped)

        ok_request = make_request("group:999", user_text="随便", group_id="999")
        self.assertFalse(stage.apply(ok_request, env).skipped)
        self.assertIn("仅群 999", system_of(ok_request))

    def test_scope_admin(self):
        env, stage = self.build(
            [{"template": "resident", "name": "管理", "scope": ["admin"], "keywords": [".*"], "content": "管理员须知"}]
        )
        plain = make_request("group:789", user_text="随便", group_id="789")
        self.assertTrue(stage.apply(plain, env).skipped)

        admin = make_request("group:789", user_text="随便", group_id="789")
        admin.scratch["is_admin"] = True
        self.assertFalse(stage.apply(admin, env).skipped)

    def test_duration_expiry_stops_injection(self):
        env, stage = self.build(
            [{"template": "common", "name": "短命", "keywords": [".*"], "content": "只活一次", "times": 1}]
        )
        request = make_request("group:789", user_text="第一次", group_id="789")
        self.assertFalse(stage.apply(request, env).skipped)

        again = make_request("group:789", user_text="第二次", group_id="789")
        self.assertTrue(stage.apply(again, env).skipped)

    def test_max_inject_count(self):
        env = self.env(wb_max_inject_count=1)
        env.lorebook.register([
            {"template": "resident", "name": "A", "keywords": [".*"], "content": "内容A", "priority": 10},
            {"template": "resident", "name": "B", "keywords": [".*"], "content": "内容B", "priority": 20},
        ])
        stage = impl.WorldbookStage(lorebook=env.lorebook, sessions=env.sessions)
        request = make_request("group:789", user_text="随便", group_id="789")
        stage.apply(request, env)
        body = system_of(request)
        self.assertIn("内容A", body)
        self.assertNotIn("内容B", body)

    def test_wildcards_rendered(self):
        env, stage = self.build(
            [{"template": "resident", "name": "称呼", "keywords": [".*"], "content": "你好 {user_id}"}]
        )
        request = make_request("group:789", user_text="hi", sender_id="42", group_id="789")
        stage.apply(request, env)
        self.assertIn("你好 42", system_of(request))

    def test_probability_zero_never_activates(self):
        env, stage = self.build(
            [{"template": "resident", "name": "零概率", "keywords": [".*"], "content": "不该出现", "probability": 0.0}]
        )
        request = make_request("group:789", user_text="hi", group_id="789")
        self.assertTrue(stage.apply(request, env).skipped)

    def test_missing_lorebook_reports_reason(self):
        env = self.env()
        stage = impl.WorldbookStage(lorebook=None, sessions=env.sessions)
        self.assertIn("世界书未加载", stage.missing())

    def test_degraded_scope_noted_in_detail(self):
        env, stage = self.build(
            [{"template": "resident", "name": "设定", "keywords": [".*"], "content": "下雨"}]
        )
        request = make_request("session:qq:42", user_text="天气", session_id="qq:42")
        result = stage.apply(request, env)
        self.assertFalse(result.skipped)
        self.assertIn("group_id 缺席", result.detail)


# ---------------------------------------------------------------------------
# 4. llm_perception
# ---------------------------------------------------------------------------


class LlmPerceptionStageTest(Base):
    """时间断言一律用**相对**判据。

    ``llm_perception`` 用 ``datetime.fromtimestamp`` —— 走本机时区。写死
    「某时刻 → 上午」在开发机上绿、在 UTC 的 CI 上红。所以这里按「先算出本机
    本地时间该是什么」，再去断言阶段产出的文本；顺带用同一路径验一遍时段映射。
    """

    def stage(self) -> Any:
        return impl.LlmPerceptionStage()

    @staticmethod
    def local(ts: float):
        from datetime import datetime

        return datetime.fromtimestamp(ts)

    def test_prefixes_last_user_message(self):
        env = self.env()
        request = make_request("group:789", user_text="现在几点", group_id="789")
        result = self.stage().apply(request, env)
        self.assertFalse(result.skipped)
        content = request.messages[-1]["content"]
        self.assertTrue(content.startswith("[发送时间:"))
        self.assertIn("现在几点", content)
        self.assertIn("平台: QQ", content)
        self.assertIn("群聊", content)

    def test_time_and_weekday_follow_local_clock(self):
        env = self.env()
        ts = 1_800_000_000.0
        moment = self.local(ts)
        request = make_request("group:789", user_text="hi", group_id="789", now=ts)
        self.stage().apply(request, env)
        text = request.messages[-1]["content"]
        self.assertIn(moment.strftime("%Y-%m-%d %H:%M:%S"), text)
        expected_weekday = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")[moment.weekday()]
        self.assertIn(expected_weekday, text)
        self.assertIn(impl._time_period(moment.hour), text)

    def test_weekend_detected(self):
        """找一个本机时间确实是周六的时刻，再断言。"""
        from datetime import datetime, timedelta

        ts = 1_800_000_000.0
        moment = self.local(ts)
        # 往前/后挪到最近的周六 12:00（本地时间）
        base = datetime(moment.year, moment.month, moment.day, 12, 0)
        for delta in range(7):
            candidate = base + timedelta(days=delta)
            if candidate.weekday() == 5:
                ts = candidate.timestamp()
                break
        env = self.env()
        request = make_request("group:789", user_text="hi", group_id="789", now=ts)
        self.stage().apply(request, env)
        text = request.messages[-1]["content"]
        self.assertIn("周六", text)
        self.assertIn("周末", text)
        self.assertIn("中午", text)

    def test_festival_and_solar_term(self):
        from datetime import datetime

        env = self.env()
        national_day = datetime(2027, 10, 1, 12, 0).timestamp()
        request = make_request("group:789", user_text="hi", group_id="789", now=national_day)
        self.stage().apply(request, env)
        self.assertIn("国庆节", request.messages[-1]["content"])

        winter_solstice = datetime(2027, 12, 22, 12, 0).timestamp()
        term_request = make_request("group:789", user_text="hi", group_id="789", now=winter_solstice)
        self.stage().apply(term_request, env)
        self.assertIn("冬至", term_request.messages[-1]["content"])

    def test_near_solar_term_wording(self):
        from datetime import datetime

        env = self.env()
        # 冬至前一天 → 「临近冬至」
        ts = datetime(2027, 12, 21, 12, 0).timestamp()
        request = make_request("group:789", user_text="hi", group_id="789", now=ts)
        self.stage().apply(request, env)
        self.assertIn("临近冬至", request.messages[-1]["content"])

    def test_each_time_period(self):
        """时段映射本身是纯函数，逐个值验。"""
        self.assertEqual(impl._time_period(7), "上午")
        self.assertEqual(impl._time_period(12), "中午")
        self.assertEqual(impl._time_period(15), "下午")
        self.assertEqual(impl._time_period(19), "晚上")
        self.assertEqual(impl._time_period(2), "深夜")
        self.assertEqual(impl._time_period(4), "深夜")

    def test_disabled(self):
        env = self.env(perception_enabled=False)
        request = make_request("group:789", user_text="hi", group_id="789")
        self.assertTrue(self.stage().apply(request, env).skipped)

    def test_each_toggle_hides_its_part(self):
        from datetime import datetime

        env = self.env(perception_festival=False, perception_solar_term=False, perception_platform=False)
        ts = datetime(2027, 10, 1, 12, 0).timestamp()
        request = make_request("group:789", user_text="hi", group_id="789", now=ts)
        self.stage().apply(request, env)
        text = request.messages[-1]["content"]
        self.assertNotIn("国庆节", text)
        self.assertNotIn("平台:", text)
        self.assertIn("发送时间:", text)
        self.assertIn("周五", text)

    def test_no_user_message_adds_one_without_touching_system(self):
        env = self.env()
        request = make_request(
            "group:789", user_text="", group_id="789",
            messages=[{"role": "system", "content": "只有 system"}],
        )
        result = self.stage().apply(request, env)
        self.assertTrue(result.ok)
        self.assertEqual(request.messages[0], {"role": "system", "content": "只有 system"})
        self.assertEqual(request.messages[-1]["role"], "user")
        self.assertTrue(request.messages[-1]["content"].startswith("[发送时间:"))


# ---------------------------------------------------------------------------
# 5. active_reply_prompt
# ---------------------------------------------------------------------------


class ActiveReplyPromptStageTest(Base):
    def stage(self, prompt: str, **kw: Any) -> Any:
        return impl.ActiveReplyPromptStage(), self.env(active_reply_prompt=prompt, **kw)

    def test_replaces_anchor_tail(self):
        stage, env = self.stage("【回答要短，别客套】")
        request = make_request(
            "group:789", group_id="789",
            messages=[
                {"role": "system", "content": "你是助手"},
                {"role": "user", "content": "群里刚聊到猫。\nplease react to it briefly"},
            ],
        )
        result = stage.apply(request, env)
        self.assertFalse(result.skipped)
        content = request.messages[-1]["content"]
        self.assertIn("【回答要短，别客套】", content)
        self.assertNotIn("please react to it", content)
        self.assertIn("群里刚聊到猫", content)

    def test_no_anchor_skips(self):
        stage, env = self.stage("【短】")
        request = make_request("group:789", group_id="789", user_text="普通提问")
        result = stage.apply(request, env)
        self.assertTrue(result.skipped)
        self.assertIn("锚点", result.skipped)

    def test_force_appends_without_anchor(self):
        stage, env = self.stage("【补充要求】", ap_force=True)
        request = make_request("group:789", group_id="789", user_text="普通提问")
        result = stage.apply(request, env)
        self.assertFalse(result.skipped)
        self.assertIn("【补充要求】", request.messages[-1]["content"])
        self.assertIn("普通提问", request.messages[-1]["content"])

    def test_empty_prompt_skips(self):
        stage, env = self.stage("   ")
        request = make_request("group:789", group_id="789", user_text="x")
        self.assertTrue(stage.apply(request, env).skipped)

    def test_disabled(self):
        stage, env = self.stage("【短】", ap_enabled=False)
        request = make_request("group:789", group_id="789", user_text="x")
        self.assertTrue(stage.apply(request, env).skipped)


# ---------------------------------------------------------------------------
# 6. prompt_compress
# ---------------------------------------------------------------------------


class PromptCompressStageTest(Base):
    def stage(self) -> Any:
        return impl.PromptCompressStage()

    def _fat_system(self, lines: int = 40, line_len: int = 60) -> str:
        body = "\n".join(f"[群友{i} 10:00:00]: " + "话" * line_len for i in range(lines))
        return "你是助手，这是人设。\n\n" + stages.GC_HEADER + body + stages.GC_FOOTER

    def test_reduces_chars_and_tokens(self):
        env = self.env()
        original = self._fat_system()
        request = make_request(
            "group:789", group_id="789",
            messages=[{"role": "system", "content": original}, {"role": "user", "content": "hi"}],
        )
        before = len(system_of(request))
        result = self.stage().apply(request, env)
        after = len(system_of(request))

        self.assertFalse(result.skipped)
        self.assertLess(after, before)
        self.assertGreater(result.extra["saved_chars"], 0)
        self.assertGreaterEqual(result.extra["saved_tokens"], 0)
        # 人设那段必须原样保留
        self.assertIn("你是助手，这是人设。", system_of(request))

    def test_keeps_newest_lines(self):
        env = self.env(compress_gc_max_lines=3, compress_gc_max_chars=0)
        body = "\n".join(f"第{i}条" for i in range(20))
        original = stages.GC_HEADER + body + stages.GC_FOOTER
        request = make_request(
            "group:789", group_id="789",
            messages=[{"role": "system", "content": original}, {"role": "user", "content": "hi"}],
        )
        self.stage().apply(request, env)
        text = system_of(request)
        self.assertIn("第19条", text)
        self.assertNotIn("第0条", text)
        self.assertIn("省略较早", text)

    def test_idempotent(self):
        env = self.env(compress_gc_max_lines=3, compress_gc_max_chars=0)
        body = "\n".join(f"第{i}条" for i in range(20))
        original = stages.GC_HEADER + body + stages.GC_FOOTER

        first = make_request("group:789", group_id="789", messages=[{"role": "system", "content": original}, {"role": "user", "content": "hi"}])
        self.stage().apply(first, env)
        once = system_of(first)

        second = make_request("group:789", group_id="789", messages=[{"role": "system", "content": once}, {"role": "user", "content": "hi"}])
        result = self.stage().apply(second, env)
        self.assertEqual(system_of(second), once)
        self.assertTrue(result.skipped)  # 没东西可压 = 幂等

    def test_total_cap(self):
        env = self.env(compress_gc_max_lines=0, compress_gc_max_chars=0, compress_sp_max_chars=200)
        original = "人设\n\n" + "很长的内容\n" * 100
        request = make_request("group:789", group_id="789", messages=[{"role": "system", "content": original}, {"role": "user", "content": "hi"}])
        self.stage().apply(request, env)
        self.assertLessEqual(len(system_of(request)), 260)
        self.assertIn("已从尾部截断", system_of(request))

    def test_no_system_skips(self):
        env = self.env()
        request = make_request(
            "group:789", group_id="789",
            messages=[{"role": "user", "content": "只有 user"}],
        )
        self.assertTrue(self.stage().apply(request, env).skipped)

    def test_disabled(self):
        env = self.env(compress_enabled=False)
        request = make_request("group:789", group_id="789", messages=[{"role": "system", "content": "x" * 9999}, {"role": "user", "content": "hi"}])
        self.assertTrue(self.stage().apply(request, env).skipped)

    def test_cross_group_block_also_compressed(self):
        env = self.env(compress_cgm_max_lines=2, compress_cgm_max_chars=0)
        body = "\n".join(f"记录{i}" for i in range(10))
        original = f"{stages.CGM_START_MARK}\n{body}\n{stages.CGM_END_MARK}"
        request = make_request("group:789", group_id="789", messages=[{"role": "system", "content": original}, {"role": "user", "content": "hi"}])
        self.stage().apply(request, env)
        self.assertIn("记录9", system_of(request))
        self.assertNotIn("记录0", system_of(request))


# ---------------------------------------------------------------------------
# 占位阶段
# ---------------------------------------------------------------------------


class PlaceholderStageTest(unittest.TestCase):
    def test_self_learning_is_placeholder(self):
        stage = impl.PlaceholderStage("self_learning")
        self.assertIn("本批不实现", stage.missing())
        self.assertIn("self_learning", stage.missing())


# ---------------------------------------------------------------------------
# 引擎层：世界书 cron / 模板 / 会话缓存
# ---------------------------------------------------------------------------


class CronTest(unittest.TestCase):
    def test_parse_and_match(self):
        from datetime import datetime

        self.assertTrue(worldbook_mod.cron_matches("0 9 * * *", datetime(2027, 1, 15, 9, 0)))
        self.assertFalse(worldbook_mod.cron_matches("0 9 * * *", datetime(2027, 1, 15, 9, 1)))

    def test_weekday_uses_crontab_numbering(self):
        from datetime import datetime

        # 2027-01-15 是周五 → crontab dow=5
        self.assertTrue(worldbook_mod.cron_matches("0 9 * * 5", datetime(2027, 1, 15, 9, 0)))
        self.assertFalse(worldbook_mod.cron_matches("0 9 * * 1", datetime(2027, 1, 15, 9, 0)))
        # 7 与 0 都是周日（2027-01-17）
        self.assertTrue(worldbook_mod.cron_matches("0 9 * * 7", datetime(2027, 1, 17, 9, 0)))
        self.assertTrue(worldbook_mod.cron_matches("0 9 * * 0", datetime(2027, 1, 17, 9, 0)))

    def test_steps_and_lists(self):
        from datetime import datetime

        for hour in (0, 6, 12, 18):
            self.assertTrue(worldbook_mod.cron_matches("0 */6 * * *", datetime(2027, 1, 15, hour, 0)))
        self.assertFalse(worldbook_mod.cron_matches("0 */6 * * *", datetime(2027, 1, 15, 7, 0)))
        self.assertTrue(worldbook_mod.cron_matches("0 0 1,15 * *", datetime(2027, 1, 15, 0, 0)))

    def test_invalid_cron_raises(self):
        for bad in ("0 9 * *", "60 9 * * *", "0 9 * * x", "a b c d e"):
            with self.subTest(bad=bad):
                with self.assertRaises(worldbook_mod.CronError):
                    worldbook_mod.parse_cron(bad)

    def test_window_open_inside_duration(self):
        """窗口内：``duration`` 覆盖到最近一次命中。

        用**本地时间**构造 now，因为 ``cron_window_open`` 走 ``fromtimestamp``。
        """
        from datetime import datetime, timedelta

        anchor = datetime(2027, 1, 15, 8, 30, 0)  # 本地 08:30，cron 是 08:00
        now = anchor.timestamp()
        hit, moment = worldbook_mod.cron_window_open("0 8 * * *", 3600, now)
        self.assertTrue(hit)
        self.assertLessEqual(moment, now)

    def test_window_closed_outside_duration(self):
        from datetime import datetime

        anchor = datetime(2027, 1, 15, 8, 30, 0)
        now = anchor.timestamp()
        hit, _ = worldbook_mod.cron_window_open("0 3 * * *", 60, now)
        self.assertFalse(hit)

    def test_window_forever_when_duration_zero(self):
        from datetime import datetime

        now = datetime(2027, 1, 15, 8, 30, 0).timestamp()
        hit, _ = worldbook_mod.cron_window_open("0 3 * * *", 0, now)
        self.assertTrue(hit)


class TemplateTest(unittest.TestCase):
    def test_defaults_per_template(self):
        self.assertEqual(worldbook_mod.Template.RESIDENT.defaults()["duration"], 0)
        self.assertEqual(worldbook_mod.Template.CHANCE.defaults()["probability"], 0.05)
        self.assertEqual(worldbook_mod.Template.SCHEDULE.defaults()["cron"], "0 0 * * *")
        self.assertEqual(worldbook_mod.Template.DEFAULT.defaults()["priority"], 50)

    def test_from_data_prefers_template_field(self):
        self.assertEqual(
            worldbook_mod.Template.from_data({"template": "resident", "__template_key": "common"}),
            worldbook_mod.Template.RESIDENT,
        )

    def test_unknown_template_raises(self):
        with self.assertRaises(ValueError):
            worldbook_mod.Template.from_data({"template": "nope"})


class SessionCacheTest(unittest.TestCase):
    def test_same_priority_overwrites_by_default(self):
        cache = worldbook_mod.SessionCache()
        a = worldbook_mod.LoreEntry(name="A", content="a", priority=10, duration=0, times=0)
        b = worldbook_mod.LoreEntry(name="B", content="b", priority=10, duration=0, times=0)
        merged = cache.attach("k", [a, b], now=1000.0)
        self.assertEqual([e.name for e in merged], ["B"])

    def test_allow_same_priority_keeps_both(self):
        cache = worldbook_mod.SessionCache(allow_same_priority=True)
        a = worldbook_mod.LoreEntry(name="A", content="a", priority=10, duration=0, times=0)
        b = worldbook_mod.LoreEntry(name="B", content="b", priority=10, duration=0, times=0)
        merged = cache.attach("k", [a, b], now=1000.0)
        self.assertEqual(sorted(e.name for e in merged), ["A", "B"])

    def test_expired_entries_dropped(self):
        cache = worldbook_mod.SessionCache()
        entry = worldbook_mod.LoreEntry(name="X", content="x", priority=10, duration=60, times=0)
        cache.attach("k", [entry], now=0.0)  # 1970 年激活 → 早过期
        self.assertEqual(cache.get_sorted_active("k"), [])


class WildcardTest(unittest.TestCase):
    def test_known_variables(self):
        resolver = worldbook_mod.WildcardResolver()
        from datetime import datetime

        ctx = worldbook_mod.WildcardContext(
            user_id="42", user_name="小明", now=datetime(2027, 1, 15, 9, 8, 7)
        )
        out = resolver.render("{user_id}/{user_name}/{user}/{time}", ctx)
        self.assertEqual(out, "42/小明/小明(42)/09:08:07")

    def test_unknown_variable_left_alone(self):
        resolver = worldbook_mod.WildcardResolver()
        out = resolver.render("你好 {nobody}", worldbook_mod.WildcardContext())
        self.assertEqual(out, "你好 {nobody}")


# ---------------------------------------------------------------------------
# HistoryStore
# ---------------------------------------------------------------------------


class HistoryStoreTest(Base):
    def test_append_and_read(self):
        store = HistoryStore(self.tmp / "h")
        store.append(key="group:1", role="user", text="一", sender_id="42")
        store.append(key="group:1", role="user", text="二", sender_id="42")
        records = store.recent("group:1")
        self.assertEqual([r.text for r in records], ["一", "二"])

    def test_empty_text_not_stored(self):
        store = HistoryStore(self.tmp / "h")
        self.assertIsNone(store.append(key="group:1", role="assistant", text="   "))
        self.assertEqual(store.recent("group:1"), [])

    def test_persist_and_reload(self):
        root = self.tmp / "h"
        store = HistoryStore(root)
        store.append(key="group:1", role="user", text="重启前", sender_id="42")
        store.append(key="group:1", role="assistant", text="重启前回复")
        reloaded = HistoryStore(root).load()
        texts = [r.text for r in reloaded.recent("group:1")]
        self.assertEqual(texts, ["重启前", "重启前回复"])

    def test_rid_does_not_collide_after_reload(self):
        root = self.tmp / "h"
        first = HistoryStore(root)
        first.append(key="group:1", role="user", text="A")
        reloaded = HistoryStore(root).load()
        record = reloaded.append(key="group:1", role="user", text="B")
        self.assertIsNotNone(record)
        rids = [r.rid for r in reloaded.recent("group:1")]
        self.assertEqual(len(set(rids)), len(rids))

    def test_after_rid_watermark(self):
        store = HistoryStore(self.tmp / "h")
        r1 = store.append(key="group:1", role="user", text="一")
        store.append(key="group:1", role="user", text="二")
        pendings = store.recent("group:1", after_rid=r1.rid)
        self.assertEqual([r.text for r in pendings], ["二"])

    def test_by_user_across_keys(self):
        store = HistoryStore(self.tmp / "h")
        store.append(key="group:1", role="user", text="群里说的", sender_id="42")
        store.append(key="group:2", role="user", text="另一个群", sender_id="42")
        store.append(key="group:2", role="user", text="别人", sender_id="77")
        self.assertEqual(len(store.by_user("42")), 2)

    def test_key_filename_is_unique_for_similar_keys(self):
        a = history_mod.key_filename("session:qq:1")
        b = history_mod.key_filename("session_qq_1")
        self.assertNotEqual(a, b)

    def test_corrupt_line_is_skipped(self):
        root = self.tmp / "h"
        root.mkdir(parents=True, exist_ok=True)
        name = history_mod.key_filename("group:1")
        corrupt = '{"broken": \n{"rid":"1-1","ts":1,"key":"group:1","role":"user","text":"好的"}\n'
        (root / name).write_bytes(corrupt.encode("utf-8"))
        store = HistoryStore(root).load()
        self.assertEqual([r.text for r in store.recent("group:1")], ["好的"])

    def test_disabled_does_not_write(self):
        store = HistoryStore(self.tmp / "h", enabled=False)
        store.append(key="group:1", role="user", text="只进内存")
        self.assertEqual(len(store.recent("group:1")), 1)
        self.assertFalse((self.tmp / "h").exists())


if __name__ == "__main__":
    unittest.main()
