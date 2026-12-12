"""``kb-inbox`` 的测试。

覆盖：文本工具、消息段归一（全部类型 + unknown/skipped 分流）、七类判定、
标题拼装、整理提示词、记录表（短 ID / 回绕 / 状态机 / 判重 / 500 条上限 /
坏文件降级）、提交/审批/处理/回填/拒绝/查询、KB 的 503 / 判重 / 失败。

知识库走**本地回环假服务**（`_shared/testing.py`），通知走 `RecordingClient`，
不发任何外部 HTTP。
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

import kb_client  # noqa: E402
import platform_api  # noqa: E402
import plugin_api  # noqa: E402
import plugin_test_support  # noqa: E402
import testing  # noqa: E402

ki = plugin_test_support.load_plugin_module(_PLUGIN_DIR)


def call(instance, method: str, args: dict | None = None):
    return plugin_api.run_sync(plugin_api.invoke(getattr(instance, method), args or {}))


# ---------------------------------------------------------------------------
# 文本工具
# ---------------------------------------------------------------------------


class TextToolTest(unittest.TestCase):
    def test_extract_urls(self) -> None:
        self.assertEqual(
            ki.extract_urls("看这个 https://a.com/x 和 http://b.cn/y"),
            ["https://a.com/x", "http://b.cn/y"],
        )
        self.assertEqual(ki.extract_urls(""), [])

    def test_extract_urls_keeps_upstream_quirk(self) -> None:
        """原实现的正则是 `https?://[^\\s<>\"'）)]+`，**不含**中文句号。

        所以 `…/y。` 里的句号会被吃进 URL。这是上游行为，逐字保留 ——
        改了会让 `url_ext` 的判定路径与原插件不一致。真去抓的时候
        `_fetch_url` 那边多半会 404，属于已知瑕疵，README 里记了。
        """
        self.assertEqual(ki.extract_urls("看 http://b.cn/y。"), ["http://b.cn/y。"])

    def test_url_ext_ignores_query(self) -> None:
        self.assertEqual(ki.url_ext("https://a.com/doc.pdf?x=1"), "pdf")
        self.assertEqual(ki.url_ext("https://a.com/path"), "")

    def test_is_video_url_by_host(self) -> None:
        self.assertTrue(ki.is_video_url("https://www.bilibili.com/video/BV1xx"))
        self.assertTrue(ki.is_video_url("https://b23.tv/abc"))
        self.assertTrue(ki.is_video_url("https://youtu.be/abc"))

    def test_is_video_url_by_ext(self) -> None:
        self.assertTrue(ki.is_video_url("https://cdn.example.com/a.mp4"))
        self.assertFalse(ki.is_video_url("https://example.com/a.docx"))

    def test_sanitize_filename(self) -> None:
        self.assertEqual(ki.sanitize_filename('a/b\\c:d*e?f"g<h>i|j'), "a_b_c_d_e_f_g_h_i_j")
        self.assertEqual(ki.sanitize_filename("  "), "file")
        self.assertEqual(len(ki.sanitize_filename("x" * 300)), 120)

    def test_html_to_text(self) -> None:
        html = "<script>bad()</script><style>p{}</style><p>正文</p><div>第二段</div>"
        out = ki.html_to_text(html)
        self.assertIn("正文", out)
        self.assertNotIn("bad()", out)
        self.assertNotIn("<p>", out)

    def test_strip_code_fence(self) -> None:
        self.assertEqual(ki.strip_code_fence("```md\n# 标题\n```"), "# 标题")
        self.assertEqual(ki.strip_code_fence("# 标题"), "# 标题")

    def test_strip_code_fence_keeps_inner(self) -> None:
        text = "```\n前面\n```python\nx=1\n```\n后面\n```"
        self.assertEqual(ki.strip_code_fence(text), "前面\n```python\nx=1\n```\n后面")

    def test_parse_target_ext(self) -> None:
        self.assertEqual(ki.parse_target_ext("转成 md"), "md")
        self.assertEqual(ki.parse_target_ext("转成 .txt"), "txt")
        self.assertEqual(ki.parse_target_ext("转成 markdown"), "md")
        self.assertEqual(ki.parse_target_ext("随便"), "")
        self.assertEqual(ki.parse_target_ext("转成 pdf"), "")

    def test_json_card_text(self) -> None:
        raw = '{"meta":{"title":"公告","desc":"内容"},"jumpUrl":"https://a.com"}'
        out = ki.json_card_text(raw)
        self.assertIn("公告", out)
        self.assertIn("https://a.com", out)

    def test_json_card_bad_json(self) -> None:
        self.assertEqual(ki.json_card_text("not json"), "not json")

    def test_json_card_dedup(self) -> None:
        raw = '{"a":{"title":"重复"},"b":{"title":"重复"}}'
        self.assertEqual(ki.json_card_text(raw).count("重复"), 1)


# ---------------------------------------------------------------------------
# 消息段归一
# ---------------------------------------------------------------------------


class NormalizeTest(unittest.TestCase):
    def test_text_and_at(self) -> None:
        snap = ki.normalize_segments(
            [
                {"type": "text", "text": "你好"},
                {"type": "at", "qq": "12345", "name": "小明"},
                {"type": "text", "text": "看这个"},
            ]
        )
        self.assertIn("你好", snap["text"])
        self.assertIn("@小明", snap["text"])

    def test_at_all(self) -> None:
        snap = ki.normalize_segments([{"type": "at", "qq": "all"}])
        self.assertIn("全体成员", snap["text"])

    def test_face(self) -> None:
        snap = ki.normalize_segments([{"type": "face", "id": 14}])
        self.assertIn("[表情:14]", snap["text"])

    def test_image_with_src(self) -> None:
        snap = ki.normalize_segments([{"type": "image", "src": "https://a.com/1.jpg"}])
        self.assertEqual(len(snap["images"]), 1)
        self.assertEqual(snap["images"][0]["src"], "https://a.com/1.jpg")

    def test_image_without_src_goes_to_skipped(self) -> None:
        snap = ki.normalize_segments([{"type": "image"}])
        self.assertEqual(snap["images"], [])
        self.assertTrue(any("没有来源" in s for s in snap["skipped"]))

    def test_record_with_transcript(self) -> None:
        snap = ki.normalize_segments(
            [{"type": "record", "src": "https://a.com/a.silk", "transcript": "今天开会"}]
        )
        self.assertEqual(len(snap["audios"]), 1)
        self.assertIn("[语音]：今天开会", snap["text"])

    def test_record_without_transcript(self) -> None:
        snap = ki.normalize_segments([{"type": "record", "src": "x"}])
        self.assertIn("[语音]", snap["text"])

    def test_video(self) -> None:
        snap = ki.normalize_segments([{"type": "video", "src": "https://a.com/v.mp4"}])
        self.assertEqual(len(snap["videos"]), 1)
        self.assertIn("[视频]", snap["text"])

    def test_file_with_orig_name(self) -> None:
        snap = ki.normalize_segments([{"type": "file", "name": "手册.pdf", "src": "https://a.com/f"}])
        self.assertEqual(snap["files"][0]["orig_name"], "手册.pdf")
        self.assertIn("[文件:手册.pdf]", snap["text"])

    def test_file_without_src(self) -> None:
        snap = ki.normalize_segments([{"type": "file", "name": "a.pdf"}])
        self.assertEqual(snap["files"], [])
        self.assertTrue(any("a.pdf" in s for s in snap["skipped"]))

    def test_forward_with_nodes(self) -> None:
        snap = ki.normalize_segments(
            [
                {
                    "type": "forward",
                    "nodes": [
                        {"sender_id": "1", "nickname": "甲", "time": 1, "text": "第一句"},
                        {"sender_id": "2", "nickname": "乙", "time": 2, "text": "第二句"},
                    ],
                }
            ]
        )
        self.assertTrue(snap["has_forward"])
        self.assertEqual(len(snap["forward_nodes"]), 2)
        self.assertIn("甲", snap["text"])
        self.assertIn("第一句", snap["text"])

    def test_forward_id_only_marks_has_forward(self) -> None:
        snap = ki.normalize_segments([{"type": "forward", "id": "abc"}])
        self.assertTrue(snap["has_forward"])
        self.assertEqual(snap["forward_nodes"], [])

    def test_forward_nodes_capped(self) -> None:
        nodes = [{"sender_id": str(i), "nickname": "n", "text": "x"} for i in range(300)]
        snap = ki.normalize_segments([{"type": "forward", "nodes": nodes}], max_nodes=10)
        self.assertEqual(len(snap["forward_nodes"]), 10)

    def test_json_card(self) -> None:
        snap = ki.normalize_segments(
            [{"type": "json_card", "data": '{"title":"公告","jumpUrl":"https://a.com"}'}]
        )
        self.assertIn("[卡片]", snap["text"])
        self.assertIn("公告", snap["text"])

    def test_share(self) -> None:
        snap = ki.normalize_segments(
            [{"type": "share", "title": "标题", "content": "摘要", "url": "https://a.com"}]
        )
        self.assertIn("[链接分享] 标题", snap["text"])
        self.assertIn("https://a.com", snap["text"])

    def test_music_and_location(self) -> None:
        snap = ki.normalize_segments(
            [{"type": "music", "title": "歌", "url": "u"}, {"type": "location", "title": "家", "content": "地址"}]
        )
        self.assertIn("[音乐:歌]", snap["text"])
        self.assertIn("[位置] 家", snap["text"])

    def test_nested_reply_folds(self) -> None:
        snap = ki.normalize_segments(
            [{"type": "reply", "id": "88", "chain": [{"type": "text", "text": "被引用的"}]}]
        )
        self.assertIn("[嵌套引用88]", snap["text"])
        self.assertIn("被引用的", snap["text"])

    def test_unknown_types_are_recorded_not_rendered(self) -> None:
        snap = ki.normalize_segments(
            [{"type": "poke"}, {"type": "dice"}, {"type": "rps"}, {"type": "contact"}]
        )
        self.assertIn("戳一戳", snap["unknown"])
        self.assertIn("骰子", snap["unknown"])
        self.assertIn("猜拳", snap["unknown"])
        self.assertIn("名片", snap["unknown"])
        self.assertEqual(snap["text"], "")

    def test_unknown_type_name(self) -> None:
        snap = ki.normalize_segments([{"type": "mystery"}])
        self.assertTrue(any("mystery" in s for s in snap["unknown"]))

    def test_non_mapping_segment(self) -> None:
        snap = ki.normalize_segments(["字符串", 3, None])
        self.assertEqual(len(snap["unknown"]), 3)

    def test_skipped_and_unknown_are_separate(self) -> None:
        """两个桶分开：前者「认识但取不到」，后者「不认识」。"""
        snap = ki.normalize_segments([{"type": "image"}, {"type": "poke"}])
        self.assertTrue(snap["skipped"])
        self.assertTrue(snap["unknown"])
        self.assertNotIn("戳一戳", snap["skipped"])


# ---------------------------------------------------------------------------
# 分类
# ---------------------------------------------------------------------------


class ClassifyTest(unittest.TestCase):
    def test_forward_first(self) -> None:
        snap = ki.normalize_segments(
            [{"type": "forward", "nodes": [{"sender_id": "1", "nickname": "a", "text": "x"}]}]
        )
        decision = ki.classify(snap)
        self.assertEqual(decision.kind, ki.KIND_FORWARD)
        self.assertEqual(decision.file_name, "merged_forward.md")

    def test_forward_without_nodes_is_unsupported(self) -> None:
        decision = ki.classify({"has_forward": True, "forward_nodes": []})
        self.assertEqual(decision.kind, ki.KIND_UNSUPPORTED)
        self.assertIn("拉取失败", decision.reason)

    def test_video_beats_text(self) -> None:
        snap = {"videos": [{"name": "v.mp4"}], "text": "看这个 https://b23.tv/x"}
        self.assertEqual(ki.classify(snap).kind, ki.KIND_VIDEO)

    def test_file_direct_for_supported_ext(self) -> None:
        for ext in ("txt", "md", "docx", "xlsx", "pdf", "epub"):
            with self.subTest(ext=ext):
                snap = {"files": [{"orig_name": f"a.{ext}"}]}
                self.assertEqual(ki.classify(snap).kind, ki.KIND_FILE_DIRECT)

    def test_doc_old_format_rejected(self) -> None:
        decision = ki.classify({"files": [{"orig_name": "a.doc"}]})
        self.assertEqual(decision.kind, ki.KIND_UNSUPPORTED)
        self.assertIn(".docx", decision.reason)

    def test_file_convert_for_unknown_ext(self) -> None:
        snap = {"files": [{"orig_name": "a.zip"}]}
        self.assertEqual(ki.classify(snap).kind, ki.KIND_FILE_CONVERT)

    def test_instruction_target_forces_convert(self) -> None:
        snap = {"files": [{"orig_name": "a.pdf"}]}
        decision = ki.classify(snap, "转成 md")
        self.assertEqual(decision.kind, ki.KIND_FILE_CONVERT)
        self.assertEqual(decision.target_ext, "md")

    def test_url_video(self) -> None:
        snap = {"text": "https://b23.tv/abc", "files": []}
        decision = ki.classify(snap)
        self.assertEqual(decision.kind, ki.KIND_VIDEO)
        self.assertEqual(decision.url, "https://b23.tv/abc")

    def test_url_file_direct(self) -> None:
        snap = {"text": "https://a.com/手册.pdf"}
        decision = ki.classify(snap)
        self.assertEqual(decision.kind, ki.KIND_FILE_DIRECT)
        self.assertEqual(decision.url, "https://a.com/手册.pdf")

    def test_url_plain(self) -> None:
        snap = {"text": "看 https://example.com/article"}
        decision = ki.classify(snap)
        self.assertEqual(decision.kind, ki.KIND_URL)
        self.assertEqual(decision.url, "https://example.com/article")

    def test_image_when_only_image(self) -> None:
        snap = {"images": [{"src": "x"}]}
        self.assertEqual(ki.classify(snap).kind, ki.KIND_IMAGE)

    def test_text(self) -> None:
        self.assertEqual(ki.classify({"text": "一段话"}).kind, ki.KIND_TEXT)

    def test_empty_is_unsupported(self) -> None:
        decision = ki.classify({})
        self.assertEqual(decision.kind, ki.KIND_UNSUPPORTED)
        self.assertIn("为空", decision.reason)


# ---------------------------------------------------------------------------
# 标题与提示词
# ---------------------------------------------------------------------------


class TitleTest(unittest.TestCase):
    def test_uses_kind_and_id(self) -> None:
        title = ki.doc_title("inbox_", "0003", kind="text")
        self.assertEqual(title, "inbox_0003_text.md")

    def test_target_ext_wins(self) -> None:
        self.assertTrue(ki.doc_title("p_", "1", kind="file_convert", target_ext="txt").endswith(".txt"))

    def test_file_name_suffix_only_when_kb_can_parse_it(self) -> None:
        """服务端只认 txt/md/html，`a.pdf` 的标题得退成 `.md` —— 否则上传 400。"""
        self.assertTrue(ki.doc_title("p_", "1", kind="file_direct", file_name="a.md").endswith(".md"))
        self.assertTrue(ki.doc_title("p_", "1", kind="file_direct", file_name="a.pdf").endswith(".md"))

    def test_unknown_ext_falls_back_to_md(self) -> None:
        self.assertTrue(ki.doc_title("p_", "1", kind="x", file_name="a.pdf.bin").endswith(".md"))

    def test_html_kept(self) -> None:
        self.assertTrue(ki.doc_title("p_", "1", kind="k", target_ext="html").endswith(".html"))


class PromptTest(unittest.TestCase):
    def test_prompt_has_system_and_user(self) -> None:
        import json as _json

        raw = ki.build_polish_prompt(
            {"kind": "text", "instruction": "写短点"}, "正文", clean_prompt="SYS"
        )
        payload = _json.loads(raw)
        self.assertEqual(payload["system"], "SYS")
        self.assertIn("正文", payload["user"])
        self.assertIn("写短点", payload["user"])

    def test_prompt_truncates_long_body(self) -> None:
        import json as _json

        raw = ki.build_polish_prompt({"kind": "text"}, "x" * 100, body_limit=10)
        payload = _json.loads(raw)
        self.assertTrue(payload["truncated"])
        self.assertIn("已截断", payload["user"])

    def test_prompt_url_keeps_source(self) -> None:
        import json as _json

        raw = ki.build_polish_prompt({"kind": "url", "url": "https://a.com"}, "body")
        payload = _json.loads(raw)
        self.assertIn("https://a.com", payload["user"])

    def test_prompt_per_kind_task(self) -> None:
        import json as _json

        for kind, marker in (
            ("forward", "合并转发"),
            ("image", "图片识别"),
            ("file_convert", "转换"),
        ):
            with self.subTest(kind=kind):
                payload = _json.loads(
                    ki.build_polish_prompt({"kind": kind, "target_ext": "md"}, "b")
                )
                self.assertIn(marker, payload["user"])


# ---------------------------------------------------------------------------
# 记录表
# ---------------------------------------------------------------------------


class StoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="kbinbox-store-")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_short_id_sequence(self) -> None:
        store = ki.InboxStore(self.root / "r.json").load()
        ids = [store.add(kind="text", submitter_id="1").id for _ in range(3)]
        self.assertEqual(ids, ["0001", "0002", "0003"])

    def test_short_id_wraps(self) -> None:
        store = ki.InboxStore(self.root / "r.json").load()
        store._next = 9999
        first = store.add(kind="text", submitter_id="1").id
        second = store.add(kind="text", submitter_id="1").id
        self.assertEqual(first, "9999")
        self.assertEqual(second, "0001", "超过 9999 要回绕")

    def test_normalize_id(self) -> None:
        self.assertEqual(ki.InboxStore.normalize_id("3"), "0003")
        self.assertEqual(ki.InboxStore.normalize_id("#3"), "0003")
        self.assertEqual(ki.InboxStore.normalize_id("＃3"), "0003")
        self.assertEqual(ki.InboxStore.normalize_id("0003"), "0003")
        self.assertEqual(ki.InboxStore.normalize_id("abc"), "")
        self.assertEqual(ki.InboxStore.normalize_id(None), "")

    def test_get_with_short_form(self) -> None:
        store = ki.InboxStore(self.root / "r.json").load()
        record = store.add(kind="text", submitter_id="1")
        self.assertIsNotNone(store.get("1"))
        self.assertIsNotNone(store.get("#1"))
        self.assertEqual(store.get("1").id, record.id)

    def test_state_machine(self) -> None:
        store = ki.InboxStore(self.root / "r.json").load()
        record = store.add(kind="text", submitter_id="1")
        updated = store.set_state(record.id, ki.STATE_APPROVED)
        self.assertEqual(updated.state, ki.STATE_APPROVED)
        self.assertGreater(updated.updated_at, 0)

    def test_set_state_missing(self) -> None:
        store = ki.InboxStore(self.root / "r.json").load()
        self.assertIsNone(store.set_state("9999", ki.STATE_DONE))

    def test_pending_list_newest_first(self) -> None:
        store = ki.InboxStore(self.root / "r.json").load()
        store.add(kind="text", submitter_id="1")
        store.add(kind="text", submitter_id="1")
        pending = store.list_pending()
        self.assertEqual([r.id for r in pending], ["0002", "0001"])

    def test_pending_excludes_finished(self) -> None:
        store = ki.InboxStore(self.root / "r.json").load()
        record = store.add(kind="text", submitter_id="1")
        store.set_state(record.id, ki.STATE_DONE)
        self.assertEqual(store.list_pending(), [])

    def test_find_active_by_reply(self) -> None:
        store = ki.InboxStore(self.root / "r.json").load()
        store.add(kind="text", submitter_id="1", reply_id="msg-9")
        hit = store.find_active_by_reply("1", "msg-9")
        self.assertIsNotNone(hit)
        self.assertIsNone(store.find_active_by_reply("2", "msg-9"), "别人发的不算重复")
        self.assertIsNone(store.find_active_by_reply("1", ""), "空 reply_id 不判重")

    def test_find_active_ignores_finished(self) -> None:
        store = ki.InboxStore(self.root / "r.json").load()
        record = store.add(kind="text", submitter_id="1", reply_id="m")
        store.set_state(record.id, ki.STATE_DONE)
        self.assertIsNone(store.find_active_by_reply("1", "m"))

    def test_list_by_user(self) -> None:
        store = ki.InboxStore(self.root / "r.json").load()
        store.add(kind="text", submitter_id="1")
        store.add(kind="text", submitter_id="2")
        self.assertEqual(len(store.list_by_user("1", 5)), 1)

    def test_roundtrip(self) -> None:
        path = self.root / "r.json"
        store = ki.InboxStore(path).load()
        record = store.add(kind="text", submitter_id="1", text="内容", unknown=["戳一戳"])
        again = ki.InboxStore(path).load()
        loaded = again.get(record.id)
        self.assertEqual(loaded.text, "内容")
        self.assertEqual(loaded.unknown, ["戳一戳"])
        self.assertEqual(again._next, 2)

    def test_corrupt_file_backs_up(self) -> None:
        path = self.root / "r.json"
        path.write_bytes(b"{bad")
        store = ki.InboxStore(path).load()
        self.assertIn("读不出来", store.load_error)
        self.assertTrue(path.with_suffix(".json.bak").is_file())

    def test_max_records_on_save(self) -> None:
        path = self.root / "r.json"
        store = ki.InboxStore(path).load()
        for i in range(ki.MAX_RECORDS + 20):
            store.add(kind="text", submitter_id="1")
        again = ki.InboxStore(path).load()
        self.assertEqual(len(again.records), ki.MAX_RECORDS)

    def test_record_from_json_rejects_garbage(self) -> None:
        self.assertIsNone(ki.Record.from_json({}))
        self.assertIsNone(ki.Record.from_json({"id": ""}))


# ---------------------------------------------------------------------------
# 现场：假知识库
# ---------------------------------------------------------------------------


class InboxCase(unittest.TestCase):
    """每条用例一份干净记录表，但**整个类共用一个假知识库**。

    起一个 `http.server` 大约 40ms，而这里有一百多条用例 —— 每条约一次会
    白花好几秒。共享它是安全的：`FakeKb` 的状态在用例之间只增不减，
    而所有断言都只针对本用例上传的那几份文档。
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = testing.FakeKbServer()
        cls.server.__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.__exit__(None, None, None)

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="kbinbox-")
        self.root = Path(self._tmp.name)
        # 每条用例从空库开始，断言「库里恰好有几份」才成立。
        self.server.kb.documents.clear()
        self.server.kb.requests.clear()
        self.server.kb.fail_next.clear()
        self.server.kb.enabled = True
        self.plugin = ki.KbInboxPlugin()
        self.plugin.store = ki.InboxStore(self.root / "records.json").load()
        self.plugin.cfg.update(
            {
                "enabled": True,
                "doc_prefix": "inbox_",
                "approve_chat_id": "999",
                "kb_base_url": self.server.base_url,
                "kb_api_key": "",
                "admin_auto_approve": False,
            }
        )
        platform_api.reset_client()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def submit(self, segments, **kw) -> dict:
        snap_out = call(self.plugin, "tool_normalize", {"segments": segments})
        args = {
            "snapshot": snap_out["snapshot"],
            "submitter_id": "42",
            "submitter_name": "张三",
            "session": "42",
        }
        args.update(kw)
        return call(self.plugin, "tool_submit", args)


