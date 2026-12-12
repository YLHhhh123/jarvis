"""quote-timer 的单元测试。

六块：

1. 时间解析 —— 五种写法、边界（提前 1 分钟 / 最远 30 天）、非法输入
2. 快照 —— 11 类段、文本拼接、空内容判定、摘要、降级提示
3. 消息链重建 —— 富段一条链 / 降级最多四条链 + 文本占位
4. 媒体缓存 —— http/base64/本地三种源（fetch 注入，不联网）、大小上限、清理
5. 任务表 —— 增删查、到期筛选、防重入、状态、历史裁剪、JSON/落盘往返
6. 工具层 —— 缺能力抛异常、只发 text/image、其余如实上报

时间全部用注入的 ``now``，不依赖真实时钟；媒体全部用假 fetch / 临时文件。
"""

from __future__ import annotations

import base64
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent.parent
for candidate in (str(HOST_DIR), str(HERE)):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

import platform_api  # noqa: E402
import plugin_test_support as sup  # noqa: E402

qt = sup.load_plugin_module(HERE, alias="quote_timer")

#: 固定「现在」：2026-08-30 14:00:00。
NOW = datetime(2026, 8, 30, 14, 0, 0)


def seg(seg_type: str, **data) -> dict:
    return {"type": seg_type, "data": data}


class ParseTimeTest(unittest.TestCase):
    def _parse(self, spec: str, **over):
        return qt.parse_time(spec, now=over.pop("now", NOW), **over)

    def test_relative_minutes(self):
        moment, error = self._parse("30分钟")
        self.assertIsNone(error)
        self.assertEqual(moment, NOW + timedelta(minutes=30))

    def test_relative_hours(self):
        moment, _ = self._parse("2小时")
        self.assertEqual(moment, NOW + timedelta(hours=2))

    def test_relative_days(self):
        moment, _ = self._parse("3天")
        self.assertEqual(moment, NOW + timedelta(days=3))

    def test_relative_with_suffix_and_spaces(self):
        moment, error = self._parse(" 2 小时 后 ")
        self.assertIsNone(error)
        self.assertEqual(moment, NOW + timedelta(hours=2))

    def test_relative_english_units(self):
        for spec in ("30min", "30m"):
            with self.subTest(spec=spec):
                moment, _ = self._parse(spec)
                self.assertEqual(moment, NOW + timedelta(minutes=30))
        moment, _ = self._parse("2h")
        self.assertEqual(moment, NOW + timedelta(hours=2))

    def test_day_words(self):
        for word, offset in (("今天", 0), ("明天", 1), ("后天", 2)):
            with self.subTest(word=word):
                moment, error = self._parse(f"{word} 18:30")
                self.assertIsNone(error)
                expected = (NOW + timedelta(days=offset)).replace(hour=18, minute=30)
                self.assertEqual(moment, expected)

    def test_day_word_fullwidth_colon(self):
        moment, error = self._parse("明天 9：05")
        self.assertIsNone(error)
        self.assertEqual(moment, (NOW + timedelta(days=1)).replace(hour=9, minute=5))

    def test_full_date(self):
        moment, error = self._parse("2026-09-01 14:30")
        self.assertIsNone(error)
        self.assertEqual(moment, datetime(2026, 9, 1, 14, 30))

    def test_full_date_slash_and_T(self):
        moment, error = self._parse("2026/9/1T09:05")
        self.assertIsNone(error)
        self.assertEqual(moment, datetime(2026, 9, 1, 9, 5))

    def test_month_day_current_year(self):
        moment, error = self._parse("09-05 08:00")
        self.assertIsNone(error)
        self.assertEqual(moment, datetime(2026, 9, 5, 8, 0))

    def test_too_soon(self):
        moment, error = self._parse("2026-08-30 14:00")
        self.assertIsNone(moment)
        self.assertIn("至少提前 1 分钟", error)

    def test_too_far(self):
        moment, error = self._parse("60天")
        self.assertIsNone(moment)
        self.assertIn("最多预约", error)

    def test_exactly_max_days_allowed(self):
        moment, error = self._parse("30天")
        self.assertIsNone(error)
        self.assertEqual(moment, NOW + timedelta(days=30))

    def test_invalid_calendar_date(self):
        moment, error = self._parse("2026-02-30 10:00")
        self.assertIsNone(moment)
        self.assertEqual(error, "时间不合法")

    def test_unrecognized(self):
        for spec in ("", "   ", "下次月圆之夜", "abc"):
            with self.subTest(spec=spec):
                moment, error = self._parse(spec)
                self.assertIsNone(moment)
                self.assertIn("无法识别", error)

    def test_custom_max_days(self):
        moment, error = self._parse("10天", max_days=5)
        self.assertIsNone(moment)
        self.assertIn("最多预约 5 天", error)


class ValidateTimeTest(unittest.TestCase):
    def test_boundary_one_minute(self):
        ok, error = qt.validate_time(NOW + timedelta(minutes=1), now=NOW)
        self.assertIsNone(error)
        bad, bad_error = qt.validate_time(NOW + timedelta(seconds=30), now=NOW)
        self.assertIsNone(bad)
        self.assertIsNotNone(bad_error)

    def test_past(self):
        moment, error = qt.validate_time(NOW - timedelta(hours=1), now=NOW)
        self.assertIsNone(moment)
        self.assertIsNotNone(error)


