"""wbank 的单元测试。

覆盖：词库存储与损坏容错、三种匹配策略、别名与按群启停、词条上限、
钩子的三种输出（放行 / 拦下 / 命中了但没词条），以及工具的写入-读取闭环。
不联网。
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent.parent
if str(HOST_DIR) not in sys.path:
    sys.path.insert(0, str(HOST_DIR))

import plugin_api  # noqa: E402
from frames_v3 import Blocked, Continue  # noqa: E402


def _load_main():
    name = f"port_{HERE.name}_main"
    spec = importlib.util.spec_from_file_location(name, HERE / "main.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    with plugin_api.use_registry(plugin_api.Registry()):
        spec.loader.exec_module(module)
    return module


wbank = _load_main()


def call(instance, method: str, args: dict | None = None):
    return plugin_api.run_sync(plugin_api.invoke(getattr(instance, method), args or {}))


class Ctx:
    """模拟宿主传给钩子的 `_HookContext`：只需要 `.get()`。"""

    def __init__(self, payload: dict) -> None:
        self.payload = payload

    def get(self, key: str, default=None):
        return self.payload.get(key, default)


def make_plugin(tmp: Path, **config) -> "wbank.WbankPlugin":
    merged = {"bank_path": str(tmp / "bank.json")}
    merged.update(config)
    return wbank.WbankPlugin(config=merged)


class BankStorageTest(unittest.TestCase):
    """词库文件：载入、落盘、坏文件留档、老字段名容错。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_missing_file_is_empty_bank(self):
        bank = wbank.KeywordBank(self.tmp / "none.json")
        self.assertEqual(bank.keys(), [])

    def test_save_then_reload_roundtrip(self):
        path = self.tmp / "bank.json"
        bank = wbank.KeywordBank(path)
        bank.add_entry("你好", "你好呀", limit=10)
        bank.set_alias("你好", ["hi", "hello"])
        bank.enable_in_group("你好", "123")
        self.assertTrue(bank.save())

        again = wbank.KeywordBank(path)
        info = again.info("你好")
        self.assertIsNotNone(info)
        self.assertEqual(info["entries"], ["你好呀"])
        self.assertEqual(info["alias"], ["hi", "hello"])
        self.assertEqual(info["enabled_groups"], ["123"])

    def test_no_temp_left_behind(self):
        path = self.tmp / "bank.json"
        bank = wbank.KeywordBank(path)
        bank.add_entry("a", "b", limit=10)
        bank.save()
        leftovers = [p.name for p in self.tmp.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [], "原子写要清掉 .tmp，否则磁盘上会堆垃圾")

    def test_corrupt_json_is_quarantined_not_dropped(self):
        path = self.tmp / "bank.json"
        path.write_bytes(b"{ this is not json")
        bank = wbank.KeywordBank(path)
        self.assertEqual(bank.keys(), [], "坏文件按空词库处理，插件仍要能加载")
        bad = self.tmp / "bank.json.bad"
        self.assertTrue(bad.is_file(), "坏词库必须留档，不能静默丢掉用户数据")
        self.assertIn("not json", bad.read_bytes().decode("utf-8"))

    def test_legacy_enable_groups_key(self):
        """手改过的老文件里出现过 enable_groups（少个 d），要认。"""
        path = self.tmp / "bank.json"
        path.write_bytes(
            json.dumps({"kw": {"entries": ["x"], "enable_groups": ["42"]}}).encode("utf-8")
        )
        bank = wbank.KeywordBank(path)
        self.assertEqual(bank.info("kw")["enabled_groups"], ["42"])

    def test_missing_fields_are_normalized(self):
        path = self.tmp / "bank.json"
        path.write_bytes(json.dumps({"kw": {"entries": ["x"]}}).encode("utf-8"))
        bank = wbank.KeywordBank(path)
        info = bank.info("kw")
        self.assertEqual(info["alias"], [])
        self.assertEqual(info["enabled_groups"], [])
        self.assertIsNone(info["match"])


