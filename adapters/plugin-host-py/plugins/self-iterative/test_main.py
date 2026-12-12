"""self-iterative 的单元测试。

七块：

1. 白名单 —— 合并、去重、空名单拒绝、关闭白名单放行
2. 路径安全 —— `safe_join` 挡住逃逸、非文本文件被拒
3. diff —— 统一格式、无改动返回空串、增删行统计
4. 读文件 —— 行号、超限拒绝、非 UTF-8 拒绝
5. 列目录 —— 跳过 `__pycache__` 与隐藏目录、带大小
6. 提案与落盘 —— **dry_run 默认不写**、基线不一致拒绝、备份、原子替换
7. 工具层 —— 权限拒绝、端到端提案→审→落盘

全部用临时目录，不碰真实插件文件。
"""

from __future__ import annotations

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
import plugin_test_support as sup  # noqa: E402

si = sup.load_plugin_module(HERE, alias="self_iterative")


class WhitelistTest(unittest.TestCase):
    def test_list_input(self):
        self.assertEqual(si.merge_whitelist(["a", " b ", "", None]), ["a", "b"])

    def test_string_input(self):
        self.assertEqual(si.merge_whitelist("a,b，c d"), ["a", "b", "c", "d"])

    def test_merge_admins(self):
        self.assertEqual(si.merge_whitelist(["a"], ["b", "a"]), ["a", "b"])

    def test_empty(self):
        self.assertEqual(si.merge_whitelist(None), [])
        self.assertEqual(si.merge_whitelist(""), [])

    def test_bad_input(self):
        self.assertEqual(si.merge_whitelist(42), [])


class PermissionTest(unittest.TestCase):
    def test_allowed(self):
        ok, reason = si.check_permission("1", whitelist=["1"])
        self.assertTrue(ok)
        self.assertEqual(reason, "")

    def test_denied_not_in_list(self):
        ok, reason = si.check_permission("2", whitelist=["1"])
        self.assertFalse(ok)
        self.assertIn("没有最高权限", reason)

    def test_empty_whitelist_denies(self):
        """空名单必须拒绝 —— 空配置不能等于「谁都能改代码」。"""
        ok, reason = si.check_permission("1", whitelist=[])
        self.assertFalse(ok)
        self.assertIn("白名单为空", reason)

    def test_missing_user_id_denies(self):
        ok, reason = si.check_permission("", whitelist=["1"])
        self.assertFalse(ok)
        self.assertIn("拿不到发送者", reason)

    def test_disabled_whitelist_allows_all(self):
        ok, _ = si.check_permission("", whitelist=[], enabled=False)
        self.assertTrue(ok)


class SafeJoinTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "plugin"
        self.root.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_normal(self):
        got = si.safe_join(self.root, "main.py")
        self.assertEqual(got, (self.root / "main.py").resolve())

    def test_nested(self):
        got = si.safe_join(self.root, "a/b.py")
        self.assertTrue(str(got).endswith("b.py"))

    def test_escape_rejected(self):
        for evil in ("../x.py", "../../x.py", "a/../../x.py"):
            with self.subTest(evil=evil):
                with self.assertRaises(ValueError):
                    si.safe_join(self.root, evil)

    def test_absolute_escape_rejected(self):
        with self.assertRaises(ValueError):
            si.safe_join(self.root, "/etc/passwd")

    def test_empty_rejected(self):
        with self.assertRaises(ValueError):
            si.safe_join(self.root, "")
        with self.assertRaises(ValueError):
            si.safe_join(self.root, "   ")


class TextFileTest(unittest.TestCase):
    def test_known_suffixes(self):
        for name in ("main.py", "plugin.toml", "README.md", "a.json", "b.yaml"):
            with self.subTest(name=name):
                self.assertTrue(si.is_text_file(name))

    def test_unknown_suffix(self):
        for name in ("a.pyc", "b.exe", "c.png", "d.bin"):
            with self.subTest(name=name):
                self.assertFalse(si.is_text_file(name))

    def test_dotfile(self):
        self.assertTrue(si.is_text_file(".gitignore"))