class SnapshotTest(unittest.TestCase):
    def test_all_eleven_keys_present(self):
        snapshot = qt.snapshot_segments([])
        self.assertEqual(set(snapshot), set(qt.SNAPSHOT_KEYS))

    def test_text_joined(self):
        snapshot = qt.snapshot_segments([seg("text", text="你"), seg("text", text="好")])
        self.assertEqual(snapshot["text"], "你\n好")

    def test_media_and_at(self):
        snapshot = qt.snapshot_segments(
            [
                seg("image", url="http://x/a.png"),
                seg("record", file="b.silk"),
                seg("video", url="http://x/c.mp4"),
                seg("at", qq="123"),
            ]
        )
        self.assertEqual(snapshot["images"], ["http://x/a.png"])
        self.assertEqual(snapshot["records"], ["b.silk"])
        self.assertEqual(snapshot["videos"], ["http://x/c.mp4"])
        self.assertEqual(snapshot["ats"], ["123"])

    def test_file_url_and_name(self):
        snapshot = qt.snapshot_segments([seg("file", name="报告.pdf", url="http://x/f")])
        self.assertEqual(snapshot["files"], [{"name": "报告.pdf", "url": "http://x/f"}])

    def test_file_falls_back_to_http_file_field(self):
        snapshot = qt.snapshot_segments([seg("file", file="http://x/f")])
        self.assertEqual(snapshot["files"][0]["url"], "http://x/f")

    def test_json_card(self):
        snapshot = qt.snapshot_segments([seg("json", data={"prompt": "签到"})])
        self.assertEqual(snapshot["jsons"], [{"data": {"prompt": "签到"}}])

    def test_json_unserializable_dropped(self):
        snapshot = qt.snapshot_segments([seg("json", data={"bad": object()})])
        self.assertEqual(snapshot["jsons"], [])

    def test_share_and_music(self):
        snapshot = qt.snapshot_segments(
            [
                seg("share", url="http://s", title="标题", content="正文", image="i"),
                seg("music", url="http://m", title="歌名"),
            ]
        )
        self.assertEqual(snapshot["shares"][0]["title"], "标题")
        self.assertEqual(snapshot["musics"][0]["title"], "歌名")

    def test_face_and_forward(self):
        snapshot = qt.snapshot_segments([seg("face", id="14"), seg("forward", id="77")])
        self.assertEqual(snapshot["faces"], [14])
        self.assertEqual(snapshot["forwards"], ["77"])

    def test_bad_face_id_skipped(self):
        snapshot = qt.snapshot_segments([seg("face", id="abc")])
        self.assertEqual(snapshot["faces"], [])

    def test_unknown_segment_becomes_text(self):
        snapshot = qt.snapshot_segments([seg("location", lat=1)])
        self.assertIn("[location]", snapshot["text"])

    def test_non_mapping_ignored(self):
        snapshot = qt.snapshot_segments([None, "x", {"type": "text"}])
        self.assertEqual(snapshot["text"], "")

    def test_has_content(self):
        self.assertFalse(qt.has_content(qt.snapshot_segments([])))
        self.assertTrue(qt.has_content(qt.snapshot_segments([seg("text", text="x")])))

    def test_summary(self):
        summary = qt.summarize_snapshot(
            {"text": "a" * 40, "images": ["1", "2"], "files": [{}]}
        )
        self.assertIn("…", summary)
        self.assertIn("2张图片", summary)
        self.assertIn("1个文件", summary)

    def test_summary_empty(self):
        self.assertEqual(qt.summarize_snapshot(qt.snapshot_segments([])), "")

    def test_degraded_note_rich_platform(self):
        snapshot = qt.snapshot_segments([seg("at", qq="1")])
        self.assertEqual(qt.degraded_note(snapshot, "aiocqhttp"), "")

    def test_degraded_note_lists_lost_segments(self):
        snapshot = qt.snapshot_segments(
            [seg("at", qq="1"), seg("share", url="u"), seg("image", url="a"), seg("image", url="b")]
        )
        note = qt.degraded_note(snapshot, "qq_official")
        self.assertIn("@成员", note)
        self.assertIn("分享链接", note)
        self.assertIn("拆成多条", note)


class BuildChainTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.image = self.dir / "a.png"
        self.image.write_bytes(b"png")
        self.record = self.dir / "b.silk"
        self.record.write_bytes(b"silk")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _task(self, **over) -> dict:
        base = {
            "id": "T1",
            "text": "正文",
            "images": [str(self.image)],
            "records": [str(self.record)],
            "videos": [],
            "ats": ["9"],
            "files": [{"name": "f", "url": "http://x/f"}],
            "jsons": [{"data": {"prompt": "签到"}}],
            "shares": [{"url": "http://s", "title": "标题"}],
            "faces": [14],
            "forwards": ["77"],
            "musics": [{"url": "http://m", "title": "歌"}],
        }
        base.update(over)
        return base

    def test_rich_chain_order(self):
        chain = qt.build_chain_rich(self._task(), "前缀")
        kinds = [item["kind"] for item in chain]
        self.assertEqual(kinds[0], "text")
        self.assertEqual(kinds[1], "text")  # 正文
        self.assertIn("image", kinds)
        self.assertIn("at", kinds)
        self.assertIn("record", kinds)
        self.assertIn("face", kinds)
        self.assertIn("forward", kinds)
        # musics 折成 share
        self.assertEqual(kinds.count("share"), 2)

    def test_rich_chain_skips_missing_media(self):
        chain = qt.build_chain_rich(self._task(images=["/nope/x.png"]))
        self.assertNotIn("image", [item["kind"] for item in chain])

    def test_build_chains_rich_platform(self):
        chains = qt.build_chains(self._task(), "", platform="aiocqhttp")
        self.assertEqual(len(chains), 1)

    def test_build_chains_unknown_platform_degrades(self):
        chains = qt.build_chains(self._task(), "", platform="qq_official")
        self.assertLessEqual(len(chains), 4)
        self.assertGreaterEqual(len(chains), 1)

    def test_degraded_places_one_media_per_chain(self):
        chains = qt.build_chains_degraded(self._task())
        for chain in chains:
            media = [item for item in chain if item["kind"] in ("image", "record", "video", "file")]
            self.assertLessEqual(len(media), 1)
            text = "".join(item.get("text", "") for item in chain if item["kind"] == "text")
            self.assertLessEqual(len([i for i in chain if i["kind"] in ("image", "record", "video", "file")]), 1)
            self.assertIsInstance(text, str)

    def test_degraded_text_mentions_lost_segments(self):
        chains = qt.build_chains_degraded(self._task())
        head = "".join(item.get("text", "") for item in chains[0])
        self.assertIn("@9", head)
        self.assertIn("小程序卡片", head)
        self.assertIn("分享", head)
        self.assertIn("表情", head)
        self.assertIn("合并转发", head)

    def test_degraded_drops_extra_media(self):
        second = self.dir / "c.png"
        second.write_bytes(b"png2")
        chains = qt.build_chains_degraded(self._task(images=[str(self.image), str(second)]))
        head = "".join(item.get("text", "") for item in chains[0])
        self.assertIn("其余 1 张图片", head)

    def test_degraded_dead_file_listed(self):
        chains = qt.build_chains_degraded(self._task(files=[{"name": "死链", "url": ""}]))
        head = "".join(item.get("text", "") for item in chains[0])
        self.assertIn("死链", head)
        self.assertIn("链接已失效", head)

    def test_empty_task_no_chains(self):
        empty = {key: None for key in qt.SNAPSHOT_KEYS}
        self.assertEqual(qt.build_chains_degraded(empty), [])
        self.assertEqual(qt.build_chain_rich(empty), [])

    def test_missing_media_report(self):
        missing = qt.missing_media({"images": ["/nope/x.png"], "records": [str(self.record)]})
        self.assertEqual(len(missing), 1)
        self.assertIn("image:", missing[0])

    def test_card_hint(self):
        self.assertEqual(qt._card_hint({"prompt": "签到"}), "签到")
        self.assertEqual(qt._card_hint({"meta": {"a": {"title": "标题"}}}), "标题")
        self.assertTrue(qt._card_hint({"weird": object()}).startswith("卡片"))


class MediaCacheTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "cache"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_http_uses_injected_fetch(self):
        calls: list[str] = []

        def fetch(url: str) -> bytes:
            calls.append(url)
            return b"payload"

        cache = qt.MediaCache(self.root, fetch=fetch)
        path = cache.cache_source("http://x/a.jpg", "T1", prefix="img", default_ext=".jpg")
        self.assertIsNotNone(path)
        self.assertEqual(calls, ["http://x/a.jpg"])
        self.assertTrue(Path(path).exists())
        self.assertTrue(Path(path).read_bytes() == b"payload")

    def test_http_fetch_failure_returns_none(self):
        def boom(_url: str) -> bytes:
            raise RuntimeError("网络挂了")

        cache = qt.MediaCache(self.root, fetch=boom)
        self.assertIsNone(cache.cache_source("http://x/a.jpg", "T1", prefix="img"))

    def test_base64_source(self):
        cache = qt.MediaCache(self.root)
        payload = base64.b64encode(b"hello").decode()
        path = cache.cache_source(f"base64://{payload}", "T1", prefix="img", default_ext=".png")
        self.assertTrue(Path(path).read_bytes() == b"hello")

    def test_base64_invalid(self):
        cache = qt.MediaCache(self.root)
        self.assertIsNone(cache.cache_source("base64://!!!", "T1", prefix="img"))

    def test_local_copy(self):
        source = Path(self.tmp.name) / "src.jpg"
        source.write_bytes(b"jpg")
        cache = qt.MediaCache(self.root)
        path = cache.cache_source(str(source), "T1", prefix="img")
        self.assertTrue(Path(path).exists())
        self.assertTrue(path.endswith(".jpg"))

    def test_local_file_url(self):
        source = Path(self.tmp.name) / "src2.jpg"
        source.write_bytes(b"jpg")
        cache = qt.MediaCache(self.root)
        path = cache.cache_source(f"file://{source}", "T1", prefix="img")
        self.assertIsNotNone(path)

    def test_missing_local(self):
        cache = qt.MediaCache(self.root)
        self.assertIsNone(cache.cache_source("/nope/x.jpg", "T1", prefix="img"))

    def test_empty_source(self):
        cache = qt.MediaCache(self.root)
        self.assertIsNone(cache.cache_source("", "T1", prefix="img"))
        self.assertIsNone(cache.cache_source("   ", "T1", prefix="img"))

    def test_size_limit(self):
        cache = qt.MediaCache(self.root, max_media_mb=1)
        big = b"x" * (2 * 1024 * 1024)
        self.assertIsNone(cache.store_bytes(big, "T1", "img", ".bin"))

    def test_size_limit_local(self):
        source = Path(self.tmp.name) / "big.bin"
        source.write_bytes(b"x" * (2 * 1024 * 1024))
        cache = qt.MediaCache(self.root, max_media_mb=1)
        self.assertIsNone(cache.cache_source(str(source), "T1", prefix="img"))

    def test_snapshot_caches_media(self):
        cache = qt.MediaCache(self.root, fetch=lambda url: b"data")
        snapshot = cache.snapshot(
            [seg("text", text="hi"), seg("image", url="http://x/a.png")], "T1"
        )
        self.assertEqual(snapshot["text"], "hi")
        self.assertEqual(len(snapshot["images"]), 1)
        self.assertTrue(Path(snapshot["images"][0]).exists())

    def test_cleanup(self):
        cache = qt.MediaCache(self.root, fetch=lambda url: b"data")
        snapshot = cache.snapshot([seg("image", url="http://x/a.png")], "T1")
        self.assertTrue(Path(snapshot["images"][0]).exists())
        cache.cleanup("T1")
        self.assertFalse(Path(snapshot["images"][0]).exists())

    def test_cleanup_absent_is_noop(self):
        qt.MediaCache(self.root).cleanup("nope")


class TaskIdTest(unittest.TestCase):
    def test_shape(self):
        task_id = qt.new_task_id(now=NOW)
        self.assertEqual(task_id, "T20260830140000_001")

    def test_avoids_collision(self):
        existing = ["T20260830140000_001", "T20260830140000_002"]
        self.assertEqual(qt.new_task_id(existing, now=NOW), "T20260830140000_003")


class SplitArgsTest(unittest.TestCase):
    def test_with_group(self):
        self.assertEqual(qt.split_target_and_time("123456789 明天 14:30"), ("123456789", "明天 14:30"))

    def test_without_group(self):
        self.assertEqual(qt.split_target_and_time("明天 14:30"), ("", "明天 14:30"))

    def test_relative_only(self):
        self.assertEqual(qt.split_target_and_time("30分钟"), ("", "30分钟"))

    def test_short_number_is_not_group(self):
        self.assertEqual(qt.split_target_and_time("123 明天"), ("", "123 明天"))

    def test_leading_zero_not_group(self):
        self.assertEqual(qt.split_target_and_time("0123456 明天"), ("", "0123456 明天"))

    def test_empty(self):
        self.assertEqual(qt.split_target_and_time(""), ("", ""))
        self.assertEqual(qt.split_target_and_time(None), ("", ""))

    def test_parse_target_group(self):
        self.assertEqual(qt.parse_target_group("123456789"), "123456789")
        self.assertEqual(qt.parse_target_group("1234"), "")
        self.assertEqual(qt.parse_target_group("abc"), "")