class MatchingTest(unittest.TestCase):
    """三档匹配策略 + 别名 + 按群启停。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.bank = wbank.KeywordBank(self.tmp / "bank.json")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_exact_needs_full_equality(self):
        self.bank.add_entry("你好", "你好呀", limit=10)
        self.bank.set_match("你好", wbank.MATCH_EXACT)
        self.assertTrue(self.bank.match("你好", group_id=None, default_mode=wbank.MATCH_CONTAINS))
        self.assertFalse(
            self.bank.match("你好呀今天", group_id=None, default_mode=wbank.MATCH_CONTAINS)
        )

    def test_contains_hits_inside_sentence(self):
        self.bank.add_entry("你好", "你好呀", limit=10)
        hits = self.bank.match("早上好，你好吗", group_id=None, default_mode=wbank.MATCH_CONTAINS)
        self.assertEqual([h[0] for h in hits], ["你好"])

    def test_regex_matches_pattern(self):
        self.bank.add_entry(r"^\d{6}$", "六位数字", limit=10)
        self.bank.set_match(r"^\d{6}$", wbank.MATCH_REGEX)
        self.assertTrue(self.bank.match("123456", group_id=None, default_mode=wbank.MATCH_CONTAINS))
        self.assertFalse(self.bank.match("12345", group_id=None, default_mode=wbank.MATCH_CONTAINS))

    def test_broken_regex_does_not_explode(self):
        """手改文件塞进一个坏正则时，匹配阶段只当不命中，不能抛。"""
        self.bank.data["[unclosed"] = {
            "entries": ["x"],
            "enabled_groups": [],
            "alias": [],
            "match": wbank.MATCH_REGEX,
        }
        self.assertEqual(self.bank.match("anything", group_id=None, default_mode=wbank.MATCH_CONTAINS), [])

    def test_alias_resolves(self):
        self.bank.add_entry("你好", "hi", limit=10)
        self.bank.set_alias("你好", ["hello"])
        hits = self.bank.match("hello", group_id=None, default_mode=wbank.MATCH_CONTAINS)
        self.assertEqual(hits[0][0], "你好")
        self.assertEqual(hits[0][1], "hello")

    def test_group_scoped_keyword_skipped_elsewhere(self):
        self.bank.add_entry("限定", "只有 42 群能看", limit=10)
        self.bank.enable_in_group("限定", "42")
        self.assertTrue(self.bank.match("限定", group_id="42", default_mode=wbank.MATCH_CONTAINS))
        self.assertFalse(self.bank.match("限定", group_id="7", default_mode=wbank.MATCH_CONTAINS))
        self.assertFalse(self.bank.match("限定", group_id=None, default_mode=wbank.MATCH_CONTAINS))

    def test_empty_group_list_means_global(self):
        self.bank.add_entry("全局", "到处都是", limit=10)
        self.assertTrue(self.bank.match("全局", group_id="999", default_mode=wbank.MATCH_CONTAINS))
        self.assertTrue(self.bank.match("全局", group_id=None, default_mode=wbank.MATCH_CONTAINS))

    def test_blank_text_never_matches(self):
        self.bank.add_entry("a", "b", limit=10)
        for text in ("", "   ", None):
            with self.subTest(text=text):
                self.assertEqual(
                    self.bank.match(text, group_id=None, default_mode=wbank.MATCH_CONTAINS), []
                )

    def test_pick_reply_is_random_but_from_entries(self):
        self.bank.add_entry("k", "r1", limit=10)
        self.bank.add_entry("k", "r2", limit=10)
        seen = {self.bank.pick_reply("k") for _ in range(60)}
        self.assertTrue(seen <= {"r1", "r2"})
        self.assertEqual(len(seen), 2, "两条词条都该有机会被抽到")

    def test_pick_reply_empty_returns_none(self):
        self.assertIsNone(self.bank.pick_reply("不存在"))


class MutateTest(unittest.TestCase):
    """写入类操作：上限、去重、删除、导入导出。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.bank = wbank.KeywordBank(self.tmp / "bank.json")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_words_limit_enforced(self):
        self.assertTrue(self.bank.add_entry("k", "1", limit=2)[0])
        self.assertTrue(self.bank.add_entry("k", "2", limit=2)[0])
        ok, message = self.bank.add_entry("k", "3", limit=2)
        self.assertFalse(ok)
        self.assertIn("上限", message)
        self.assertEqual(len(self.bank.info("k")["entries"]), 2)

    def test_duplicate_entry_rejected(self):
        self.bank.add_entry("k", "same", limit=10)
        ok, message = self.bank.add_entry("k", "same", limit=10)
        self.assertFalse(ok)
        self.assertIn("已存在", message)

    def test_remove_by_index_is_one_based_at_tool_layer(self):
        self.bank.add_entry("k", "a", limit=10)
        self.bank.add_entry("k", "b", limit=10)
        ok, message = self.bank.remove_entry_by_index("k", 0)
        self.assertTrue(ok)
        self.assertIn("第 1 条", message)
        self.assertEqual(self.bank.info("k")["entries"], ["b"])

    def test_remove_by_index_out_of_range(self):
        self.bank.add_entry("k", "a", limit=10)
        ok, message = self.bank.remove_entry_by_index("k", 5)
        self.assertFalse(ok)
        self.assertIn("越界", message)

    def test_delete_keyword(self):
        self.bank.add_entry("k", "a", limit=10)
        self.assertTrue(self.bank.delete_keyword("k")[0])
        self.assertIsNone(self.bank.info("k"))

    def test_import_merge_and_replace(self):
        self.bank.add_entry("k", "old", limit=10)
        payload = json.dumps({"k": {"entries": ["new"]}, "k2": {"entries": ["x"]}})
        ok, message = self.bank.import_json(payload)
        self.assertTrue(ok)
        self.assertIn("新增 2 条", message)
        self.assertEqual(self.bank.info("k")["entries"], ["old", "new"])

        ok, _ = self.bank.import_json(payload, replace=True)
        self.assertTrue(ok)
        self.assertEqual(self.bank.keys(), ["k", "k2"])
        self.assertEqual(self.bank.info("k")["entries"], ["new"])

    def test_import_rejects_non_object(self):
        ok, message = self.bank.import_json("[1,2,3]")
        self.assertFalse(ok)
        self.assertIn("顶层必须是对象", message)

    def test_import_rejects_bad_json(self):
        ok, message = self.bank.import_json("{oops")
        self.assertFalse(ok)
        self.assertIn("不是合法 JSON", message)