class DiffTest(unittest.TestCase):
    def test_no_change(self):
        self.assertEqual(si.make_diff("a\nb\n", "a\nb\n"), "")

    def test_add_line(self):
        diff = si.make_diff("a\n", "a\nb\n", path="x.py")
        self.assertIn("--- a/x.py", diff)
        self.assertIn("+++ b/x.py", diff)
        self.assertIn("+b", diff)

    def test_remove_line(self):
        diff = si.make_diff("a\nb\n", "a\n", path="x.py")
        self.assertIn("-b", diff)

    def test_stats(self):
        stats = si.count_diff_lines(si.make_diff("a\nb\n", "a\nc\n"))
        self.assertEqual(stats["added"], 1)
        self.assertEqual(stats["removed"], 1)

    def test_stats_ignores_headers(self):
        stats = si.count_diff_lines("--- a\n+++ b\n+x\n")
        self.assertEqual(stats["added"], 1)
        self.assertEqual(stats["removed"], 0)

    def test_empty_stats(self):
        self.assertEqual(si.count_diff_lines(""), {"added": 0, "removed": 0})

    def test_content_hash_stable(self):
        self.assertEqual(si.content_hash("abc"), si.content_hash("abc"))
        self.assertNotEqual(si.content_hash("abc"), si.content_hash("abd"))


class ReadFileTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_numbering(self):
        path = self.root / "a.py"
        path.write_bytes("x = 1\ny = 2\n".encode("utf-8"))
        result = si.read_text_file(path)
        self.assertTrue(result["ok"])
        self.assertEqual(result["lines"], 2)
        self.assertIn("1\tx = 1", result["display"])

    def test_no_numbering(self):
        path = self.root / "a.py"
        path.write_bytes(b"x = 1\n")
        result = si.read_text_file(path, numbering=False)
        self.assertEqual(result["display"], "x = 1\n")

    def test_too_large(self):
        path = self.root / "big.py"
        path.write_bytes(b"x" * 100)
        result = si.read_text_file(path, max_bytes=10)
        self.assertFalse(result["ok"])
        self.assertIn("超过单次读取上限", result["reason"])

    def test_not_utf8(self):
        path = self.root / "bin.txt"
        path.write_bytes(b"\xff\xfe\x00")
        result = si.read_text_file(path)
        self.assertFalse(result["ok"])
        self.assertIn("UTF-8", result["reason"])

    def test_missing(self):
        result = si.read_text_file(self.root / "nope.py")
        self.assertFalse(result["ok"])


class ListFilesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "p"
        self.root.mkdir()
        (self.root / "main.py").write_bytes(b"x")
        (self.root / "plugin.toml").write_bytes(b"y")
        (self.root / "__pycache__").mkdir()
        (self.root / "__pycache__" / "junk.pyc").write_bytes(b"z")
        (self.root / ".git").mkdir()
        (self.root / ".git" / "config").write_bytes(b"w")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_skips_cache_and_hidden(self):
        result = si.list_files(self.root)
        paths = {item["path"] for item in result["items"]}
        self.assertEqual(paths, {"main.py", "plugin.toml"})

    def test_marks_text(self):
        result = si.list_files(self.root)
        types = {item["path"]: item["text"] for item in result["items"]}
        self.assertTrue(types["main.py"])
        self.assertTrue(types["plugin.toml"])

    def test_limit(self):
        result = si.list_files(self.root, limit=1)
        self.assertEqual(result["count"], 1)
        self.assertTrue(result["truncated"])

    def test_missing_dir(self):
        result = si.list_files(self.root / "nope")
        self.assertFalse(result["ok"])


class TailLinesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "app.log"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_tail(self):
        self.path.write_bytes("\n".join(f"line{i}" for i in range(1, 11)).encode("utf-8"))
        result = si.tail_lines(self.path, lines=3)
        self.assertTrue(result["ok"])
        self.assertEqual(result["returned"], 3)
        self.assertIn("line10", result["text"])
        self.assertNotIn("line7", result["text"])

    def test_more_lines_than_file(self):
        self.path.write_bytes(b"a\nb")
        result = si.tail_lines(self.path, lines=100)
        self.assertEqual(result["returned"], 2)

    def test_clamps(self):
        self.path.write_bytes(b"a")
        self.assertEqual(si.tail_lines(self.path, lines=0)["returned"], 1)

    def test_missing(self):
        result = si.tail_lines(self.path, lines=5)
        self.assertFalse(result["ok"])


class ApplyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.plugin_dir = self.root / "demo"
        self.plugin_dir.mkdir()
        self.target = self.plugin_dir / "main.py"
        self.original = "x = 1\n"
        self.target.write_bytes(self.original.encode("utf-8"))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _proposal(self, new: str = "x = 2\n", *, base: str | None = None) -> "si.ChangeProposal":
        return si.ChangeProposal(
            change_id="C1",
            plugin_name="demo",
            file_path="main.py",
            old_content=self.original,
            new_content=new,
            base_hash=si.content_hash(self.original if base is None else base),
        )

    def test_dry_run_does_not_write(self):
        result = si.apply_proposal(self._proposal(), plugins_root=self.root)
        self.assertTrue(result["ok"])
        self.assertFalse(result["applied"])
        self.assertTrue(result["dry_run"])
        self.assertEqual(self.target.read_bytes().decode("utf-8"), self.original)

    def test_apply_writes(self):
        result = si.apply_proposal(self._proposal(), plugins_root=self.root, dry_run=False)
        self.assertTrue(result["ok"])
        self.assertTrue(result["applied"])
        self.assertEqual(self.target.read_bytes().decode("utf-8"), "x = 2\n")

    def test_apply_backs_up(self):
        result = si.apply_proposal(self._proposal(), plugins_root=self.root, dry_run=False)
        self.assertTrue(result["backup_path"])
        backup = Path(result["backup_path"])
        self.assertTrue(backup.is_file())
        self.assertEqual(backup.read_bytes().decode("utf-8"), self.original)

    def test_apply_without_backup(self):
        result = si.apply_proposal(
            self._proposal(), plugins_root=self.root, dry_run=False, backup=False
        )
        self.assertTrue(result["applied"])
        self.assertEqual(result["backup_path"], "")

    def test_baseline_mismatch_rejected(self):
        """提案之后文件被别人改了 —— 必须拒绝，不能覆盖别人的改动。"""
        self.target.write_bytes("x = 999\n".encode("utf-8"))
        result = si.apply_proposal(self._proposal(), plugins_root=self.root, dry_run=False)
        self.assertFalse(result["ok"])
        self.assertIn("基线不一致", result["reason"])
        self.assertEqual(self.target.read_bytes().decode("utf-8"), "x = 999\n")

    def test_empty_base_hash_allows(self):
        proposal = self._proposal()
        proposal.base_hash = ""
        result = si.apply_proposal(proposal, plugins_root=self.root, dry_run=False)
        self.assertTrue(result["applied"])

    def test_missing_target_rejected(self):
        proposal = self._proposal()
        proposal.file_path = "nope.py"
        result = si.apply_proposal(proposal, plugins_root=self.root, dry_run=False)
        self.assertFalse(result["ok"])
        self.assertIn("不存在", result["reason"])

    def test_escape_rejected(self):
        proposal = self._proposal()
        proposal.file_path = "../../evil.py"
        result = si.apply_proposal(proposal, plugins_root=self.root, dry_run=False)
        self.assertFalse(result["ok"])
        self.assertIn("逃出", result["reason"])

    def test_non_text_rejected(self):
        binary = self.plugin_dir / "a.bin"
        binary.write_bytes(b"\x00")
        proposal = self._proposal()
        proposal.file_path = "a.bin"
        result = si.apply_proposal(proposal, plugins_root=self.root, dry_run=False)
        self.assertFalse(result["ok"])
        self.assertIn("非文本", result["reason"])

    def test_non_utf8_target_rejected(self):
        self.target.write_bytes(b"\xff\xfe")
        result = si.apply_proposal(self._proposal(), plugins_root=self.root, dry_run=False)
        self.assertFalse(result["ok"])
        self.assertIn("UTF-8", result["reason"])

    def test_no_tmp_left_behind(self):
        si.apply_proposal(self._proposal(), plugins_root=self.root, dry_run=False)
        names = [p.name for p in self.plugin_dir.iterdir()]
        self.assertNotIn("main.py.tmp", names)


class ChangeStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.pending = Path(self.tmp.name) / "pending"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _proposal(self, change_id: str = "C1") -> "si.ChangeProposal":
        return si.ChangeProposal(
            change_id=change_id,
            plugin_name="demo",
            file_path="main.py",
            old_content="a\n",
            new_content="b\n",
            base_hash="h",
        )

    def test_add_and_get(self):
        store = si.ChangeStore()
        store.add(self._proposal())
        self.assertIsNotNone(store.get("C1"))

    def test_remove(self):
        store = si.ChangeStore()
        store.add(self._proposal())
        self.assertTrue(store.remove("C1"))
        self.assertFalse(store.remove("C1"))

    def test_listing(self):
        store = si.ChangeStore()
        store.add(self._proposal("C1"))
        store.add(self._proposal("C2"))
        items = store.listing()
        self.assertEqual(len(items), 2)
        self.assertIn("stats", items[0])

    def test_persist_and_reload(self):
        store = si.ChangeStore(self.pending)
        store.add(self._proposal())
        again = si.ChangeStore(self.pending)
        self.assertIsNotNone(again.get("C1"))

    def test_discard_removes_file(self):
        store = si.ChangeStore(self.pending)
        store.add(self._proposal())
        self.assertTrue((self.pending / "C1.json").is_file())
        store.remove("C1")
        self.assertFalse((self.pending / "C1.json").is_file())

    def test_load_missing_dir(self):
        self.assertEqual(si.ChangeStore(self.pending).load(), 0)

    def test_load_bad_json_skipped(self):
        self.pending.mkdir(parents=True)
        (self.pending / "Cbad.json").write_bytes(b"not json")
        self.assertEqual(si.ChangeStore(self.pending).load(), 0)

    def test_proposal_from_dict_garbage(self):
        for value in (None, [], "x", {"change_id": "C1"}):
            with self.subTest(value=value):
                self.assertIsNone(si.ChangeProposal.from_dict(value))

    def test_new_change_id_unique(self):
        ids = {si.new_change_id(salt="x") for _ in range(5)}
        self.assertEqual(len(ids), 5)