class TaskTableTest(unittest.TestCase):
    def _table(self, retention: int = 3) -> "qt.TaskTable":
        return qt.TaskTable(history_keep_days=retention, clock=lambda: 1000.0)

    def _task(self, task_id: str, **over) -> dict:
        base = {
            "id": task_id,
            "creator": "u1",
            "target_group": "1",
            "target_chat": "1",
            "execute_at": 2000.0,
            "execute_time_str": "2026-08-30 14:10",
            "executed": False,
            "error": "",
        }
        base.update(over)
        return base

    def test_add_and_get(self):
        table = self._table()
        table.add(self._task("T1"))
        self.assertIsNotNone(table.get("T1"))
        self.assertIsNone(table.get("T2"))

    def test_add_generates_id(self):
        table = self._table()
        task_id = table.add({"creator": "u"})
        self.assertTrue(task_id.startswith("T"))

    def test_remove(self):
        table = self._table()
        table.add(self._task("T1"))
        self.assertTrue(table.remove("T1"))
        self.assertFalse(table.remove("T1"))

    def test_mine(self):
        table = self._table()
        table.add(self._task("T1", creator="u1"))
        table.add(self._task("T2", creator="u2"))
        self.assertEqual([t["id"] for t in table.mine("u1")], ["T1"])
        self.assertEqual(len(table.mine("u1", is_admin=True)), 2)

    def test_due_filters(self):
        table = self._table()
        table.add(self._task("T1", execute_at=500.0))
        table.add(self._task("T2", execute_at=5000.0))
        table.add(self._task("T3", execute_at=500.0, executed=True))
        table.add(self._task("T4", execute_at=500.0, error="boom"))
        due = [t["id"] for t in table.due(now=1000.0)]
        self.assertEqual(due, ["T1"])

    def test_due_skips_claimed(self):
        table = self._table()
        table.add(self._task("T1", execute_at=500.0))
        self.assertTrue(table.claim("T1"))
        self.assertEqual(table.due(now=1000.0), [])
        table.release("T1")
        self.assertEqual(len(table.due(now=1000.0)), 1)

    def test_claim_twice(self):
        table = self._table()
        self.assertTrue(table.claim("T1"))
        self.assertFalse(table.claim("T1"))

    def test_mark_sent(self):
        table = self._table()
        table.add(self._task("T1"))
        table.mark_sent("T1", now=1234.0)
        self.assertTrue(table.get("T1")["executed"])
        self.assertEqual(table.get("T1")["executed_at"], 1234.0)

    def test_mark_error_truncates(self):
        table = self._table()
        table.add(self._task("T1"))
        table.mark_error("T1", "x" * 500)
        self.assertEqual(len(table.get("T1")["error"]), 200)

    def test_mark_missing_task_noop(self):
        table = self._table()
        table.mark_sent("nope")
        table.mark_error("nope", "x")

    def test_reschedule_counts_attempts(self):
        table = self._table()
        table.add(self._task("T1", execute_at=500.0))
        table.reschedule("T1", delay_seconds=60)
        self.assertEqual(table.get("T1")["execute_at"], 1060.0)
        self.assertEqual(table.get("T1")["attempts"], 1)

    def test_prune_pending_never(self):
        table = self._table(retention=1)
        table.add(self._task("T1", execute_at=1.0))
        self.assertEqual(table.prune_candidates(now=10_000_000.0), [])

    def test_prune_sent_by_executed_at(self):
        table = self._table(retention=1)
        table.add(self._task("T1", executed=True, executed_at=1000.0))
        self.assertEqual(table.prune_candidates(now=1000.0 + 86401), ["T1"])

    def test_prune_failed_by_execute_at(self):
        table = self._table(retention=1)
        table.add(self._task("T1", error="boom", execute_at=1000.0))
        self.assertEqual(table.prune_candidates(now=1000.0 + 86401), ["T1"])

    def test_prune_respects_window(self):
        table = self._table(retention=3)
        table.add(self._task("T1", executed=True, executed_at=1000.0))
        self.assertEqual(table.prune_candidates(now=1000.0 + 86400), [])

    def test_json_roundtrip(self):
        table = self._table()
        table.add(self._task("T1"))
        restored = qt.TaskTable.from_dict(table.to_dict(), history_keep_days=3)
        self.assertIn("T1", restored.tasks)

    def test_from_dict_garbage(self):
        for value in (None, [], "x", {"tasks": "bad"}):
            with self.subTest(value=value):
                self.assertEqual(qt.TaskTable.from_dict(value).tasks, {})

    def test_file_roundtrip(self):
        table = self._table()
        table.add(self._task("T1"))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "tasks.json"
            self.assertTrue(table.save(path))
            loaded = self._table()
            self.assertTrue(loaded.load(path))
            self.assertIn("T1", loaded.tasks)

    def test_load_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(self._table().load(Path(tmp) / "nope.json"))

    def test_load_bad_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tasks.json"
            path.write_bytes(b"not json")
            self.assertFalse(self._table().load(path))


class StatusTextTest(unittest.TestCase):
    def test_statuses(self):
        self.assertEqual(qt.task_status({"executed": True}, now=0), "✅已发送")
        self.assertEqual(qt.task_status({"error": "x"}, now=0), "❌失败")
        self.assertEqual(qt.task_status({"execute_at": 0}, now=100), "⏳发送中")
        self.assertEqual(qt.task_status({"execute_at": 500}, now=100), "⏳等待中")

    def test_list_empty(self):
        self.assertIn("暂无", qt.render_task_list([], now=0))

    def test_list_sorted(self):
        text = qt.render_task_list(
            [
                {"id": "B", "execute_at": 200, "execute_time_str": "t2", "target_group": "g"},
                {"id": "A", "execute_at": 100, "execute_time_str": "t1", "target_group": "g"},
            ],
            now=0,
        )
        self.assertLess(text.index("🆔 A"), text.index("🆔 B"))