# ---------------------------------------------------------------------------
# 提交
# ---------------------------------------------------------------------------


class SubmitTest(InboxCase):
    def test_text_submit(self) -> None:
        out = self.submit([{"type": "text", "text": "一段要入库的话"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["record_id"], "0001")
        self.assertEqual(out["state"], ki.STATE_PENDING)

    def test_duplicate_reply_rejected(self) -> None:
        self.submit([{"type": "text", "text": "x"}], reply_id="m1")
        again = self.submit([{"type": "text", "text": "x"}], reply_id="m1")
        self.assertFalse(again["ok"])
        self.assertEqual(again["reason"], "duplicate")
        self.assertEqual(again["record_id"], "0001")

    def test_no_reply_id_allows_multiple(self) -> None:
        self.submit([{"type": "text", "text": "x"}])
        second = self.submit([{"type": "text", "text": "x"}])
        self.assertTrue(second["ok"])

    def test_empty_content_rejected(self) -> None:
        out = self.submit([])
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "unsupported")

    def test_missing_identity(self) -> None:
        snap = ki.normalize_segments([{"type": "text", "text": "x"}])
        out = call(self.plugin, "tool_submit", {"snapshot": snap})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "no_identity")

    def test_bad_segments(self) -> None:
        out = call(self.plugin, "tool_normalize", {"segments": "x"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "bad_segments")

    def test_bad_snapshot(self) -> None:
        out = call(self.plugin, "tool_submit", {"snapshot": "x", "submitter_id": "1"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "bad_snapshot")

    def test_disabled(self) -> None:
        self.plugin.cfg["enabled"] = False
        out = self.submit([{"type": "text", "text": "x"}])
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "disabled")

    def test_admin_auto_approve(self) -> None:
        self.plugin.cfg["admin_auto_approve"] = True
        out = self.submit([{"type": "text", "text": "x"}], is_admin=True)
        self.assertTrue(out["auto_approved"])
        self.assertEqual(out["state"], ki.STATE_APPROVED)

    def test_admin_without_auto_still_pending(self) -> None:
        out = self.submit([{"type": "text", "text": "x"}], is_admin=True)
        self.assertEqual(out["state"], ki.STATE_PENDING)

    def test_no_platform_reports_not_notified(self) -> None:
        out = self.submit([{"type": "text", "text": "x"}])
        self.assertFalse(out["notified"])
        self.assertIn("message.send_text", out["notify_note"])

    def test_notifies_when_capable(self) -> None:
        client = plugin_test_support.RecordingClient(supported={"message.send_text"})
        with plugin_test_support.fake_platform(client):
            out = self.submit([{"type": "text", "text": "x"}])
        self.assertTrue(out["notified"], out)
        self.assertEqual(client.count("message.send_text"), 1)
        self.assertIn("0001", client.params_of("message.send_text")[0]["text"])

    def test_unknown_reported_in_summary(self) -> None:
        client = plugin_test_support.RecordingClient(supported={"message.send_text"})
        with plugin_test_support.fake_platform(client):
            self.submit([{"type": "text", "text": "x"}, {"type": "poke"}])
        self.assertIn("无法识别", client.params_of("message.send_text")[0]["text"])

    def test_kind_detected_in_normalize(self) -> None:
        out = call(
            self.plugin,
            "tool_normalize",
            {"segments": [{"type": "text", "text": "https://b23.tv/abc"}]},
        )
        self.assertEqual(out["kind"], ki.KIND_VIDEO)
        self.assertEqual(out["kind_cn"], "视频")


# ---------------------------------------------------------------------------
# 审批与处理
# ---------------------------------------------------------------------------


class ApproveTest(InboxCase):
    def test_approve_unknown(self) -> None:
        out = call(self.plugin, "tool_approve", {"record_id": "9999"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "not_found")

    def test_approve_needs_pending(self) -> None:
        rid = self.submit([{"type": "text", "text": "x"}])["record_id"]
        call(self.plugin, "tool_approve", {"record_id": rid, "defer": True})
        again = call(self.plugin, "tool_approve", {"record_id": rid})
        self.assertFalse(again["ok"])
        self.assertEqual(again["reason"], "not_pending")

    def test_approve_defer_only_changes_state(self) -> None:
        rid = self.submit([{"type": "text", "text": "x"}])["record_id"]
        out = call(self.plugin, "tool_approve", {"record_id": rid, "defer": True})
        self.assertTrue(out["deferred"])
        self.assertEqual(out["state"], ki.STATE_APPROVED)
        self.assertEqual(self.server.calls("POST", "/v1/kb/documents"), [])

    def test_text_needs_polish(self) -> None:
        rid = self.submit([{"type": "text", "text": "要整理"}])["record_id"]
        out = call(self.plugin, "tool_approve", {"record_id": rid})
        self.assertTrue(out["ok"], out)
        self.assertTrue(out["needs_polish"])
        self.assertIn("user", out["prompt"])
        self.assertIn("要整理", out["prompt"]["user"])

    def test_file_direct_uploads_immediately(self) -> None:
        rid = self.submit(
            [{"type": "file", "name": "a.md", "src": "x"}, {"type": "text", "text": "# 正文"}]
        )["record_id"]
        out = call(self.plugin, "tool_approve", {"record_id": rid})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["state"], ki.STATE_DONE)
        self.assertFalse(out["needs_polish"])
        self.assertTrue(out["doc_name"].startswith("inbox_0001_file_direct"))

    def test_short_id_forms_work(self) -> None:
        rid = self.submit([{"type": "text", "text": "x"}])["record_id"]
        for form in (rid, "1", "#1"):
            with self.subTest(form=form):
                if form != rid:
                    self.plugin.store.set_state(rid, ki.STATE_PENDING)
                out = call(self.plugin, "tool_approve", {"record_id": form, "defer": True})
                self.assertTrue(out["ok"], out)

    def test_video_without_ytdlp_fails_with_hint(self) -> None:
        rid = self.submit([{"type": "text", "text": "https://b23.tv/abc"}])["record_id"]
        out = call(self.plugin, "tool_approve", {"record_id": rid})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "failed")
        self.assertIn("yt-dlp", out["message"])
        self.assertEqual(self.plugin.store.get(rid).state, ki.STATE_FAILED)

    def test_process_bad_state(self) -> None:
        rid = self.submit([{"type": "text", "text": "x"}])["record_id"]
        out = call(self.plugin, "tool_process", {"record_id": rid})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "bad_state")

    def test_process_retries_failed(self) -> None:
        rid = self.submit([{"type": "text", "text": "x"}])["record_id"]
        self.plugin.store.set_state(rid, ki.STATE_FAILED, error="之前失败")
        out = call(self.plugin, "tool_process", {"record_id": rid})
        self.assertTrue(out["ok"], out)