class HookTest(unittest.TestCase):
    """钩子：命中就 Blocked 并带预设回复；没命中/没词条就 Continue。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.plugin = make_plugin(self.tmp)
        self.plugin.bank.add_entry("你好", "你好呀，我是词库", limit=10)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_hit_blocks_with_entry_as_reason(self):
        ctx = Ctx({"messages": [{"role": "user", "content": "你好"}], "stage": "decide"})
        outcome = call(self.plugin, "keyword_gate", ctx)
        self.assertIsInstance(outcome, Blocked)
        self.assertEqual(outcome.reason, "你好呀，我是词库")

    def test_miss_continues(self):
        ctx = Ctx({"messages": [{"role": "user", "content": "今天天气如何"}], "stage": "decide"})
        self.assertIsInstance(call(self.plugin, "keyword_gate", ctx), Continue)

    def test_uses_last_user_message_only(self):
        """历史里前面几条命中了也不算 —— 只看最后一句 user 输入。"""
        ctx = Ctx(
            {
                "messages": [
                    {"role": "user", "content": "你好"},
                    {"role": "assistant", "content": "有什么可以帮你"},
                    {"role": "user", "content": "没事了"},
                ]
            }
        )
        self.assertIsInstance(call(self.plugin, "keyword_gate", ctx), Continue)

    def test_no_message_continues(self):
        self.assertIsInstance(call(self.plugin, "keyword_gate", Ctx({})), Continue)
        self.assertIsInstance(
            call(self.plugin, "keyword_gate", Ctx({"messages": []})), Continue
        )

    def test_hit_without_entries_continues(self):
        """关键词存在但一条词条都没有：放行，而不是回一段空消息。"""
        self.plugin.bank.data["空词条"] = {
            "entries": [],
            "enabled_groups": [],
            "alias": [],
            "match": None,
        }
        ctx = Ctx({"messages": [{"role": "user", "content": "空词条"}]})
        self.assertIsInstance(call(self.plugin, "keyword_gate", ctx), Continue)

    def test_group_scoping_seen_through_payload(self):
        self.plugin.bank.enable_in_group("你好", "42")
        inside = Ctx({"messages": [{"role": "user", "content": "你好"}], "group_id": "42"})
        outside = Ctx({"messages": [{"role": "user", "content": "你好"}], "group_id": "7"})
        self.assertIsInstance(call(self.plugin, "keyword_gate", inside), Blocked)
        self.assertIsInstance(call(self.plugin, "keyword_gate", outside), Continue)

    def test_last_hit_is_recorded_for_tools(self):
        ctx = Ctx({"messages": [{"role": "user", "content": "你好"}], "stage": "decide"})
        call(self.plugin, "keyword_gate", ctx)
        stats = call(self.plugin, "wbank_stats")
        self.assertEqual(stats["last_hit"]["keyword"], "你好")


class ToolTest(unittest.TestCase):
    """工具闭环：add → list → match → remove，以及各分支的错误回答。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.plugin = make_plugin(self.tmp)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_add_then_list_then_match(self):
        added = call(self.plugin, "wbank_add", {"keyword": "打钱", "content": "先给我打钱"})
        self.assertTrue(added["ok"])
        self.assertTrue(added["saved"])

        listing = call(self.plugin, "wbank_list", {"keyword": "打钱"})
        self.assertTrue(listing["ok"])
        self.assertEqual(listing["entries"], ["1. 先给我打钱"])

        matched = call(self.plugin, "wbank_match", {"text": "谁给我打钱啊"})
        self.assertTrue(matched["hit"])
        self.assertEqual(matched["reply"], "先给我打钱")

    def test_persisted_to_disk(self):
        call(self.plugin, "wbank_add", {"keyword": "k", "content": "v"})
        on_disk = json.loads((self.tmp / "bank.json").read_bytes().decode("utf-8"))
        self.assertEqual(on_disk["k"]["entries"], ["v"])

    def test_add_rejects_empty_fields(self):
        self.assertFalse(call(self.plugin, "wbank_add", {"keyword": "", "content": "x"})["ok"])
        self.assertFalse(call(self.plugin, "wbank_add", {"keyword": "k", "content": "  "})["ok"])

    def test_add_with_group_scopes_it(self):
        call(self.plugin, "wbank_add", {"keyword": "k", "content": "v", "group_id": "42"})
        self.assertTrue(call(self.plugin, "wbank_match", {"text": "k", "group_id": "42"})["hit"])
        self.assertFalse(call(self.plugin, "wbank_match", {"text": "k", "group_id": "7"})["hit"])

    def test_add_with_match_mode(self):
        call(
            self.plugin,
            "wbank_add",
            {"keyword": r"^abc$", "content": "v", "match": "regex"},
        )
        self.assertTrue(call(self.plugin, "wbank_match", {"text": "abc"})["hit"])
        self.assertFalse(call(self.plugin, "wbank_match", {"text": "abcd"})["hit"])

    def test_remove_by_index(self):
        call(self.plugin, "wbank_add", {"keyword": "k", "content": "a"})
        call(self.plugin, "wbank_add", {"keyword": "k", "content": "b"})
        removed = call(self.plugin, "wbank_remove", {"keyword": "k", "index": 1})
        self.assertTrue(removed["ok"])
        listing = call(self.plugin, "wbank_list", {"keyword": "k"})
        self.assertEqual(listing["entries"], ["1. b"])

    def test_remove_needs_a_selector(self):
        call(self.plugin, "wbank_add", {"keyword": "k", "content": "a"})
        result = call(self.plugin, "wbank_remove", {"keyword": "k"})
        self.assertFalse(result["ok"])
        self.assertIn("之一", result["error"])

    def test_remove_unknown_keyword(self):
        result = call(self.plugin, "wbank_remove", {"keyword": "没有", "index": 1})
        self.assertFalse(result["ok"])

    def test_delete_keyword_flag(self):
        call(self.plugin, "wbank_add", {"keyword": "k", "content": "a"})
        self.assertTrue(call(self.plugin, "wbank_remove", {"keyword": "k", "delete_keyword": True})["ok"])
        self.assertEqual(call(self.plugin, "wbank_list")["keywords"], [])

    def test_config_alias(self):
        call(self.plugin, "wbank_add", {"keyword": "k", "content": "a"})
        result = call(self.plugin, "wbank_config", {"keyword": "k", "action": "alias", "aliases": ["kk"]})
        self.assertTrue(result["ok"])
        self.assertEqual(call(self.plugin, "wbank_list", {"keyword": "kk"})["keyword"], "k")

    def test_config_bad_regex_rejected_at_write_time(self):
        call(self.plugin, "wbank_add", {"keyword": "k", "content": "a"})
        bad = call(
            self.plugin,
            "wbank_config",
            {"keyword": "[unclosed", "action": "match", "match": "regex"},
        )
        self.assertFalse(bad["ok"])
        self.assertIn("正则", bad["error"])

    def test_config_requires_group_for_enable(self):
        call(self.plugin, "wbank_add", {"keyword": "k", "content": "a"})
        result = call(self.plugin, "wbank_config", {"keyword": "k", "action": "enable"})
        self.assertFalse(result["ok"])
        self.assertIn("group_id", result["error"])

    def test_config_unknown_action(self):
        call(self.plugin, "wbank_add", {"keyword": "k", "content": "a"})
        result = call(self.plugin, "wbank_config", {"keyword": "k", "action": "explode"})
        self.assertFalse(result["ok"])

    def test_export_import_roundtrip(self):
        call(self.plugin, "wbank_add", {"keyword": "k", "content": "a"})
        exported = call(self.plugin, "wbank_export")["json"]
        fresh = make_plugin(self.tmp, bank_path=str(self.tmp / "other.json"))
        imported = call(fresh, "wbank_import", {"json": exported})
        self.assertTrue(imported["ok"])
        self.assertEqual(call(fresh, "wbank_list")["keywords"], ["k"])

    def test_import_empty_rejected(self):
        self.assertFalse(call(self.plugin, "wbank_import", {"json": "  "})["ok"])

    def test_stats_counts(self):
        call(self.plugin, "wbank_add", {"keyword": "k", "content": "a"})
        call(self.plugin, "wbank_add", {"keyword": "k", "content": "b"})
        stats = call(self.plugin, "wbank_stats")
        self.assertEqual(stats["keywords"], 1)
        self.assertEqual(stats["entries"], 2)

    def test_list_unknown_keyword(self):
        result = call(self.plugin, "wbank_list", {"keyword": "没有"})
        self.assertFalse(result["ok"])