class PluginTest(unittest.TestCase):
    def setUp(self) -> None:
        platform_api.reset_client()
        self.shell = sup.activate(si)
        self.plugin = self.shell.instance

        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.plugin_dir = self.root / "demo"
        self.plugin_dir.mkdir()
        self.target = self.plugin_dir / "main.py"
        self.target.write_bytes("x = 1\n".encode("utf-8"))
        (self.plugin_dir / "README.md").write_bytes("说明\n".encode("utf-8"))

        self.plugin.plugins_root = self.root
        self.plugin.enable_whitelist = True
        self.plugin.whitelist = ["boss"]
        self.plugin.store = si.ChangeStore()
        self.plugin.log_path = self.root / "app.log"
        self.plugin.log_path.write_bytes(b"line1\nline2\nline3\n")

    def tearDown(self) -> None:
        self.tmp.cleanup()
        platform_api.reset_client()

    def test_tools_registered(self):
        for expected in (
            "iter_read_file",
            "iter_list_files",
            "iter_list_plugins",
            "iter_check_logs",
            "iter_propose_change",
            "iter_list_changes",
            "iter_discard_change",
            "iter_apply_change",
            "iter_capabilities",
        ):
            self.assertIn(expected, self.shell.tool_names())

    def test_permission_denied(self):
        result = self.shell.call(
            "iter_read_file", {"plugin_name": "demo", "file_path": "main.py", "user_id": "stranger"}
        )
        self.assertFalse(result["ok"])
        self.assertTrue(result["denied"])

    def test_permission_denied_without_user(self):
        result = self.shell.call("iter_list_changes", {})
        self.assertFalse(result["ok"])
        self.assertTrue(result["denied"])

    def test_read_file(self):
        result = self.shell.call(
            "iter_read_file", {"plugin_name": "demo", "file_path": "main.py", "user_id": "boss"}
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["content"], "x = 1\n")
        self.assertIn("1\tx = 1", result["display"])

    def test_read_escapes_rejected(self):
        result = self.shell.call(
            "iter_read_file",
            {"plugin_name": "demo", "file_path": "../../etc/passwd", "user_id": "boss"},
        )
        self.assertFalse(result["ok"])

    def test_read_non_text_rejected(self):
        (self.plugin_dir / "a.bin").write_bytes(b"\x00")
        result = self.shell.call(
            "iter_read_file", {"plugin_name": "demo", "file_path": "a.bin", "user_id": "boss"}
        )
        self.assertFalse(result["ok"])

    def test_list_files(self):
        result = self.shell.call(
            "iter_list_files", {"plugin_name": "demo", "user_id": "boss"}
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["count"], 2)

    def test_list_plugins(self):
        result = self.shell.call("iter_list_plugins", {"user_id": "boss"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["count"], 1)
        self.assertTrue(result["plugins"][0]["has_main"])

    def test_check_logs(self):
        result = self.shell.call("iter_check_logs", {"lines": 2, "user_id": "boss"})
        self.assertTrue(result["ok"])
        self.assertIn("line3", result["text"])
        self.assertNotIn("line1", result["text"])
        self.assertIn("host.stream_logs", result["missing"])

    def test_check_logs_without_path(self):
        self.plugin.log_path = None
        result = self.shell.call("iter_check_logs", {"user_id": "boss"})
        self.assertFalse(result["ok"])
        self.assertIn("host.stream_logs", result["missing"])

    def test_propose_change(self):
        result = self.shell.call(
            "iter_propose_change",
            {
                "plugin_name": "demo",
                "file_path": "main.py",
                "new_content": "x = 2\n",
                "user_id": "boss",
                "note": "改成 2",
            },
        )
        self.assertTrue(result["ok"])
        self.assertIn("+x = 2", result["diff"])
        self.assertEqual(result["stats"], {"added": 1, "removed": 1})
        # 提案阶段绝不能碰文件
        self.assertEqual(self.target.read_bytes().decode("utf-8"), "x = 1\n")

    def test_propose_no_change(self):
        result = self.shell.call(
            "iter_propose_change",
            {"plugin_name": "demo", "file_path": "main.py", "new_content": "x = 1\n", "user_id": "boss"},
        )
        self.assertFalse(result["ok"])
        self.assertIn("没有改动", result["error"])

    def test_propose_missing_file(self):
        result = self.shell.call(
            "iter_propose_change",
            {"plugin_name": "demo", "file_path": "nope.py", "new_content": "x", "user_id": "boss"},
        )
        self.assertFalse(result["ok"])
        self.assertIn("不存在", result["error"])

    def test_propose_bad_content_type(self):
        result = self.shell.call(
            "iter_propose_change",
            {"plugin_name": "demo", "file_path": "main.py", "new_content": 42, "user_id": "boss"},
        )
        self.assertFalse(result["ok"])

    def _propose(self) -> str:
        result = self.shell.call(
            "iter_propose_change",
            {"plugin_name": "demo", "file_path": "main.py", "new_content": "x = 2\n", "user_id": "boss"},
        )
        return result["change_id"]

    def test_list_changes(self):
        self._propose()
        result = self.shell.call("iter_list_changes", {"user_id": "boss"})
        self.assertEqual(result["count"], 1)

    def test_discard_change(self):
        change_id = self._propose()
        result = self.shell.call("iter_discard_change", {"change_id": change_id, "user_id": "boss"})
        self.assertTrue(result["ok"])
        self.assertEqual(self.shell.call("iter_list_changes", {"user_id": "boss"})["count"], 0)

    def test_discard_unknown(self):
        result = self.shell.call("iter_discard_change", {"change_id": "nope", "user_id": "boss"})
        self.assertFalse(result["ok"])

    def test_apply_defaults_to_dry_run(self):
        """最关键的一条：不传 dry_run 时**绝不能写盘**。"""
        change_id = self._propose()
        result = self.shell.call("iter_apply_change", {"change_id": change_id, "user_id": "boss"})
        self.assertTrue(result["ok"])
        self.assertFalse(result["applied"])
        self.assertTrue(result["dry_run"])
        self.assertEqual(self.target.read_bytes().decode("utf-8"), "x = 1\n")

    def test_apply_with_explicit_false_writes(self):
        change_id = self._propose()
        result = self.shell.call(
            "iter_apply_change", {"change_id": change_id, "dry_run": False, "user_id": "boss"}
        )
        self.assertTrue(result["applied"])
        self.assertEqual(self.target.read_bytes().decode("utf-8"), "x = 2\n")
        self.assertTrue(Path(result["backup_path"]).is_file())

    def test_apply_removes_proposal_after_write(self):
        change_id = self._propose()
        self.shell.call(
            "iter_apply_change", {"change_id": change_id, "dry_run": False, "user_id": "boss"}
        )
        self.assertEqual(self.shell.call("iter_list_changes", {"user_id": "boss"})["count"], 0)

    def test_apply_keeps_proposal_on_dry_run(self):
        change_id = self._propose()
        self.shell.call("iter_apply_change", {"change_id": change_id, "user_id": "boss"})
        self.assertEqual(self.shell.call("iter_list_changes", {"user_id": "boss"})["count"], 1)

    def test_apply_unknown(self):
        result = self.shell.call("iter_apply_change", {"change_id": "nope", "user_id": "boss"})
        self.assertFalse(result["ok"])

    def test_apply_requires_change_id(self):
        result = self.shell.call("iter_apply_change", {"user_id": "boss"})
        self.assertFalse(result["ok"])

    def test_apply_conflict_rejected(self):
        change_id = self._propose()
        self.target.write_bytes("x = 999\n".encode("utf-8"))
        result = self.shell.call(
            "iter_apply_change", {"change_id": change_id, "dry_run": False, "user_id": "boss"}
        )
        self.assertFalse(result["ok"])
        self.assertIn("基线不一致", result["reason"])
        self.assertEqual(self.target.read_bytes().decode("utf-8"), "x = 999\n")

    def test_capabilities(self):
        result = self.shell.call("iter_capabilities", {"user_id": "boss"})
        self.assertTrue(result["ok"])
        self.assertTrue(result["authorized"])
        self.assertIn("host.reload_plugin", result["unimplemented_actions"])
        self.assertEqual(result["required_actions"], [])
        self.assertIn("不自动改文件", result["note"])

    def test_capabilities_unauthorized(self):
        result = self.shell.call("iter_capabilities", {"user_id": "stranger"})
        self.assertFalse(result["authorized"])


class ManifestTest(unittest.TestCase):
    def test_manifest(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_text("utf-8"))
        self.assertEqual(data["status"], "partial")
        self.assertEqual(tuple(data["requires_actions"]), ())
        self.assertIn("whitelist_users", data["config"])


if __name__ == "__main__":
    unittest.main()