# ---------------------------------------------------------------------------
# 回填
# ---------------------------------------------------------------------------


class PolishTest(InboxCase):
    def _ready(self, text: str = "正文") -> str:
        rid = self.submit([{"type": "text", "text": text}])["record_id"]
        call(self.plugin, "tool_approve", {"record_id": rid})
        return rid

    def test_polish_uploads(self) -> None:
        rid = self._ready()
        out = call(self.plugin, "tool_polish", {"record_id": rid, "text": "# 整理结果\n\n正文"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["state"], ki.STATE_DONE)
        self.assertEqual(len(self.server.kb.documents), 1)
        self.assertIn("整理结果", self.server.content_of(out["doc_name"]))

    def test_polish_strips_fence(self) -> None:
        rid = self._ready()
        out = call(self.plugin, "tool_polish", {"record_id": rid, "text": "```md\n# 标题\n```"})
        self.assertTrue(out["ok"])
        self.assertEqual(self.server.content_of(out["doc_name"]).strip(), "# 标题")

    def test_polish_empty_rejected(self) -> None:
        rid = self._ready()
        out = call(self.plugin, "tool_polish", {"record_id": rid, "text": "   "})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "empty_text")

    def test_polish_closed_record_rejected(self) -> None:
        rid = self._ready()
        call(self.plugin, "tool_polish", {"record_id": rid, "text": "x"})
        again = call(self.plugin, "tool_polish", {"record_id": rid, "text": "y"})
        self.assertFalse(again["ok"])
        self.assertEqual(again["reason"], "bad_state")

    def test_polish_unknown(self) -> None:
        out = call(self.plugin, "tool_polish", {"record_id": "9999", "text": "x"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "not_found")

    def test_deduped_upload_reported(self) -> None:
        """同字节已存在 → 服务端回 200 + deduped，插件要说出来。"""
        self.server.kb.seed("别的标题", "# 重复正文")
        rid = self._ready()
        out = call(self.plugin, "tool_polish", {"record_id": rid, "text": "# 重复正文"})
        self.assertTrue(out["ok"])
        self.assertTrue(out["deduped"])
        self.assertIn("判重", out["message"])


# ---------------------------------------------------------------------------
# 知识库错误
# ---------------------------------------------------------------------------


class KbErrorTest(InboxCase):
    def test_disabled_kb_reports_and_keeps_record(self) -> None:
        server = testing.FakeKbServer(enabled=False)
        with server:
            self.plugin.cfg["kb_base_url"] = server.base_url
            rid = self.submit([{"type": "file", "name": "a.md", "src": "x"}, {"type": "text", "text": "b"}])[
                "record_id"
            ]
            out = call(self.plugin, "tool_approve", {"record_id": rid})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "kb_disabled")
        self.assertIn("[knowledge]", out["message"])
        self.assertEqual(self.plugin.store.get(rid).state, ki.STATE_FAILED)

    def test_auth_error(self) -> None:
        server = testing.FakeKbServer(api_key="secret")
        with server:
            self.plugin.cfg["kb_base_url"] = server.base_url
            self.plugin.cfg["kb_api_key"] = "wrong"
            rid = self.submit([{"type": "file", "name": "a.md", "src": "x"}, {"type": "text", "text": "b"}])[
                "record_id"
            ]
            out = call(self.plugin, "tool_approve", {"record_id": rid})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "kb_error")
        self.assertIn("401", out["message"])

    def test_network_error(self) -> None:
        self.plugin.cfg["kb_base_url"] = "http://127.0.0.1:1"
        rid = self.submit([{"type": "file", "name": "a.md", "src": "x"}, {"type": "text", "text": "b"}])[
            "record_id"
        ]
        out = call(self.plugin, "tool_approve", {"record_id": rid})
        self.assertFalse(out["ok"])
        self.assertIn("连不上", out["message"])

    def test_explain_kb_error_shapes(self) -> None:
        self.assertIn("未启用", ki.explain_kb_error(kb_client.KbDisabled("x", status=503, code="kb_disabled")))
        self.assertIn("401", ki.explain_kb_error(kb_client.KbError("x", status=401)))
        self.assertIn("调用失败", ki.explain_kb_error(kb_client.KbError("x", status=500)))
        self.assertIn("未预期", ki.explain_kb_error(ValueError("boom")))


