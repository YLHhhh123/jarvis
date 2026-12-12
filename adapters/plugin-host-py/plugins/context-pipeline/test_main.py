"""``context-pipeline`` 编排器的测试。

三块：

1. **阶段表本身** —— 顺序、开关口径、占位阶段、spec 完整性；
2. **调度器** —— 顺序真的按 order 跑、关掉的阶段不跑、**一个阶段抛异常其余照跑
   且该阶段的半成品改动被回滚**；
3. **编排器插件** —— 三个钩子的协同（``on_turn_begin`` 记原话 →
   ``on_llm_request`` 注入 → ``on_turn_end`` 写历史），以及工具契约。

失败隔离那几条是这批里最要紧的：合并六个插件之后，任何一个阶段的 bug 都不该让
用户丢掉全部上下文，也不该留下半个注入块。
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

import plugin_api  # noqa: E402
import plugin_test_support  # noqa: E402

main = plugin_test_support.load_plugin_module(HERE, alias="context_pipeline_main")

stages = main.stages_mod
history_mod = main.history_mod
runtime_mod = main.runtime_mod
impl = main.stage_impl_mod

StageResult = stages.StageResult
StageRegistry = stages.StageRegistry
PipelineEnv = runtime_mod.PipelineEnv
execute = runtime_mod.execute
HistoryStore = history_mod.HistoryStore


class HookCtx:
    """测试用的钩子上下文，形状与 host.py 的 ``_HookContext`` 一致。"""

    def __init__(self, hook: str, payload: dict) -> None:
        self.hook = hook
        self.payload = payload

    def get(self, key, default=None):
        return self.payload.get(key, default)


#: 钩子名 → 插件里的方法名。宿主按钩子名调，方法名是插件的自由。
HOOK_METHODS = {
    "on_turn_begin": "remember_turn_text",
    "on_llm_request": "run_pipeline",
    "on_turn_end": "record_history",
}


def call(instance: Any, method: str, payload: dict) -> Any:
    """按**钩子名**调钩子（自动映射到插件的方法名）。"""
    attr = HOOK_METHODS.get(method, method)
    return plugin_api.run_sync(plugin_api.invoke(getattr(instance, attr), HookCtx(method, payload)))


# ---------------------------------------------------------------------------
# 阶段表
# ---------------------------------------------------------------------------


class StageTableTest(unittest.TestCase):
    def test_seven_specs_in_expected_order(self):
        keys = [s.key for s in stages.STAGE_SPECS]
        self.assertEqual(
            keys,
            [
                "group_context",
                "cross_group_memory",
                "self_learning",
                "worldbook",
                "llm_perception",
                "active_reply_prompt",
                "prompt_compress",
            ],
        )
        orders = [s.order for s in stages.STAGE_SPECS]
        self.assertEqual(orders, sorted(orders))

    def test_compress_is_last(self):
        """压缩必须在所有注入阶段之后 —— 原插件靠 priority=-1000 人工维持。"""
        compress = stages.STAGE_BY_KEY["prompt_compress"]
        for spec in stages.STAGE_SPECS:
            if spec.key == "prompt_compress":
                continue
            self.assertLess(spec.order, compress.order, spec.key)

    def test_self_learning_is_placeholder_off_by_default(self):
        spec = stages.STAGE_BY_KEY["self_learning"]
        self.assertTrue(spec.placeholder)
        self.assertFalse(spec.enabled_default)

    def test_implemented_keys_excludes_placeholder(self):
        self.assertNotIn("self_learning", stages.IMPLEMENTED_KEYS)
        self.assertEqual(len(stages.IMPLEMENTED_KEYS), 6)

    def test_source_plugin_names_match_decisions_doc(self):
        expected = {
            "group_context": "astrbot_plugin_group_context",
            "cross_group_memory": "astrbot_plugin_cross_group_memory",
            "self_learning": "astrbot_plugin_self_learning",
            "worldbook": "astrbot_plugin_worldbook",
            "llm_perception": "astrbot_plugin_LLMPerception",
            "active_reply_prompt": "astrbot_plugin_customized_active_reply_prompt",
            "prompt_compress": "astrbot_plugin_prompt_compress",
        }
        for key, plugin_name in expected.items():
            self.assertEqual(stages.STAGE_BY_KEY[key].source_plugin, plugin_name)

    def test_inject_stages_run_only_on_decide(self):
        for key in ("group_context", "cross_group_memory", "worldbook", "llm_perception", "active_reply_prompt"):
            self.assertEqual(stages.STAGE_BY_KEY[key].stages, ("decide",), key)

    def test_compress_runs_on_every_llm_stage(self):
        self.assertEqual(stages.STAGE_BY_KEY["prompt_compress"].stages, stages.LLM_STAGES)

    def test_stage_config_key_shape(self):
        self.assertEqual(stages.stage_config_key("worldbook"), "stage_worldbook")


class StageOverridesTest(unittest.TestCase):
    def test_defaults_when_nothing_configured(self):
        overrides = stages.resolve_stage_overrides({})
        self.assertTrue(overrides["group_context"])
        self.assertFalse(overrides["self_learning"])
        self.assertTrue(overrides["prompt_compress"])

    def test_flat_key(self):
        overrides = stages.resolve_stage_overrides({"stage_worldbook": False})
        self.assertFalse(overrides["worldbook"])

    def test_nested_key_is_still_read(self):
        """早期写法 ``[config.stages]`` 必须继续生效（线上两代配置并存）。"""
        overrides = stages.resolve_stage_overrides({"stages": {"group_context": False}})
        self.assertFalse(overrides["group_context"])

    def test_flat_wins_over_nested(self):
        overrides = stages.resolve_stage_overrides(
            {"stage_group_context": True, "stages": {"group_context": False}}
        )
        self.assertTrue(overrides["group_context"])

    def test_string_booleans(self):
        self.assertFalse(stages.resolve_stage_overrides({"stage_worldbook": "off"})["worldbook"])
        self.assertTrue(stages.resolve_stage_overrides({"stage_worldbook": "开"})["worldbook"])
        # 认不出来的值退回缺省，而不是静默成 False
        self.assertTrue(stages.resolve_stage_overrides({"stage_worldbook": "maybe"})["worldbook"])

    def test_unknown_keys_ignored(self):
        overrides = stages.resolve_stage_overrides({"stage_not_a_stage": False})
        self.assertEqual(set(overrides), set(stages.STAGE_BY_KEY))


# ---------------------------------------------------------------------------
# Scope（group_id 缺席的降级）
# ---------------------------------------------------------------------------


class ScopeTest(unittest.TestCase):
    def test_group_id_wins(self):
        scope = stages.resolve_scope({"group_id": "789", "session_id": "qq:789", "sender_id": "42"})
        self.assertEqual(scope.key, "group:789")
        self.assertEqual(scope.kind, "group")
        self.assertFalse(scope.degraded)

    def test_falls_back_to_session(self):
        scope = stages.resolve_scope({"session_id": "qq:42", "sender_id": "42"})
        self.assertEqual(scope.key, "session:qq:42")
        self.assertEqual(scope.kind, "session")
        self.assertTrue(scope.degraded)
        self.assertIn("group_id", scope.reason)

    def test_falls_back_to_sender(self):
        scope = stages.resolve_scope({"sender_id": "42"})
        self.assertEqual(scope.key, "user:42")
        self.assertEqual(scope.kind, "sender")
        self.assertTrue(scope.degraded)

    def test_all_empty_is_not_usable(self):
        for ident in (None, {}, {"group_id": ""}, {"group_id": None}, {"group_id": "   "}):
            with self.subTest(ident=ident):
                scope = stages.resolve_scope(ident)
                self.assertEqual(scope.kind, "none")
                self.assertFalse(scope.usable)

    def test_absent_key_differs_from_empty_string(self):
        """协议要求：键缺席 = 不知道；空串也是不知道。两者都不能被当成有效 id。"""
        self.assertFalse(stages.resolve_scope({"group_id": " "}).usable)
        self.assertFalse(stages.resolve_scope({}).usable)

    def test_numeric_id_is_accepted(self):
        scope = stages.resolve_scope({"group_id": 789})
        self.assertEqual(scope.key, "group:789")

    def test_bool_is_not_an_id(self):
        self.assertFalse(stages.resolve_scope({"group_id": True}).usable)


# ---------------------------------------------------------------------------
# 调度器：顺序 / 开关 / 失败隔离
# ---------------------------------------------------------------------------


class RecordingStage:
    """记下自己第几个被调用，可选抛异常或改 messages。"""

    def __init__(self, key: str, log: list[str], *, boom: bool = False, mutate: bool = False) -> None:
        self.key = key
        self._log = log
        self._boom = boom
        self._mutate = mutate

    def missing(self) -> str:
        return ""

    def apply(self, request: Any, env: Any) -> Any:
        self._log.append(self.key)
        if self._mutate:
            stages.append_system(request.messages, f"<{self.key}>")
        if self._boom:
            raise RuntimeError(f"{self.key} 炸了")
        return StageResult(detail=self.key, injected_chars=1)


class UnavailableStage(RecordingStage):
    def missing(self) -> str:
        return "故意不可用"


class DisabledBySkippedStage(RecordingStage):
    def apply(self, request: Any, env: Any) -> Any:
        self._log.append(self.key)
        stages.append_system(request.messages, "<半成品>")
        return StageResult(skipped="这次没内容可注入")


class EngineTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="cp-engine-")
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def env(self, **overrides: Any) -> Any:
        config = {"enabled": True, **overrides}
        return PipelineEnv(
            config=config,
            history=HistoryStore(self.tmp / "h"),
            clock=lambda: 1_800_000_000.0,
            rng=lambda: 0.0,
        )

    def payload(self, *, stage: str = "decide") -> dict[str, Any]:
        return {
            "stage": stage,
            "messages": [
                {"role": "system", "content": "你是助手"},
                {"role": "user", "content": "今天怎么样"},
            ],
            "ident": {"sender_id": "42", "session_id": "qq:42", "platform": "qq"},
        }

    def registry(self, log: list[str], **flags: bool) -> Any:
        registry = StageRegistry()
        for key in ("group_context", "cross_group_memory", "worldbook", "llm_perception"):
            registry.register(
                RecordingStage(
                    key,
                    log,
                    boom=bool(flags.get(f"{key}_boom")),
                    mutate=bool(flags.get(f"{key}_mutate")),
                )
            )
        return registry

    # -- 顺序 ------------------------------------------------------------

    def test_runs_in_order(self):
        log: list[str] = []
        env = self.env()
        registry = self.registry(log)
        overrides = {k: True for k in stages.STAGE_BY_KEY}
        outcome = execute(env, registry, self.payload(), overrides=overrides)
        ran = [s.key for s in outcome.states if s.ran]
        self.assertEqual(ran, ["group_context", "cross_group_memory", "worldbook", "llm_perception"])
        # states 本身也必须按 order 排（面板与日志读它）
        keys = [s.key for s in outcome.states]
        expected = [s.key for s in sorted(stages.STAGE_SPECS, key=lambda s: s.order)]
        self.assertEqual(keys, expected)

    def test_placeholder_never_runs(self):
        log: list[str] = []
        env = self.env()
        registry = self.registry(log)
        overrides = {k: True for k in stages.STAGE_BY_KEY}  # 连 self_learning 也打开
        outcome = execute(env, registry, self.payload(), overrides=overrides)
        self.assertIn("占位", outcome.skipped()["self_learning"])
        self.assertNotIn("self_learning", outcome.ran_keys())

    # -- 开关 ------------------------------------------------------------

    def test_disabled_stage_does_not_run(self):
        log: list[str] = []
        env = self.env()
        registry = self.registry(log)
        overrides = {k: True for k in stages.STAGE_BY_KEY}
        overrides["worldbook"] = False
        outcome = execute(env, registry, self.payload(), overrides=overrides)

        self.assertNotIn("worldbook", outcome.ran_keys())
        self.assertEqual(outcome.skipped()["worldbook"], "阶段开关关闭")
        self.assertNotIn("worldbook", log)

    def test_non_decide_stage_skips_injectors(self):
        log: list[str] = []
        env = self.env()
        registry = self.registry(log)
        overrides = {k: True for k in stages.STAGE_BY_KEY}
        outcome = execute(env, registry, self.payload(stage="summarize"), overrides=overrides)
        self.assertEqual(outcome.ran_keys(), [])
        self.assertIn("只在这些请求阶段跑", outcome.skipped()["group_context"])

    def test_unavailable_stage_skips_with_reason(self):
        env = self.env()
        registry = StageRegistry()
        registry.register(UnavailableStage("group_context", []))
        overrides = {k: False for k in stages.STAGE_BY_KEY}
        overrides["group_context"] = True
        outcome = execute(env, registry, self.payload(), overrides=overrides)
        self.assertEqual(outcome.skipped()["group_context"], "故意不可用")

    def test_unregistered_stage_skips(self):
        env = self.env()
        registry = StageRegistry()
        overrides = {k: False for k in stages.STAGE_BY_KEY}
        overrides["worldbook"] = True
        outcome = execute(env, registry, self.payload(), overrides=overrides)
        self.assertEqual(outcome.skipped()["worldbook"], "阶段实现未注册")

    # -- 失败隔离 --------------------------------------------------------

    def test_one_stage_raises_others_still_run(self):
        log: list[str] = []
        env = self.env()
        registry = self.registry(log, worldbook_boom=True)
        overrides = {k: True for k in stages.STAGE_BY_KEY}
        outcome = execute(env, registry, self.payload(), overrides=overrides)

        errors = outcome.errors()
        self.assertIn("worldbook", errors)
        self.assertIn("炸了", errors["worldbook"])
        # 其余阶段照跑，包括它后面的
        self.assertEqual(
            outcome.ran_keys(),
            ["group_context", "cross_group_memory", "llm_perception"],
        )
        self.assertEqual(log, ["group_context", "cross_group_memory", "worldbook", "llm_perception"])

    def test_raising_stage_partial_writes_are_rolled_back(self):
        """抛异常的阶段已经改到一半时，改动必须被回滚 —— 不留半个注入块。"""
        env = self.env()
        registry = StageRegistry()
        registry.register(RecordingStage("group_context", [], boom=True, mutate=True))
        overrides = {k: False for k in stages.STAGE_BY_KEY}
        overrides["group_context"] = True

        payload = self.payload()
        outcome = execute(env, registry, payload, overrides=overrides)

        self.assertIn("group_context", outcome.errors())
        self.assertFalse(any("<group_context>" in str(m.get("content")) for m in outcome.messages))
        self.assertFalse(outcome.changed)

    def test_rollback_does_not_undo_earlier_stages(self):
        """回滚只回滚出错的那个阶段，不碰别人已经写好的内容。"""
        env = self.env()
        registry = StageRegistry()
        registry.register(RecordingStage("group_context", [], mutate=True))
        registry.register(RecordingStage("worldbook", [], boom=True, mutate=True))
        overrides = {k: False for k in stages.STAGE_BY_KEY}
        overrides["group_context"] = True
        overrides["worldbook"] = True

        outcome = execute(env, registry, self.payload(), overrides=overrides)
        system = stages.system_text(outcome.messages)
        self.assertIn("<group_context>", system)
        self.assertNotIn("<worldbook>", system)
        self.assertTrue(outcome.changed)

    def test_skipped_result_also_rolls_back(self):
        """返回 skipped 的阶段若已经改了 messages，同样要回滚。"""
        env = self.env()
        registry = StageRegistry()
        registry.register(DisabledBySkippedStage("group_context", []))
        overrides = {k: False for k in stages.STAGE_BY_KEY}
        overrides["group_context"] = True

        outcome = execute(env, registry, self.payload(), overrides=overrides)
        self.assertIn("没内容可注入", outcome.skipped()["group_context"])
        self.assertNotIn("<半成品>", stages.system_text(outcome.messages))

    def test_wrong_return_type_is_an_error_not_a_crash(self):
        class WeirdStage:
            key = "group_context"

            def missing(self) -> str:
                return ""

            def apply(self, request, env):
                stages.append_system(request.messages, "<乱来>")
                return {"not": "a StageResult"}

        env = self.env()
        registry = StageRegistry()
        registry.register(WeirdStage())
        overrides = {k: False for k in stages.STAGE_BY_KEY}
        overrides["group_context"] = True

        outcome = execute(env, registry, self.payload(), overrides=overrides)
        self.assertIn("StageResult", outcome.errors()["group_context"])
        self.assertNotIn("<乱来>", stages.system_text(outcome.messages))

    def test_all_stages_raising_still_returns_unchanged(self):
        env = self.env()
        registry = self.registry(
            [], group_context_boom=True, cross_group_memory_boom=True,
            worldbook_boom=True, llm_perception_boom=True,
        )
        overrides = {k: True for k in stages.STAGE_BY_KEY}
        outcome = execute(env, registry, self.payload(), overrides=overrides)
        self.assertEqual(len(outcome.errors()), 4)
        self.assertFalse(outcome.changed)
        self.assertEqual(outcome.messages, self.payload()["messages"])

    # -- payload 防御 ----------------------------------------------------

    def test_missing_messages_is_ignored(self):
        log: list[str] = []
        env = self.env()
        registry = self.registry(log)
        outcome = execute(env, registry, {"stage": "decide"}, overrides={})
        self.assertFalse(outcome.changed)
        self.assertEqual(outcome.messages, [])
        self.assertEqual(log, [])

    def test_empty_messages_is_ignored(self):
        log: list[str] = []
        env = self.env()
        registry = self.registry(log)
        outcome = execute(env, registry, {"messages": [], "stage": "decide"}, overrides={})
        self.assertFalse(outcome.changed)
        self.assertEqual(log, [])

    def test_payload_none_is_safe(self):
        env = self.env()
        outcome = execute(env, StageRegistry(), None, overrides={})
        self.assertFalse(outcome.changed)


# ---------------------------------------------------------------------------
# 编排器插件：三个钩子 + 工具
# ---------------------------------------------------------------------------


class PluginTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="cp-plugin-")
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def plugin(self, **overrides: Any) -> Any:
        config = {
            "history_path": str(self.tmp / "history"),
            "wb_path": str(self.tmp / "worldbook.json"),
            "log_enabled": False,
            **overrides,
        }
        return main.ContextPipelinePlugin(config)

    def turn(self, plugin: Any, *, text: str, reply: str, ident: dict, spoken: bool = True) -> None:
        call(plugin, "on_turn_begin", {"user_text": text, "ident": ident})
        call(
            plugin,
            "on_turn_end",
            {"reply": reply, "executed": False, "task_id": None, "spoken": spoken, "ident": ident},
        )

    def llm_request(self, plugin: Any, *, text: str, ident: dict, stage: str = "decide") -> Any:
        payload = {
            "stage": stage,
            "messages": [
                {"role": "system", "content": "你是助手"},
                {"role": "user", "content": text},
            ],
            "ident": ident,
        }
        return call(plugin, "run_pipeline", payload)

    # -- 钩子协同 --------------------------------------------------------

    def test_history_round_trip_feeds_group_context(self):
        """一轮结束写历史，下一轮请求时它变成群聊语境。"""
        # 关掉时间感知，否则第一轮就因为「插了时间戳」而 Modified，断言不干净。
        plugin = self.plugin(stage_llm_perception=False)
        ident = {"sender_id": "42", "session_id": "qq:42", "platform": "qq"}

        first = self.llm_request(plugin, text="今天群里好安静", ident=ident)
        self.assertNotIsInstance(first, plugin_api.Modified)  # 没历史可注入

        self.turn(plugin, text="今天群里好安静", reply="都去吃饭了吧", ident=ident)

        second = self.llm_request(plugin, text="有人在吗", ident=ident)
        self.assertIsInstance(second, plugin_api.Modified)
        system = second.payload["messages"][0]["content"]
        self.assertIn("今天群里好安静", system)
        self.assertIn(stages.GC_START_MARK, system)
        self.assertIn(stages.GC_END_MARK, system)

    def test_silent_turn_is_not_recorded(self):
        """被静默的一轮不进历史：reply 空、spoken=False。"""
        plugin = self.plugin()
        ident = {"sender_id": "42", "session_id": "qq:42"}
        call(plugin, "on_turn_begin", {"user_text": "被无视的话", "ident": ident})
        call(
            plugin,
            "on_turn_end",
            {"reply": "", "executed": False, "task_id": None, "spoken": False, "ident": ident},
        )
        records = plugin.history.recent("session:qq:42")
        self.assertEqual([r.role for r in records], ["user"])  # 只记了用户原话
        self.assertEqual(records[0].text, "被无视的话")

    def test_turn_end_without_begin_falls_back_to_llm_request(self):
        """有些入口可能没走 on_turn_begin —— on_llm_request 里补记原话。"""
        plugin = self.plugin()
        ident = {"sender_id": "42", "session_id": "qq:42"}
        self.llm_request(plugin, text="补记的话", ident=ident)
        call(
            plugin,
            "on_turn_end",
            {"reply": "嗯", "executed": False, "task_id": None, "spoken": True, "ident": ident},
        )
        texts = [r.text for r in plugin.history.recent("session:qq:42")]
        self.assertEqual(texts, ["补记的话", "嗯"])

    def test_no_ident_means_no_history(self):
        plugin = self.plugin()
        call(plugin, "on_turn_begin", {"user_text": "无身份的话"})
        call(plugin, "on_turn_end", {"reply": "回复", "spoken": True})
        self.assertEqual(plugin.history.keys(), [])

    def test_pipeline_returns_continue_when_nothing_changed(self):
        plugin = self.plugin(stage_llm_perception=False)
        ident = {"sender_id": "42", "session_id": "qq:42"}
        outcome = self.llm_request(plugin, text="hi", ident=ident)
        self.assertIsInstance(outcome, plugin_api.Continue)

    def test_master_switch_off(self):
        plugin = self.plugin(enabled=False)
        ident = {"sender_id": "42", "session_id": "qq:42"}
        self.turn(plugin, text="一句话", reply="回复", ident=ident)
        self.assertEqual(plugin.history.keys(), [])
        self.assertIsInstance(self.llm_request(plugin, text="hi", ident=ident), plugin_api.Continue)

    def test_stage_switch_off_via_config(self):
        plugin = self.plugin(stage_llm_perception=False, stage_group_context=True)
        ident = {"sender_id": "42", "session_id": "qq:42"}
        self.turn(plugin, text="历史一句", reply="回复", ident=ident)
        outcome = self.llm_request(plugin, text="新问题", ident=ident)
        system = outcome.payload["messages"][0]["content"]
        self.assertIn("历史一句", system)
        self.assertNotIn("发送时间:", system)

    def test_flat_key_beats_nested_in_real_config(self):
        """plugin.toml 里的嵌套段也能用，但平铺键优先。"""
        plugin = self.plugin(stage_llm_perception=False)
        plugin.config["stages"] = {"llm_perception": True}
        overrides = stages.resolve_stage_overrides(plugin.config)
        self.assertFalse(overrides["llm_perception"])

    # -- 降级分支 --------------------------------------------------------

    def test_degraded_branch_without_group_id(self):
        plugin = self.plugin()
        no_group = {"sender_id": "42", "session_id": "qq:42", "platform": "qq"}
        self.turn(plugin, text="会话里的话", reply="回复", ident=no_group)
        outcome = self.llm_request(plugin, text="下一个问题", ident=no_group)
        system = outcome.payload["messages"][0]["content"]
        self.assertIn("不代表群内全部发言", system)
        self.assertIn("session:qq:42", str(plugin._last_summary["scope"]["key"]))

    def test_group_scope_used_when_group_id_present(self):
        plugin = self.plugin()
        with_group = {"sender_id": "42", "group_id": "789", "session_id": "qq:789", "platform": "qq"}
        self.turn(plugin, text="群里的话", reply="回复", ident=with_group)
        outcome = self.llm_request(plugin, text="下一个问题", ident=with_group)
        self.assertEqual(outcome.scope.key if hasattr(outcome, "scope") else None, None)  # Modified 没有 scope
        self.assertEqual(plugin._last_summary["scope"]["kind"], "group")
        system = outcome.payload["messages"][0]["content"]
        self.assertNotIn("不代表群内全部发言", system)  # 群维度不该出现降级说明

    # -- 工具 ------------------------------------------------------------

    def test_status_tool_lists_every_stage(self):
        plugin = self.plugin()
        data = plugin_api.run_sync(plugin_api.invoke(plugin.status, {}))
        self.assertTrue(data["ok"])
        self.assertEqual(len(data["stages"]), 7)
        by_key = {row["key"]: row for row in data["stages"]}
        self.assertTrue(by_key["prompt_compress"]["registered"])
        self.assertTrue(by_key["self_learning"]["placeholder"])
        self.assertIn("history", data)

    def test_simulate_tool_does_not_mutate_input(self):
        plugin = self.plugin()
        messages = [
            {"role": "system", "content": "你是助手"},
            {"role": "user", "content": "现在几点"},
        ]
        data = plugin_api.run_sync(
            plugin_api.invoke(
                plugin.simulate,
                {"messages": messages, "ident": {"group_id": "789", "sender_id": "42"}, "stage": "decide"},
            )
        )
        self.assertTrue(data["ok"])
        self.assertTrue(data["changed"])
        self.assertIn("发送时间:", data["messages"][-1]["content"])
        # 传入的 messages 不能被就地改
        self.assertEqual(messages[-1]["content"], "现在几点")

    def test_simulate_rejects_empty_messages(self):
        plugin = self.plugin()
        data = plugin_api.run_sync(plugin_api.invoke(plugin.simulate, {"messages": []}))
        self.assertFalse(data["ok"])

    def test_worldbook_add_and_status(self):
        plugin = self.plugin()
        added = plugin_api.run_sync(
            plugin_api.invoke(
                plugin.worldbook_add,
                {"name": "天气设定", "content": "这个世界一直下雨。", "keywords": "天气,下雨"},
            )
        )
        self.assertTrue(added["ok"], added)
        status = plugin_api.run_sync(plugin_api.invoke(plugin.worldbook_status, {}))
        self.assertTrue(status["loaded"])
        self.assertEqual(status["count"], 1)
        self.assertIn("天气设定", status["names"])
        # 落盘了
        self.assertTrue(Path(added["path"]).is_file())

        # 同名再加快要报错而不是静默覆盖
        again = plugin_api.run_sync(
            plugin_api.invoke(plugin.worldbook_add, {"name": "天气设定", "content": "另一段"})
        )
        self.assertFalse(again["ok"])

    def test_worldbook_persisted_across_instances(self):
        first = self.plugin()
        plugin_api.run_sync(
            plugin_api.invoke(first.worldbook_add, {"name": "设定", "content": "内容", "keywords": "触发"})
        )
        second = self.plugin()
        status = plugin_api.run_sync(plugin_api.invoke(second.worldbook_status, {}))
        self.assertEqual(status["count"], 1)

    def test_history_tail_tool(self):
        plugin = self.plugin()
        ident = {"sender_id": "42", "session_id": "qq:42"}
        self.turn(plugin, text="一句话", reply="回复", ident=ident)
        listing = plugin_api.run_sync(plugin_api.invoke(plugin.history_tail, {}))
        self.assertEqual(listing["keys"], ["session:qq:42"])
        tail = plugin_api.run_sync(
            plugin_api.invoke(plugin.history_tail, {"key": "session:qq:42", "limit": 5})
        )
        self.assertEqual([r["text"] for r in tail["records"]], ["一句话", "回复"])

    def test_compress_preview_reports_savings_and_idempotence(self):
        plugin = self.plugin(compress_gc_max_lines=3, compress_gc_max_chars=0)
        body = "\n".join(f"[群友{i}]: " + "话" * 40 for i in range(30))
        text = "人设\n\n" + stages.GC_HEADER + body + stages.GC_FOOTER
        data = plugin_api.run_sync(plugin_api.invoke(plugin.compress_preview, {"text": text}))
        self.assertTrue(data["ok"])
        self.assertGreater(data["saved_chars"], 0)
        self.assertGreaterEqual(data["saved_tokens"], 0)
        self.assertTrue(data["idempotent"])

    def test_compress_preview_rejects_empty(self):
        plugin = self.plugin()
        data = plugin_api.run_sync(plugin_api.invoke(plugin.compress_preview, {"text": "  "}))
        self.assertFalse(data["ok"])

    # -- 注册完整性 ------------------------------------------------------

    def test_tool_names(self):
        registry = plugin_api.Registry()
        with plugin_api.use_registry(registry):
            record = plugin_api.PluginRecord(
                plugin_id=main.PLUGIN_ID,
                capabilities=frozenset({plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS}),
                cls=main.ContextPipelinePlugin,
            )
            registry.declare(record)
            plugin_api._scan_members(registry, record, main.ContextPipelinePlugin)
        names = sorted(n for n, r in registry.tools.items() if r.plugin_id == main.PLUGIN_ID)
        self.assertEqual(
            names,
            [
                "compress_preview",
                "history_tail",
                "pipeline_simulate",
                "pipeline_status",
                "worldbook_add_entry",
                "worldbook_status",
            ],
        )

    def test_hook_priorities_are_early(self):
        """注入要抢在「读注入内容」的插件之前；turn_end 可以垫后。"""
        plugin = self.plugin()
        self.assertLessEqual(main.PRIORITY_PIPELINE, 5)
        self.assertGreaterEqual(main.PRIORITY_TURN_END, 50)
        self.assertTrue(hasattr(plugin, "run_pipeline"))

    def test_all_implemented_stages_are_registered(self):
        plugin = self.plugin()
        for key in stages.IMPLEMENTED_KEYS:
            self.assertIsNotNone(plugin.registry.get(key), key)
        self.assertEqual(plugin.registry.unbound_keys(), [])


class EndToEndCompressionTest(unittest.TestCase):
    """注入 → 压缩 一条链走通：token 真的降，且块标记没被破坏。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="cp-e2e-")
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_inject_then_compress_reduces_tokens(self):
        plugin = main.ContextPipelinePlugin(
            {
                "history_path": str(self.tmp / "history"),
                "wb_path": str(self.tmp / "worldbook.json"),
                "gc_inject_count": 40,
                "compress_gc_max_lines": 5,
                "compress_gc_max_chars": 0,
                "stage_llm_perception": False,
            }
        )
        ident = {"sender_id": "99", "group_id": "789", "session_id": "qq:789"}
        for i in range(30):
            call(plugin, "on_turn_begin", {"user_text": f"[群友{i}] 说了一句很长很长的话" * 3, "ident": {"sender_id": f"u{i}", "group_id": "789"}})
            call(
                plugin,
                "on_turn_end",
                {"reply": "收到", "spoken": True, "ident": {"sender_id": f"u{i}", "group_id": "789"}},
            )

        payload = {
            "stage": "decide",
            "messages": [
                {"role": "system", "content": "你是助手，这是人设。"},
                {"role": "user", "content": "大家聊什么呢"},
            ],
            "ident": ident,
        }
        outcome = call(plugin, "run_pipeline", payload)
        self.assertIsInstance(outcome, plugin_api.Modified)
        system = outcome.payload["messages"][0]["content"]

        # 块是完整的（起止标记都在），且确实被压过
        self.assertIn(stages.GC_START_MARK, system)
        self.assertIn(stages.GC_END_MARK, system)
        self.assertIn("省略较早", system)
        self.assertIn("你是助手，这是人设。", system)

        inflated = stages.GC_HEADER + "\n".join(f"[群友{i}] 说了一句很长很长的话" * 3 for i in range(30)) + stages.GC_FOOTER
        self.assertLess(len(system), len("你是助手，这是人设。" + inflated))

        compress_state = next(s for s in plugin._last_states if s["key"] == "prompt_compress")
        self.assertTrue(compress_state["ran"])
        self.assertIn("省", compress_state["detail"])


if __name__ == "__main__":
    unittest.main()