class AdminTest(unittest.TestCase):
    def test_trusted_role_platform(self):
        ok, _ = qt.check_admin({"platform": "aiocqhttp", "role": "admin"})
        self.assertTrue(ok)
        ok, reason = qt.check_admin({"platform": "aiocqhttp", "role": "member"})
        self.assertFalse(ok)
        self.assertIn("仅管理员", reason)

    def test_is_admin_flag_wins(self):
        self.assertTrue(qt.check_admin({"platform": "aiocqhttp", "is_admin": True, "role": "member"})[0])
        self.assertFalse(qt.check_admin({"platform": "aiocqhttp", "is_admin": False, "role": "owner"})[0])

    def test_allowlist_platform(self):
        ok, _ = qt.check_admin(
            {"platform": "qq_official", "sender_id": "OP1"}, admin_ids=["OP1"]
        )
        self.assertTrue(ok)

    def test_allowlist_denies_with_id_echo(self):
        ok, reason = qt.check_admin(
            {"platform": "qq_official", "sender_id": "OP9"}, admin_ids=["OP1"]
        )
        self.assertFalse(ok)
        self.assertIn("OP9", reason)

    def test_empty_allowlist_explains(self):
        ok, reason = qt.check_admin({"platform": "qq_official", "sender_id": "OP9"})
        self.assertFalse(ok)
        self.assertIn("admin_ids", reason)


class CreateTaskTest(unittest.TestCase):
    def _task(self, execute_at: float = 2_000_000_000.0) -> dict:
        return qt.build_task(
            task_id="T1",
            creator="u1",
            target_group="123456789",
            target_chat="123456789",
            execute_at=execute_at,
            snapshot=qt.snapshot_segments([seg("text", text="hi")]),
            now=1_900_000_000.0,
        )

    def test_fields(self):
        task = self._task()
        self.assertEqual(task["id"], "T1")
        self.assertEqual(task["creator"], "u1")
        self.assertFalse(task["executed"])
        self.assertEqual(task["error"], "")
        self.assertIn("execute_time_str", task)
        for key in qt.SNAPSHOT_KEYS:
            self.assertIn(key, task)

    def test_render_created(self):
        text = qt.render_created(self._task(), platform="aiocqhttp")
        self.assertIn("✅ 定时转发已预约", text)
        self.assertIn("🆔 T1", text)
        self.assertNotIn("降级提示", text)

    def test_render_created_with_degraded_note(self):
        task = self._task()
        task["ats"] = ["1"]
        text = qt.render_created(task, platform="qq_official")
        self.assertIn("降级提示", text)