# ---------------------------------------------------------------------------
# 拒绝 / 查询
# ---------------------------------------------------------------------------


class RejectQueryTest(InboxCase):
    def test_reject_pending(self) -> None:
        rid = self.submit([{"type": "text", "text": "x"}])["record_id"]
        out = call(self.plugin, "tool_reject", {"record_id": rid, "reason": "不合规"})
        self.assertTrue(out["ok"])
        self.assertEqual(out["state"], ki.STATE_REJECTED)
        self.assertEqual(self.plugin.store.get(rid).error, "不合规")

    def test_reject_closed(self) -> None:
        rid = self.submit([{"type": "text", "text": "x"}])["record_id"]
        call(self.plugin, "tool_reject", {"record_id": rid})
        again = call(self.plugin, "tool_reject", {"record_id": rid})
        self.assertFalse(again["ok"])
        self.assertEqual(again["reason"], "bad_state")

    def test_reject_notifies_submitter(self) -> None:
        rid = self.submit([{"type": "text", "text": "x"}])["record_id"]
        client = plugin_test_support.RecordingClient(supported={"message.send_text"})
        with plugin_test_support.fake_platform(client):
            out = call(self.plugin, "tool_reject", {"record_id": rid, "reason": "不合适"})
        self.assertTrue(out["notified"], out)
        self.assertEqual(client.params_of("message.send_text")[0]["chat_id"], "42")

    def test_reject_default_reason(self) -> None:
        rid = self.submit([{"type": "text", "text": "x"}])["record_id"]
        call(self.plugin, "tool_reject", {"record_id": rid})
        self.assertEqual(self.plugin.store.get(rid).error, "管理员拒绝")

    def test_pending_list(self) -> None:
        self.submit([{"type": "text", "text": "x"}])
        self.submit([{"type": "text", "text": "y"}])
        out = call(self.plugin, "tool_pending", {})
        self.assertEqual(out["count"], 2)
        self.assertEqual(out["shown"], 2)

    def test_pending_empty(self) -> None:
        out = call(self.plugin, "tool_pending", {})
        self.assertEqual(out["count"], 0)

    def test_pending_limit(self) -> None:
        for i in range(5):
            self.submit([{"type": "text", "text": f"x{i}"}], reply_id=f"m{i}")
        out = call(self.plugin, "tool_pending", {"limit": 2})
        self.assertEqual(out["count"], 5)
        self.assertEqual(out["shown"], 2)

    def test_status_owner(self) -> None:
        rid = self.submit([{"type": "text", "text": "x"}])["record_id"]
        out = call(self.plugin, "tool_status", {"record_id": rid, "requester_id": "42"})
        self.assertTrue(out["ok"])
        self.assertIn("pending", out["message"])

    def test_status_other_forbidden(self) -> None:
        rid = self.submit([{"type": "text", "text": "x"}])["record_id"]
        out = call(self.plugin, "tool_status", {"record_id": rid, "requester_id": "99"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "forbidden")

    def test_status_admin(self) -> None:
        rid = self.submit([{"type": "text", "text": "x"}])["record_id"]
        out = call(self.plugin, "tool_status", {"record_id": rid, "requester_id": "99", "is_admin": True})
        self.assertTrue(out["ok"])

    def test_mine(self) -> None:
        self.submit([{"type": "text", "text": "x"}])
        out = call(self.plugin, "tool_mine", {"submitter_id": "42"})
        self.assertEqual(out["count"], 1)

    def test_mine_empty(self) -> None:
        out = call(self.plugin, "tool_mine", {"submitter_id": "77"})
        self.assertEqual(out["count"], 0)

    def test_mine_needs_identity(self) -> None:
        out = call(self.plugin, "tool_mine", {})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "no_identity")

    def test_cancel_own(self) -> None:
        rid = self.submit([{"type": "text", "text": "x"}])["record_id"]
        out = call(self.plugin, "tool_cancel", {"record_id": rid, "requester_id": "42"})
        self.assertTrue(out["ok"])
        self.assertEqual(self.plugin.store.get(rid).state, ki.STATE_CANCELLED)

    def test_cancel_other_forbidden(self) -> None:
        rid = self.submit([{"type": "text", "text": "x"}])["record_id"]
        out = call(self.plugin, "tool_cancel", {"record_id": rid, "requester_id": "99"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "forbidden")

    def test_cancel_after_approve(self) -> None:
        rid = self.submit([{"type": "text", "text": "x"}])["record_id"]
        call(self.plugin, "tool_approve", {"record_id": rid, "defer": True})
        out = call(self.plugin, "tool_cancel", {"record_id": rid, "requester_id": "42"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "bad_state")


# ---------------------------------------------------------------------------
# 自检 / 注册
# ---------------------------------------------------------------------------


class SelfcheckTest(InboxCase):
    def test_reports_capabilities(self) -> None:
        out = call(self.plugin, "tool_selfcheck", {})
        self.assertTrue(out["ok"])
        self.assertTrue(out["kb_available"])
        self.assertFalse(out["can_notify"])
        self.assertTrue(any("平台客户端" in n for n in out["notes"]))
        self.assertTrue(any("ytdlp" in n for n in out["notes"]))

    def test_reports_disabled_kb(self) -> None:
        server = testing.FakeKbServer(enabled=False)
        with server:
            self.plugin.cfg["kb_base_url"] = server.base_url
            out = call(self.plugin, "tool_selfcheck", {})
        self.assertFalse(out["kb_available"])
        self.assertIn("未启用", out["kb_note"])

    def test_missing_approve_target(self) -> None:
        self.plugin.cfg["approve_chat_id"] = ""
        out = call(self.plugin, "tool_selfcheck", {})
        self.assertTrue(any("approve_chat_id" in n for n in out["notes"]))


class RegistrationTest(unittest.TestCase):
    def test_tools_registered(self) -> None:
        registry = plugin_api.default_registry()
        self.assertIn("kb-inbox", registry.plugins)
        expected = {
            "inbox_normalize",
            "inbox_submit",
            "inbox_approve",
            "inbox_process",
            "inbox_polish",
            "inbox_reject",
            "inbox_pending",
            "inbox_status",
            "inbox_mine",
            "inbox_cancel",
            "inbox_selfcheck",
        }
        self.assertTrue(expected.issubset(set(registry.tools)), sorted(registry.tools))

    def test_tools_documented(self) -> None:
        registry = plugin_api.default_registry()
        for name, record in registry.tools.items():
            if record.plugin_id != "kb-inbox":
                continue
            with self.subTest(tool=name):
                self.assertTrue(record.description)
                self.assertEqual(record.schema.get("type"), "object")


if __name__ == "__main__":
    unittest.main()