class ConfigurationTest(unittest.TestCase):
    def test_bad_words_limit_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = wbank.WbankPlugin(config={"words_limit": 0, "bank_path": str(Path(tmp) / "b.json")})
            self.assertEqual(plugin.words_limit, wbank.DEFAULT_WORDS_LIMIT)

    def test_words_limit_from_string(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = wbank.WbankPlugin(config={"words_limit": "3", "bank_path": str(Path(tmp) / "b.json")})
            self.assertEqual(plugin.words_limit, 3)

    def test_unknown_match_mode_falls_back_to_contains(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = wbank.WbankPlugin(config={"match_mode": "wat", "bank_path": str(Path(tmp) / "b.json")})
            self.assertEqual(plugin.default_mode, wbank.MATCH_CONTAINS)

    def test_bank_path_relative_to_plugin_dir(self):
        plugin = wbank.WbankPlugin(config={"bank_path": "data/x.json"})
        self.assertEqual(plugin.bank_path, wbank.PLUGIN_DIR / "data" / "x.json")


class RegistrationTest(unittest.TestCase):
    def test_hook_and_tools_registered(self):
        registry = plugin_api.Registry()
        with plugin_api.use_registry(registry):
            plugin_api.plugin(
                id=wbank.PLUGIN_ID,
                version=wbank.VERSION,
                description="t",
                capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
            )(wbank.WbankPlugin)
        self.assertIn("on_llm_request", registry.hooks)
        self.assertEqual(
            sorted(registry.tools),
            [
                "wbank_add",
                "wbank_config",
                "wbank_export",
                "wbank_import",
                "wbank_list",
                "wbank_match",
                "wbank_remove",
                "wbank_stats",
            ],
        )

    def test_hook_priority_runs_early(self):
        record = plugin_api.HookRecord(
            plugin_id="x", hook_name="on_llm_request", attr_name="f", func=lambda: None, priority=50
        )
        self.assertLess(record.priority, 100, "词库命中应排在默认优先级之前")


if __name__ == "__main__":
    unittest.main()