class PluginTest(unittest.TestCase):
    def setUp(self) -> None:
        platform_api.reset_client()
        self.shell = sup.activate(qt)
        self.client = sup.RecordingClient(
            supported=("session.context", "message.send_text", "message.send_image"),
            results={
                "session.context": sup.qq_context(role="admin", is_admin=True),
                "message.send_text": {"message_id": "m1"},
            },
        )
        self.platform = sup.fake_platform(self.client)
        self.platform.__enter__()

    def tearDown(self) -> None:
        self.platform.__exit__(None, None, None)
        platform_api.reset_client()

    def test_tools_registered(self):
        names = self.shell.tool_names()
        for expected in (
            "timer_create",
            "timer_parse_time",
            "timer_list",
            "timer_cancel",
            "timer_run_due",
            "timer_prune_history",
            "timer_capabilities",
        ):
            self.assertIn(expected, names)

    def test_parse_time_tool(self):
        result = self.shell.call("timer_parse_time", {"time_spec": "99天"})
        self.assertFalse(result["ok"])
        self.assertIn("最多预约", result["error"])

    def test_parse_time_tool_ok(self):
        result = self.shell.call("timer_parse_time", {"time_spec": "30分钟"})
        self.assertTrue(result["ok"])
        self.assertIn("execute_time_str", result)

    def test_create_requires_segments(self):
        result = self.shell.call(
            "timer_create",
            {"time_spec": "30分钟", "segments": [], "platform": "aiocqhttp", "creator": "u1"},
        )
        self.assertFalse(result["ok"])
        self.assertIn("segments", result["error"])

    def test_create_accepts_unknown_segment_as_text(self):
        """未知段会折成 [location] 文本，所以仍算有内容 —— 与快照逻辑一致。"""
        result = self.shell.call(
            "timer_create",
            {
                "time_spec": "30分钟",
                "segments": [seg("location", lat=1)],
                "platform": "aiocqhttp",
                "creator": "u1",
                "cache_media": False,
            },
        )
        self.assertTrue(result["ok"])
        self.assertIn("location", result["summary"])

    def test_create_rejects_truly_empty(self):
        result = self.shell.call(
            "timer_create",
            {
                "time_spec": "30分钟",
                "segments": [seg("image", url="")],
                "platform": "aiocqhttp",
                "creator": "u1",
                "cache_media": False,
            },
        )
        self.assertFalse(result["ok"])
        self.assertIn("没有可转发的内容", result["error"])

    def test_create_denied_for_non_admin(self):
        client = sup.RecordingClient(
            supported=("session.context",),
            results={"session.context": sup.qq_context(role="member", is_admin=False)},
        )
        with sup.fake_platform(client):
            result = self.shell.call(
                "timer_create",
                {"time_spec": "30分钟", "segments": [seg("text", text="x")], "cache_media": False},
            )
        self.assertFalse(result["ok"])
        self.assertIn("仅管理员", result["error"])

    def test_create_ok_as_admin_without_media(self):
        result = self.shell.call(
            "timer_create",
            {
                "time_spec": "30分钟",
                "segments": [seg("text", text="开会了")],
                "cache_media": False,
                "target_group": "123456789",
            },
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["task"]["text"], "开会了")
        self.assertEqual(result["task"]["target_group"], "123456789")

    def test_create_rejects_group_on_non_numeric_platform(self):
        result = self.shell.call(
            "timer_create",
            {
                "time_spec": "30分钟",
                "segments": [seg("text", text="x")],
                "cache_media": False,
                "platform": "qq_official",
                "target_group": "123456789",
            },
        )
        self.assertFalse(result["ok"])
        self.assertIn("不支持用群号", result["error"])

    def test_list_and_cancel(self):
        created = self.shell.call(
            "timer_create",
            {
                "time_spec": "30分钟",
                "segments": [seg("text", text="x")],
                "cache_media": False,
                "creator": "u1",
                "platform": "aiocqhttp",
            },
        )
        self.assertTrue(created["ok"])
        listed = self.shell.call("timer_list", {"creator": "u1"})
        self.assertEqual(listed["count"], 1)
        task_id = listed["tasks"][0]["id"]
        cancelled = self.shell.call("timer_cancel", {"task_id": task_id, "creator": "u1"})
        self.assertTrue(cancelled["ok"])
        self.assertEqual(self.shell.call("timer_list", {"creator": "u1"})["count"], 0)

    def test_cancel_missing(self):
        result = self.shell.call("timer_cancel", {"task_id": "nope", "creator": "u1"})
        self.assertFalse(result["ok"])

    def test_cancel_requires_id(self):
        result = self.shell.call("timer_cancel", {})
        self.assertFalse(result["ok"])

    def test_cancel_other_users_task_denied(self):
        created = self.shell.call(
            "timer_create",
            {
                "time_spec": "30分钟",
                "segments": [seg("text", text="x")],
                "cache_media": False,
                "creator": "u1",
                "platform": "aiocqhttp",
            },
        )
        task_id = created["task"]["id"]
        # 上下文是 admin，所以管理员能取消别人的；换成非 admin 上下文则被拒。
        plugin = self.shell.instance
        plugin.require_admin = True
        member = sup.RecordingClient(
            supported=("session.context",),
            results={"session.context": sup.qq_context(role="member", is_admin=False)},
        )
        with sup.fake_platform(member):
            result = self.shell.call("timer_cancel", {"task_id": task_id, "creator": "u2"})
        self.assertFalse(result["ok"])
        self.assertIn("只能取消自己", result["error"])

    def test_run_due_dry_run(self):
        result = self.shell.call("timer_run_due", {"dry_run": True, "now": 1e12})
        self.assertTrue(result["ok"])
        self.assertTrue(result["dry_run"])

    def test_run_due_nothing_due(self):
        result = self.shell.call("timer_run_due", {"now": 0})
        self.assertEqual(result["due_count"], 0)

    def test_run_due_sends_text_once_and_reports_unsupported(self):
        """前缀 + 正文合并成一条；face 段宿主发不出去，要如实上报。"""
        plugin = self.shell.instance
        task = qt.build_task(
            task_id="T1",
            creator="u1",
            target_group="g",
            target_chat="chat-1",
            execute_at=1.0,
            snapshot=qt.snapshot_segments([seg("text", text="hi"), seg("face", id="1")]),
            now=0.0,
        )
        plugin.table.add(task)
        result = self.shell.call("timer_run_due", {"platform": "aiocqhttp"})
        self.assertEqual(result["sent"], ["T1"])
        self.assertEqual(self.client.count("message.send_text"), 1)
        sent = self.client.params_of("message.send_text")[0]
        self.assertEqual(sent["chat_id"], "chat-1")
        self.assertIn("hi", sent["text"])
        self.assertTrue(any("unsupported" in item for item in result["failed"]))
        self.assertEqual(result["failed"][-1]["unsupported"], ["face"])

    def test_run_due_sends_image(self):
        plugin = self.shell.instance
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "a.png"
            image.write_bytes(b"png")
            task = qt.build_task(
                task_id="T1",
                creator="u1",
                target_group="g",
                target_chat="chat-1",
                execute_at=1.0,
                snapshot=qt.snapshot_segments([seg("image", url=str(image))]),
                now=0.0,
            )
            plugin.table.add(task)
            result = self.shell.call("timer_run_due", {"platform": "aiocqhttp"})
            self.assertEqual(result["sent"], ["T1"])
            self.assertEqual(self.client.count("message.send_image"), 1)
            self.assertEqual(
                self.client.params_of("message.send_image")[0]["image"], str(image)
            )

    def test_run_due_marks_error_when_media_missing(self):
        """媒体缺失时必须标 error 且**一条都不发**，不能只发前缀。"""
        plugin = self.shell.instance
        task = qt.build_task(
            task_id="T1",
            creator="u1",
            target_group="g",
            target_chat="chat-1",
            execute_at=1.0,
            snapshot=qt.snapshot_segments([seg("text", text="hi")]),
            now=0.0,
        )
        task["images"] = ["/nope/x.png"]
        plugin.table.add(task)
        result = self.shell.call("timer_run_due", {"platform": "aiocqhttp"})
        self.assertEqual(result["sent"], [])
        self.assertEqual(self.client.count("message.send_text"), 0)
        self.assertEqual(plugin.table.get("T1")["error"], "媒体文件缺失或已过期")

    def test_run_due_claims_and_releases(self):
        plugin = self.shell.instance
        plugin.table.add(
            qt.build_task(
                task_id="T1",
                creator="u1",
                target_group="g",
                target_chat="c",
                execute_at=1.0,
                snapshot=qt.snapshot_segments([seg("text", text="hi")]),
                now=0.0,
            )
        )
        self.shell.call("timer_run_due", {"platform": "aiocqhttp"})
        self.assertEqual(plugin.table.sending, set())

    def test_prune_history(self):
        plugin = self.shell.instance
        plugin.table.add({"id": "T1", "executed": True, "executed_at": 1.0, "creator": "u"})
        plugin.table.add({"id": "T2", "execute_at": 9e12, "creator": "u"})
        result = self.shell.call("timer_prune_history", {"now": 1e9})
        self.assertEqual(result["removed"], ["T1"])
        self.assertIsNotNone(plugin.table.get("T2"))

    def test_prune_dry_run(self):
        plugin = self.shell.instance
        plugin.table.add({"id": "T1", "executed": True, "executed_at": 1.0, "creator": "u"})
        result = self.shell.call("timer_prune_history", {"now": 1e9, "dry_run": True})
        self.assertEqual(result["candidates"], ["T1"])
        self.assertIsNotNone(plugin.table.get("T1"))

    def test_capabilities(self):
        result = self.shell.call("timer_capabilities", {})
        self.assertIn("message.send_text", result["required"])
        self.assertIn("message.send_file", result["unimplemented_actions"])
        self.assertIn("record", result["unsendable_segment_kinds"])
        self.assertIn("cron", result["note"])


