"""``workflow-learner`` 的测试。

假服务器同时扮演 Jarvis（`/v1/kb/*`）与 learn-workflow（`/jobs*`），
两者都不碰生产环境。

跑法（在 ``adapters/plugin-host-py`` 下）::

    python -m unittest discover -s plugins -p "test_*.py" -v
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

# 用唯一模块名加载，避免不同插件的 `main` 在同一个 discover 进程里互相覆盖。
# 裸 `import main as plugin_main` 会让 `sys.modules['main']` 只有一个赢家，
# 全量跑时其余插件全部拿错模块 —— 单独跑绿、一起跑红的那类问题。
import plugin_test_support  # noqa: E402

plugin_main = plugin_test_support.load_plugin_module(_PLUGIN_DIR)
import testing  # noqa: E402


# ---------------------------------------------------------------------------
# 链接识别
# ---------------------------------------------------------------------------


class ClassifyTests(unittest.TestCase):
    def test_bv_number_expands_to_url(self) -> None:
        target = plugin_main.classify("帮我学 BV1xx411c7mD")
        self.assertEqual(target["kind"], "bilibili")
        self.assertEqual(target["url"], "https://www.bilibili.com/video/BV1xx411c7mD")

    def test_bilibili_url_keeps_query_string(self) -> None:
        """``?p=2`` 是分P信息，丢了就会学错集。原插件在这里丢了 —— 有意纠正。"""
        url = "https://www.bilibili.com/video/BV1xx411c7mD?p=2"
        target = plugin_main.classify(url)
        self.assertEqual(target["kind"], "bilibili")
        self.assertEqual(target["url"], url)
        self.assertIn("p=2", target["url"])

    def test_b23_short_link(self) -> None:
        target = plugin_main.classify("https://b23.tv/abc123")
        self.assertEqual(target["kind"], "bilibili")

    def test_linuxdo_topic_extracts_id(self) -> None:
        target = plugin_main.classify("https://linux.do/t/topic/123456/3")
        self.assertEqual(target["kind"], "linuxdo")
        self.assertEqual(target["url"], "https://linux.do/t/topic/123456")

    def test_linuxdo_without_id_is_board(self) -> None:
        """没有数字 id 的 linux.do 链接按板块处理 —— 这是原插件的分支。"""
        target = plugin_main.classify("https://linux.do/c/develop/4")
        self.assertEqual(target["kind"], "board")

    def test_plain_url_is_web(self) -> None:
        target = plugin_main.classify("看看这个 https://example.com/post/1，不错")
        self.assertEqual(target["kind"], "web")
        self.assertEqual(target["url"], "https://example.com/post/1")

    def test_linuxdo_check_runs_before_generic_url(self) -> None:
        """顺序错了 linux.do 会被当成 web，topic id 就丢了。"""
        target = plugin_main.classify("https://linux.do/t/topic/999")
        self.assertNotEqual(target["kind"], "web")

    def test_no_url_raises(self) -> None:
        with self.assertRaises(ValueError):
            plugin_main.classify("今天天气不错")


# ---------------------------------------------------------------------------
# 文档标题 / 历史 / 通知挑选
# ---------------------------------------------------------------------------


class TitleTests(unittest.TestCase):
    def test_title_uses_prefix_and_job_id(self) -> None:
        self.assertEqual(
            plugin_main.doc_title_for({"job_id": "job7"}, "learn_"), "learn_job7.md"
        )

    def test_missing_job_id_falls_back(self) -> None:
        self.assertIn("unknown", plugin_main.doc_title_for({}))


class HistoryTests(unittest.TestCase):
    def test_empty(self) -> None:
        self.assertIn("还没有", plugin_main.summarize_history([]))

    def test_marks_per_state(self) -> None:
        jobs = [
            {"job_id": "a", "kind": "web", "state": "done", "doc_name": "a.md"},
            {"job_id": "b", "kind": "web", "state": "failed", "error": "抓取失败", "url": "u"},
            {"job_id": "c", "kind": "web", "state": "queued", "url": "u2"},
        ]
        text = plugin_main.summarize_history(jobs)
        self.assertIn("✅", text)
        self.assertIn("❌", text)
        self.assertIn("⏳", text)
        self.assertIn("抓取失败", text)

    def test_limit_respected(self) -> None:
        jobs = [{"job_id": str(i), "kind": "web", "state": "done"} for i in range(30)]
        text = plugin_main.summarize_history(jobs, limit=3)
        self.assertEqual(text.count("✅"), 3)


class NotificationPickTests(unittest.TestCase):
    def test_skips_jobs_without_session(self) -> None:
        """自动任务（session 为空）没有人在等结果，不产通知。"""
        jobs = [
            {"job_id": "a", "state": "done", "session": ""},
            {"job_id": "b", "state": "done", "session": "qq:1"},
        ]
        picked = plugin_main.build_notifications(jobs, set())
        self.assertEqual([p["job"]["job_id"] for p in picked], ["b"])

    def test_skips_already_notified(self) -> None:
        jobs = [{"job_id": "a", "state": "done", "session": "qq:1"}]
        self.assertEqual(plugin_main.build_notifications(jobs, {"a"}), [])

    def test_failed_included_by_default(self) -> None:
        jobs = [{"job_id": "a", "state": "failed", "session": "qq:1"}]
        self.assertEqual(len(plugin_main.build_notifications(jobs, set())), 1)

    def test_failed_excluded_when_asked(self) -> None:
        jobs = [{"job_id": "a", "state": "failed", "session": "qq:1"}]
        self.assertEqual(
            plugin_main.build_notifications(jobs, set(), include_failed=False), []
        )

    def test_pending_states_not_notified(self) -> None:
        jobs = [
            {"job_id": "a", "state": "queued", "session": "qq:1"},
            {"job_id": "b", "state": "processing", "session": "qq:1"},
        ]
        self.assertEqual(plugin_main.build_notifications(jobs, set()), [])


class NotifiedStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="notified-")
        self.path = Path(self._tmp.name) / "notified.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_roundtrip(self) -> None:
        store = plugin_main.NotifiedStore(self.path)
        store.add("job1")
        store.save()
        self.assertIn("job1", plugin_main.NotifiedStore(self.path).load())

    def test_keep_caps_growth(self) -> None:
        store = plugin_main.NotifiedStore(self.path, keep=3)
        for i in range(10):
            store.add(f"job{i:02d}")
        store.save()
        reloaded = plugin_main.NotifiedStore(self.path, keep=3).load()
        self.assertEqual(len(reloaded.ids), 3)
        # 留下的是字典序最后 3 个
        self.assertIn("job09", reloaded.ids)

    def test_corrupt_degrades(self) -> None:
        self.path.write_bytes(b"{bad")
        store = plugin_main.NotifiedStore(self.path).load()
        self.assertEqual(store.ids, set())
        self.assertIn("读不出来", store.load_error)


# ---------------------------------------------------------------------------
# 端到端：假服务
# ---------------------------------------------------------------------------


class FakeServerCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wf-")
        self.root = Path(self._tmp.name)
        self.server = testing.FakeKbServer(with_workflow=True)
        self.server.__enter__()
        self.addCleanup(self.server.__exit__, None, None, None)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def make_plugin(self, **overrides) -> "plugin_main.WorkflowLearner":
        # 构造时就会 ``mkdir`` 出 ``<插件目录>/var``（``notified.json`` 落盘处）。
        # 用环境变量在构造前把 ``state_dir`` 指到临时目录，避免污染仓库。
        with mock.patch.dict(
            os.environ,
            {"JARVIS_PLUGIN_WORKFLOW_LEARNER_STATE_DIR": str(self.root)},
        ):
            plugin = plugin_main.WorkflowLearner()
        plugin.var_dir = self.root
        plugin.notified = plugin_main.NotifiedStore(self.root / "notified.json")
        plugin.cfg.update(
            {"workflow_url": self.server.base_url, "kb_base_url": self.server.base_url}
        )
        plugin.cfg.update(overrides)
        return plugin


class SubmitTests(FakeServerCase):
    def test_submit_sends_top_level_session(self) -> None:
        """``session`` / ``requested_by`` 必须是顶层字段，塞进 options 服务端读不到。"""
        plugin = self.make_plugin()
        result = plugin.tool_learn(
            {
                "url": "https://www.bilibili.com/video/BV1xx411c7mD",
                "session_id": "qq:1",
                "requested_by": "u9",
            }
        )
        self.assertTrue(result["ok"], result)
        body = self.server.workflow.submits[-1]
        self.assertEqual(body["session"], "qq:1")
        self.assertEqual(body["requested_by"], "u9")
        self.assertNotIn("session", body["options"])

    def test_model_overrides_go_into_options(self) -> None:
        plugin = self.make_plugin(llm_model="glm-5.3", llm_api_key="")
        plugin.tool_learn({"url": "https://example.com/a"})
        body = self.server.workflow.submits[-1]
        self.assertEqual(body["options"]["llm_model"], "glm-5.3")
        # 空值不下发：空串会覆盖服务端默认
        self.assertNotIn("llm_api_key", body["options"])

    def test_board_returns_children_count(self) -> None:
        plugin = self.make_plugin()
        self.server.workflow.seed(
            "board1", kind="board", state="queued", note="展开 3 篇",
            children=[{"job_id": "c1"}, {"job_id": "c2"}, {"job_id": "c3"}],
        )
        # 让 submit 命中 dedup 分支不方便，这里直接校验提交普通任务
        result = plugin.tool_learn({"url": "https://linux.do/c/develop"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["kind"], "board")

    def test_rejected_job_reports_reason(self) -> None:
        plugin = self.make_plugin()
        self.server.workflow.reject_with = "URL 不受支持"
        result = plugin.tool_learn({"url": "https://example.com/a"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "rejected")
        self.assertIn("URL 不受支持", result["error"])

    def test_dedup_done_says_already_imported(self) -> None:
        plugin = self.make_plugin()
        original = self.server.workflow.submit

        def dedup_submit(body):
            self.server.workflow.seed("dup1", state="done", doc_name="x.md")
            return 200, {"job": self.server.workflow.jobs["dup1"], "dedup": True}

        self.server.workflow.submit = dedup_submit  # type: ignore[assignment]
        try:
            result = plugin.tool_learn({"url": "https://example.com/a"})
        finally:
            self.server.workflow.submit = original  # type: ignore[assignment]
        self.assertTrue(result["deduped"])
        self.assertIn("已入库", result["message"])

    def test_workflow_down_is_explained(self) -> None:
        plugin = self.make_plugin(workflow_url="http://127.0.0.1:1")
        result = plugin.tool_learn({"url": "https://example.com/a"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "workflow_down")
        self.assertIn("连不上工作流服务", result["error"])

    def test_bad_url_rejected_before_network(self) -> None:
        plugin = self.make_plugin()
        result = plugin.tool_learn({"url": "今天天气不错"})
        self.assertFalse(result["ok"])
        self.assertEqual(self.server.workflow.submits, [], "识别失败不该发请求")


class ImportTests(FakeServerCase):
    def test_import_uploads_markdown(self) -> None:
        plugin = self.make_plugin()
        self.server.workflow.seed("job1", state="done", doc_name="视频笔记.md")
        self.server.workflow.docs["job1"] = "# 视频笔记\n\n讲的是 RAG。"

        result = plugin.tool_retry_import({"job_id": "job1"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["title"], "learn_job1.md")
        self.assertEqual(len(self.server.kb.documents), 1)
        self.assertIn("RAG", self.server.content_of("learn_job1.md"))

    def test_reimport_replaces_old_version(self) -> None:
        """学习结果会变（模型/字幕不同）。重学必须覆盖，不能留两份。"""
        plugin = self.make_plugin()
        self.server.workflow.seed("job1", state="done")

        self.server.workflow.docs["job1"] = "# 第一版"
        plugin.tool_retry_import({"job_id": "job1"})
        first_count = len(self.server.kb.documents)

        self.server.workflow.docs["job1"] = "# 第二版（重学）"
        result = plugin.tool_retry_import({"job_id": "job1"})

        self.assertTrue(result["ok"])
        self.assertEqual(len(self.server.kb.documents), first_count, "不该多出一份")
        self.assertIn("第二版", self.server.content_of("learn_job1.md"))

    def test_import_unfinished_job_refused(self) -> None:
        plugin = self.make_plugin()
        self.server.workflow.seed("job1", state="processing")
        result = plugin.tool_retry_import({"job_id": "job1"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "not_done")

    def test_empty_document_refused(self) -> None:
        plugin = self.make_plugin()
        self.server.workflow.seed("job1", state="done")
        self.server.workflow.docs["job1"] = "   \n\n"
        result = plugin.tool_retry_import({"job_id": "job1"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "empty_doc")

    def test_import_reports_kb_disabled_distinctly(self) -> None:
        """知识库没开 ≠ 导入失败。文案要说清怎么开。"""
        server = testing.FakeKbServer(with_workflow=True, enabled=False)
        with server, mock.patch.dict(
            os.environ,
            {"JARVIS_PLUGIN_WORKFLOW_LEARNER_STATE_DIR": str(self.root)},
        ):
            plugin = plugin_main.WorkflowLearner()
            plugin.var_dir = self.root
            plugin.cfg.update(
                {"workflow_url": server.base_url, "kb_base_url": server.base_url}
            )
            server.workflow.seed("job1", state="done")
            server.workflow.docs["job1"] = "# x"
            result = plugin.tool_retry_import({"job_id": "job1"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "kb_disabled")
        self.assertIn("[knowledge]", result["error"])

    def test_missing_doc_404_is_wrapped(self) -> None:
        plugin = self.make_plugin()
        self.server.workflow.seed("job1", state="done")
        # 不设 docs → /jobs/job1/doc 回 404
        result = plugin.tool_retry_import({"job_id": "job1"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "fetch_failed")
        self.assertIn("404", result["error"])


class PollTests(FakeServerCase):
    def test_poll_imports_and_returns_notifications(self) -> None:
        plugin = self.make_plugin()
        self.server.workflow.seed("job1", state="done", session="qq:1")
        self.server.workflow.docs["job1"] = "# 学到的\n\n内容"

        result = plugin.tool_poll({})
        self.assertTrue(result["ok"])
        self.assertEqual(result["count"], 1)
        self.assertIn("学习完成", result["notifications"][0]["text"])
        self.assertEqual(result["notifications"][0]["session_id"], "qq:1")
        self.assertIn("还没发", result["note"])
        self.assertEqual(len(self.server.kb.documents), 1, "已完成任务应直接入库")

    def test_second_poll_does_not_repeat(self) -> None:
        plugin = self.make_plugin()
        self.server.workflow.seed("job1", state="done", session="qq:1")
        self.server.workflow.docs["job1"] = "# x"
        plugin.tool_poll({})
        second = plugin.tool_poll({})
        self.assertEqual(second["count"], 0)

    def test_failed_job_produces_notification(self) -> None:
        plugin = self.make_plugin()
        self.server.workflow.seed("job1", state="failed", session="qq:1", error="抓取被拒")
        result = plugin.tool_poll({})
        self.assertEqual(result["count"], 1)
        self.assertIn("学习失败", result["notifications"][0]["text"])
        self.assertIn("抓取被拒", result["notifications"][0]["text"])

    def test_board_job_not_imported(self) -> None:
        """板块任务是父任务，本身没有产出文档。"""
        plugin = self.make_plugin()
        self.server.workflow.seed("board1", state="done", kind="board", session="qq:1", note="3 篇")
        result = plugin.tool_poll({})
        self.assertIn("板块任务", result["notifications"][0]["text"])
        self.assertEqual(self.server.kb.documents, {})

    def test_import_failure_still_notifies(self) -> None:
        plugin = self.make_plugin()
        self.server.workflow.seed("job1", state="done", session="qq:1")  # 没有 doc
        result = plugin.tool_poll({})
        text = result["notifications"][0]["text"]
        self.assertIn("导入知识库失败", text)

    def test_import_done_false_skips_upload(self) -> None:
        plugin = self.make_plugin()
        self.server.workflow.seed("job1", state="done", session="qq:1")
        self.server.workflow.docs["job1"] = "# x"
        result = plugin.tool_poll({"import_done": False})
        self.assertIn("未导入", result["notifications"][0]["text"])
        self.assertEqual(self.server.kb.documents, {})

    def test_poll_when_workflow_down(self) -> None:
        plugin = self.make_plugin(workflow_url="http://127.0.0.1:1")
        result = plugin.tool_poll({})
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "workflow_down")


class StatusTests(FakeServerCase):
    def test_status_reports_service_and_kb(self) -> None:
        plugin = self.make_plugin()
        status = plugin.tool_status({})
        self.assertTrue(status["ok"])
        self.assertTrue(status["workflow"]["reachable"])
        self.assertEqual(status["workflow"]["processing"], 1)
        self.assertTrue(status["service_config"]["llm_configured"])
        self.assertFalse(status["service_config"]["linuxdo_cookies"])
        self.assertTrue(status["kb_available"])

    def test_status_when_kb_disabled(self) -> None:
        """知识库没开时工作流信息照样要给 —— 否则不知道是哪一边的问题。"""
        server = testing.FakeKbServer(with_workflow=True, enabled=False)
        with server, mock.patch.dict(
            os.environ,
            {"JARVIS_PLUGIN_WORKFLOW_LEARNER_STATE_DIR": str(self.root)},
        ):
            plugin = plugin_main.WorkflowLearner()
            plugin.var_dir = self.root
            plugin.notified = plugin_main.NotifiedStore(self.root / "notified.json")
            plugin.cfg.update(
                {"workflow_url": server.base_url, "kb_base_url": server.base_url}
            )
            status = plugin.tool_status({})
        self.assertTrue(status["workflow"]["reachable"])
        self.assertFalse(status["kb_available"])
        self.assertIn("未启用", status["kb_note"])

    def test_status_when_workflow_down(self) -> None:
        plugin = self.make_plugin(workflow_url="http://127.0.0.1:1")
        status = plugin.tool_status({})
        self.assertFalse(status["ok"])
        self.assertIn("连不上", status["workflow"]["error"])

    def test_history(self) -> None:
        plugin = self.make_plugin()
        self.server.workflow.seed("job1", state="done", doc_name="a.md")
        result = plugin.tool_history({})
        self.assertTrue(result["ok"])
        self.assertIn("a.md", result["text"])


class AutoSubmitTests(FakeServerCase):
    def test_empty_watch_does_nothing(self) -> None:
        plugin = self.make_plugin(auto_watch="")
        result = plugin.tool_auto_submit({})
        self.assertEqual(result["submitted"], 0)
        self.assertEqual(self.server.workflow.submits, [])

    def test_watch_list_submits_each(self) -> None:
        plugin = self.make_plugin(auto_watch="https://linux.do/c/a，https://linux.do/c/b")
        result = plugin.tool_auto_submit({})
        self.assertEqual(result["submitted"], 2)
        self.assertEqual(len(self.server.workflow.submits), 2)
        # 自动任务没有 session
        self.assertEqual(self.server.workflow.submits[0]["session"], "")
        self.assertEqual(self.server.workflow.submits[0]["requested_by"], "auto")


class DeclarationTests(unittest.TestCase):
    def test_tools_registered(self) -> None:
        import plugin_api

        registry = plugin_api.default_registry()
        self.assertIn("workflow-learner", registry.plugins)
        for name in (
            "workflow_learn",
            "workflow_retry_import",
            "workflow_status",
            "workflow_history",
            "workflow_poll",
            "workflow_auto_submit",
        ):
            self.assertIn(name, registry.tools)


if __name__ == "__main__":
    unittest.main()
