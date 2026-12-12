"""``dsh-memory-sync`` 的测试。

跑法（在 ``adapters/plugin-host-py`` 下）::

    python -m unittest discover -s plugins -p "test_*.py" -v

全部走**本地回环假知识库**（``_shared/testing.py``），不碰 192.0.2.10。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_PLUGIN_DIR = Path(__file__).resolve().parent
# 宿主根目录：`plugin_test_support` 就在这里，要先能 import 到它。
_HOST_ROOT = _PLUGIN_DIR.parent.parent
if str(_HOST_ROOT) not in sys.path:
    sys.path.insert(0, str(_HOST_ROOT))
_SHARED = _PLUGIN_DIR.parent / "_shared"
for _p in (str(_PLUGIN_DIR), str(_SHARED)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import kb_client  # noqa: E402
# 用唯一模块名加载，避免不同插件的 `main` 在同一个 discover 进程里互相覆盖。
# 裸 `import main as plugin_main` 会让 `sys.modules['main']` 只有一个赢家，
# 全量跑时其余插件全部拿错模块 —— 单独跑绿、一起跑红的那类问题。
import plugin_test_support  # noqa: E402

plugin_main = plugin_test_support.load_plugin_module(_PLUGIN_DIR)
import testing  # noqa: E402


# ---------------------------------------------------------------------------
# 造 DSH 记忆目录
# ---------------------------------------------------------------------------


def make_memory_tree(root: Path, *, include_index: bool = True) -> Path:
    """造一棵 ``projects/<项目>/memory/*.md`` 的树，返回记忆根。"""
    project = root / "projects" / "jarvis"
    memory = project / "memory"
    memory.mkdir(parents=True, exist_ok=True)
    (memory / "hardware.md").write_bytes("# 硬件\n\n5600X / X570，C 盘不放大文件。\n".encode("utf-8"))
    (memory / "network.md").write_bytes("# 网络\n\n服务器 192.0.2.10。\n".encode("utf-8"))
    if include_index:
        (project / "MEMORY.md").write_bytes("# 索引\n\n- hardware\n- network\n".encode("utf-8"))
    (project / "memory_summary.md").write_bytes("摘要：三台机器。\n".encode("utf-8"))

    other = root / "projects" / "astrbot" / "memory"
    other.mkdir(parents=True, exist_ok=True)
    (other / "hardware.md").write_bytes("# 硬件（另一个项目）\n\n不同内容。\n".encode("utf-8"))
    return root


class TempDirCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dsh-mem-")
        self.root = Path(self._tmp.name)
        self.memories = make_memory_tree(self.root / "memories")

    def tearDown(self) -> None:
        self._tmp.cleanup()


# ---------------------------------------------------------------------------
# 扫描与命名（纯函数）
# ---------------------------------------------------------------------------


class ScanTests(TempDirCase):
    def test_scans_each_memory_file_with_project_prefix(self) -> None:
        items = plugin_main.scan_memories(self.memories)
        titles = sorted(item["title"] for item in items)
        self.assertEqual(
            titles,
            [
                "dsh_astrbot_hardware",
                "dsh_jarvis_MEMORY_INDEX",
                "dsh_jarvis_MEMORY_SUMMARY",
                "dsh_jarvis_hardware",
                "dsh_jarvis_network",
            ],
        )

    def test_project_name_prevents_cross_project_collision(self) -> None:
        """两个项目都有 ``hardware.md`` —— 标题必须不同，否则后写的盖掉先写的。"""
        items = plugin_main.scan_memories(self.memories)
        hardware = [i for i in items if i["title"].endswith("_hardware")]
        self.assertEqual(len(hardware), 2)
        self.assertEqual(len({i["title"] for i in hardware}), 2)

    def test_missing_index_and_summary_are_skipped(self) -> None:
        items = plugin_main.scan_memories(self.memories, include_index=False, include_summary=False)
        titles = sorted(item["title"] for item in items)
        self.assertEqual(
            titles,
            ["dsh_astrbot_hardware", "dsh_jarvis_hardware", "dsh_jarvis_network"],
        )

    def test_missing_root_is_empty_not_error(self) -> None:
        self.assertEqual(plugin_main.scan_memories(self.root / "nope"), [])

    def test_empty_file_is_skipped(self) -> None:
        memory = self.memories / "projects" / "jarvis" / "memory"
        (memory / "blank.md").write_bytes(b"   \n\n")
        titles = [i["title"] for i in plugin_main.scan_memories(self.memories)]
        self.assertNotIn("dsh_jarvis_blank", titles)

    def test_non_utf8_file_does_not_break_scan(self) -> None:
        """坏编码用 replace 兜住 —— 一份坏记忆不该让整轮同步炸掉。"""
        memory = self.memories / "projects" / "jarvis" / "memory"
        (memory / "bad.md").write_bytes(b"\xff\xfe# \x00bad\n")
        items = plugin_main.scan_memories(self.memories)
        bad = [i for i in items if i["title"] == "dsh_jarvis_bad"]
        self.assertEqual(len(bad), 1)
        self.assertTrue(bad[0]["content"])

    def test_sha256_matches_content(self) -> None:
        items = plugin_main.scan_memories(self.memories)
        item = next(i for i in items if i["title"] == "dsh_jarvis_hardware")
        self.assertEqual(item["sha256"], plugin_main.sha256_bytes(item["content"].encode("utf-8")))

    def test_custom_prefix(self) -> None:
        items = plugin_main.scan_memories(self.memories, prefix="MEM_")
        self.assertTrue(all(i["title"].startswith("MEM_") for i in items))


# ---------------------------------------------------------------------------
# 差异计算（纯函数）
# ---------------------------------------------------------------------------


class PlanTests(unittest.TestCase):
    def _items(self, *pairs: tuple[str, str]) -> list[dict[str, str]]:
        return [
            {"title": title, "content": title, "sha256": sha, "source_path": f"/x/{title}"}
            for title, sha in pairs
        ]

    def test_new_everything(self) -> None:
        plan = plugin_main.plan_changes(self._items(("a", "1"), ("b", "2")), {})
        self.assertEqual(plan["added"], 2)
        self.assertEqual(plan["updated"], 0)
        self.assertEqual(plan["deleted_titles"], [])

    def test_sha_match_counts_as_unchanged(self) -> None:
        plan = plugin_main.plan_changes(
            self._items(("a", "1")), {"a": {"sha256": "1"}}
        )
        self.assertEqual(plan["unchanged"], 1)
        self.assertEqual(plan["added"], 0)
        self.assertEqual(plan["updated"], 0)

    def test_sha_change_counts_as_updated(self) -> None:
        plan = plugin_main.plan_changes(
            self._items(("a", "2")), {"a": {"sha256": "1"}}
        )
        self.assertEqual(plan["updated"], 1)
        self.assertEqual(plan["added"], 0)

    def test_missing_locally_propagates_delete(self) -> None:
        plan = plugin_main.plan_changes(
            self._items(("a", "1")), {"a": {"sha256": "1"}, "gone": {"sha256": "9"}}
        )
        self.assertEqual(plan["deleted_titles"], ["gone"])

    def test_max_docs_limits_writes_but_not_unchanged(self) -> None:
        """``max_docs`` 只限写入。未变的不占额度 —— 它们本来就不写。"""
        plan = plugin_main.plan_changes(
            self._items(("a", "1"), ("b", "2"), ("c", "3")),
            {"a": {"sha256": "1"}},
            max_docs=1,
        )
        self.assertEqual(plan["unchanged"], 1)
        self.assertEqual(plan["added"] + plan["updated"], 1)
        self.assertEqual(plan["skipped"], 1)
        # 被限流的不进 added/updated —— 下一轮还要再试
        self.assertEqual(len(plan["skipped_titles"]), 1)


# ---------------------------------------------------------------------------
# 端到端：假知识库
# ---------------------------------------------------------------------------


class SyncEngineTests(TempDirCase):
    def setUp(self) -> None:
        super().setUp()
        self.server = testing.FakeKbServer()
        self.server.__enter__()
        self.addCleanup(self.server.__exit__, None, None, None)
        self.client = kb_client.KbClient(self.server.base_url)
        self.manifest = plugin_main.Manifest(self.root / "var" / "manifest.json").load()
        self.engine = plugin_main.MemorySync(self.client, self.manifest)

    def run_sync(self) -> dict:
        items = plugin_main.scan_memories(self.memories)
        return self.engine.run(items)

    def test_first_run_uploads_everything(self) -> None:
        result = self.run_sync()
        self.assertEqual(result["scanned"], 5)
        self.assertEqual(result["added"], 5)
        self.assertEqual(result["errors"], [])
        self.assertEqual(len(self.server.titles()), 5)
        self.assertEqual(len(self.server.calls("POST", "/v1/kb/documents")), 5)

    def test_second_run_writes_nothing(self) -> None:
        self.run_sync()
        before = len(self.server.calls("POST", "/v1/kb/documents"))
        result = self.run_sync()
        self.assertEqual(result["added"], 0)
        self.assertEqual(result["updated"], 0)
        self.assertEqual(result["unchanged"], 5)
        self.assertEqual(len(self.server.calls("POST", "/v1/kb/documents")), before)

    def test_change_deletes_then_reuploads(self) -> None:
        """核心语义：改一个字节 → 旧文档被删、新文档写入、只留一份。"""
        self.run_sync()
        path = self.memories / "projects" / "jarvis" / "memory" / "hardware.md"
        path.write_bytes("# 硬件\n\n换成了 9950X。\n".encode("utf-8"))

        before_docs = len(self.server.kb.documents)
        result = self.run_sync()

        self.assertEqual(result["updated"], 1)
        self.assertEqual(result["added"], 0)
        # 旧的一份被删、新的一份写入 → 总数不变
        self.assertEqual(len(self.server.kb.documents), before_docs)
        self.assertEqual(self.server.count_of("dsh_jarvis_hardware"), 1)
        self.assertIn("9950X", self.server.content_of("dsh_jarvis_hardware"))

    def test_delete_propagates_to_kb(self) -> None:
        self.run_sync()
        (self.memories / "projects" / "jarvis" / "memory" / "network.md").unlink()
        result = self.run_sync()

        self.assertEqual(result["deleted"], 1)
        self.assertEqual(result["deleted_titles"], ["dsh_jarvis_network"])
        self.assertEqual(self.server.count_of("dsh_jarvis_network"), 0)
        self.assertNotIn("dsh_jarvis_network", self.manifest.entries)

    def test_orphan_sweep_removes_prefixed_docs_not_in_source(self) -> None:
        """manifest 丢了也要能救：带前缀 + 本地没有 → 删。"""
        self.server.kb.seed("dsh_ghost_project", "幽灵文档")
        self.server.kb.seed("人工投稿", "不该被动")
        result = self.run_sync()
        self.assertGreaterEqual(result["orphan_deleted"], 1)
        self.assertEqual(self.server.count_of("dsh_ghost_project"), 0)
        self.assertEqual(self.server.count_of("人工投稿"), 1, "不带前缀的一律不动")

    def test_sweep_can_be_disabled(self) -> None:
        self.server.kb.seed("dsh_ghost_project", "幽灵文档")
        engine = plugin_main.MemorySync(self.client, self.manifest, sweep_orphans=False)
        engine.run(plugin_main.scan_memories(self.memories))
        self.assertEqual(self.server.count_of("dsh_ghost_project"), 1)

    def test_dry_run_touches_nothing(self) -> None:
        engine = plugin_main.MemorySync(self.client, self.manifest, dry_run=True)
        result = engine.run(plugin_main.scan_memories(self.memories))
        self.assertEqual(result["added"], 5)
        self.assertTrue(result["dry_run"])
        self.assertEqual(self.server.kb.documents, {})
        self.assertEqual(self.manifest.entries, {})

    def test_deduped_upload_is_reported(self) -> None:
        """库里已有相同字节（换了标题）→ 上传命中判重，返回 deduped。"""
        items = plugin_main.scan_memories(self.memories)
        target = next(i for i in items if i["title"] == "dsh_jarvis_hardware")
        self.server.kb.seed("别的标题", target["content"])

        outcome = self.engine.write_document(target)
        self.assertEqual(outcome["mode"], "deduped")
        self.assertEqual(self.server.count_of("dsh_jarvis_hardware"), 0, "判重不新建")

    def test_embed_failure_is_surfaced_not_swallowed(self) -> None:
        """嵌入挂了 = 传上去了但查不到。必须在 note 里说出来。"""
        server = testing.FakeKbServer(embedder=False)
        with server:
            client = kb_client.KbClient(server.base_url)
            engine = plugin_main.MemorySync(client, self.manifest)
            result = engine.run(plugin_main.scan_memories(self.memories))
        self.assertEqual(result["errors"], [], "没嵌入不算写失败")
        notes = " ".join(str(d.get("note") or "") for d in result["details"])
        self.assertIn("嵌入失败", notes)

    def test_write_failure_keeps_manifest_clean(self) -> None:
        """写失败的那条不进 manifest —— 下一轮必须重试。"""
        self.server.kb.fail_next.append((500, "store_error", "磁盘满了"))
        result = self.run_sync()
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual(len(self.manifest.entries), 4)
        # 再跑一轮，失败的那条会被补上
        result2 = self.run_sync()
        self.assertEqual(len(result2["errors"]), 0)
        self.assertEqual(len(self.server.kb.documents), 5)

    def test_manifest_survives_reload(self) -> None:
        self.run_sync()
        reloaded = plugin_main.Manifest(self.root / "var" / "manifest.json").load()
        self.assertEqual(len(reloaded.entries), 5)

    def test_corrupt_manifest_degrades_to_full_rescan(self) -> None:
        (self.root / "var").mkdir(exist_ok=True)
        (self.root / "var" / "manifest.json").write_bytes(b"{not json")
        manifest = plugin_main.Manifest(self.root / "var" / "manifest.json").load()
        self.assertEqual(manifest.entries, {})
        self.assertIn("manifest", manifest.load_error)


class KbErrorHandlingTests(TempDirCase):
    def test_disabled_kb_reports_how_to_enable(self) -> None:
        """503 不是「加载失败」，要说清怎么开。"""
        server = testing.FakeKbServer(enabled=False)
        with server:
            client = kb_client.KbClient(server.base_url)
            engine = plugin_main.MemorySync(
                client, plugin_main.Manifest(self.root / "m.json").load()
            )
            with self.assertRaises(kb_client.KbDisabled) as ctx:
                engine.run(plugin_main.scan_memories(self.memories))

        message = plugin_main.explain_kb_error(ctx.exception)
        self.assertIn("未启用", message)
        self.assertIn("[knowledge]", message)
        self.assertNotIn("失败", message.split("\n")[0])

    def test_auth_error_is_explained(self) -> None:
        server = testing.FakeKbServer(api_key="secret")
        with server:
            client = kb_client.KbClient(server.base_url, api_key="wrong")
            with self.assertRaises(kb_client.KbError) as ctx:
                client.stats()
        self.assertTrue(ctx.exception.is_auth)
        self.assertIn("401", plugin_main.explain_kb_error(ctx.exception))

    def test_network_error_is_wrapped(self) -> None:
        client = kb_client.KbClient("http://127.0.0.1:1", timeout=1.0)
        with self.assertRaises(kb_client.KbError) as ctx:
            client.stats()
        self.assertIsNone(ctx.exception.status)
        self.assertIn("连不上", str(ctx.exception))


# ---------------------------------------------------------------------------
# 插件对象（工具入口）
# ---------------------------------------------------------------------------


class PluginToolTests(TempDirCase):
    def setUp(self) -> None:
        super().setUp()
        self.server = testing.FakeKbServer()
        self.server.__enter__()
        self.addCleanup(self.server.__exit__, None, None, None)

    def make_plugin(self, **overrides) -> "plugin_main.DshMemorySync":
        # 构造时就会 ``mkdir`` 出 ``<插件目录>/var``（``manifest.json`` 落盘处）。
        # 用环境变量在构造前把 ``state_dir`` 指到临时目录，避免污染仓库。
        with mock.patch.dict(
            os.environ,
            {"JARVIS_PLUGIN_DSH_MEMORY_SYNC_STATE_DIR": str(self.root)},
        ):
            plugin = plugin_main.DshMemorySync()
        plugin.cfg.update(
            {
                "enable_sync": True,
                "memories_path": str(self.memories),
                "kb_base_url": self.server.base_url,
                "sweep_orphans": True,
            }
        )
        plugin.cfg.update(overrides)
        plugin.manifest = plugin_main.Manifest(self.root / "var2" / "manifest.json").load()
        return plugin

    def test_disabled_plugin_says_so(self) -> None:
        plugin = self.make_plugin(enable_sync=False)
        result = plugin.tool_sync({})
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "disabled")
        self.assertIn("enable_sync", result["message"])

    def test_tool_sync_end_to_end(self) -> None:
        plugin = self.make_plugin()
        result = plugin.tool_sync({})
        self.assertTrue(result["ok"], result.get("message"))
        self.assertIn("DSH 记忆同步完成", result["message"])
        self.assertEqual(result["stats"]["added"], 5)
        self.assertEqual(len(self.server.kb.documents), 5)

    def test_tool_status_reports_config_even_when_kb_down(self) -> None:
        """知识库挂了，状态里其余信息照样得给 —— 不然没法排查。"""
        plugin = self.make_plugin(kb_base_url="http://127.0.0.1:1")
        status = plugin.tool_status({})
        self.assertTrue(status["memories_path_exists"])
        self.assertFalse(status["kb_available"])
        self.assertIn("连不上", status["kb_note"])

    def test_tool_status_reports_kb_stats(self) -> None:
        plugin = self.make_plugin()
        plugin.tool_sync({})
        status = plugin.tool_status({})
        self.assertTrue(status["kb_available"])
        self.assertEqual(status["kb"]["documents"], 5)
        self.assertEqual(status["manifest_entries"], 5)

    def test_tool_sync_returns_readable_message_on_disabled_kb(self) -> None:
        server = testing.FakeKbServer(enabled=False)
        with server:
            plugin = self.make_plugin(kb_base_url=server.base_url)
            result = plugin.tool_sync({})
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "kb_disabled")
        self.assertIn("[knowledge]", result["message"])

    def test_declarations_are_registered(self) -> None:
        """装饰器在**导入期**写活动注册表。本模块被 import 时用的是默认注册表，
        所以这里查默认注册表 —— 用新注册表包住实例化是查不到的（装饰器早已跑完）。"""
        import plugin_api

        registry = plugin_api.default_registry()
        self.assertIn("dsh-memory-sync", registry.plugins)
        self.assertIn("dsh_memory_sync", registry.tools)
        self.assertIn("dsh_memory_status", registry.tools)
        record = registry.plugins["dsh-memory-sync"]
        self.assertEqual(record.capabilities, frozenset({"tools"}))


if __name__ == "__main__":
    unittest.main()