class NoPlatformTest(unittest.TestCase):
    """没有平台客户端时：占位符必须抛异常，不能假装成功。"""

    def setUp(self) -> None:
        platform_api.reset_client()
        self.shell = sup.activate(qt)

    def tearDown(self) -> None:
        platform_api.reset_client()

    def test_run_due_raises_without_platform(self):
        plugin = self.shell.instance
        plugin.require_admin = False
        plugin.table.add(
            qt.build_task(
                task_id="T1",
                creator="u1",
                target_group="g",
                target_chat="c",
                execute_at=1.0,
                snapshot=qt.snapshot_segments([seg("text", text="hi")]),
                now=0.0,
            )
        )
        with self.assertRaises(platform_api.PlatformCapabilityMissing) as ctx:
            self.shell.call("timer_run_due", {})
        self.assertEqual(ctx.exception.action, "message.send_text")

    def test_create_works_without_platform(self):
        """创建任务本身不需要平台（无媒体、免管理员）。"""
        plugin = self.shell.instance
        plugin.require_admin = False
        result = self.shell.call(
            "timer_create",
            {
                "time_spec": "30分钟",
                "segments": [seg("text", text="x")],
                "cache_media": False,
                "creator": "u1",
                "platform": "aiocqhttp",
            },
        )
        self.assertTrue(result["ok"])


class ManifestTest(unittest.TestCase):
    def test_manifest_matches_code(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_text("utf-8"))
        self.assertEqual(tuple(data["requires_actions"]), qt.REQUIRED_ACTIONS)
        self.assertEqual(data["status"], "partial")

    def test_actions_in_catalog(self):
        for action in qt.REQUIRED_ACTIONS:
            with self.subTest(action=action):
                platform_api.spec(action)

    def test_missing_actions_are_not_implemented_by_this_plugin(self):
        """``MISSING_ACTIONS`` 的语义是「**本插件**还没实现」，不是「目录里没有」。

        这条原本写的是 ``assertNotIn(action, platform_api.CATALOG)`` ——
        那在当初成立（CATALOG 只有两个通用动作），但它把**两个不同的事实**
        混成了一个断言：

        1. 平台根本没有这个动作（``message.send_record`` / ``message.send_video``
           / ``media.download_local``）—— 那是真缺口；
        2. 平台有这个动作，但本插件还没接上（``message.send_file`` 现在就是
           这一类：框架与 QQ 适配器都已实现，本插件的转发循环仍只发
           text / image）。

        第 2 类会随着适配器补动作**自然地从「目录里没有」变成「目录里有」**，
        而那不代表本插件的行为变了。所以断言改成钉住本插件自己的契约：
        这些动作不能同时出现在 ``REQUIRED_ACTIONS``（声称要用的）里。
        """
        for action in qt.MISSING_ACTIONS:
            with self.subTest(action=action):
                self.assertNotIn(
                    action,
                    qt.REQUIRED_ACTIONS,
                    f"{action} 同时出现在 REQUIRED 与 MISSING 里，声明自相矛盾",
                )


if __name__ == "__main__":
    unittest.main()
