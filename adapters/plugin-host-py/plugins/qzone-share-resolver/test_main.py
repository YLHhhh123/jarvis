"""``qzone-share-resolver`` 的测试。

解析逻辑（卡片 / 媒体 / 转发计划）是纯函数，重点覆盖；
取详情走本地假 qzone 客户端，不碰外网也不碰真实 QQ。

跑法（在 ``adapters/plugin-host-py`` 下）::

    python -m unittest discover -s plugins -p "test_*.py" -v
"""

from __future__ import annotations

import base64
import json
import sys
import unittest
from pathlib import Path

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
# 造卡片
# ---------------------------------------------------------------------------


def schema_card(uin: str = "123456", cellid: str = "a1b2c3") -> dict:
    """形态 A：``mqqapi://qzoneschema/?schema=<base64>`` 包在 json 段里。"""
    inner = f"mqzone://arouse/detail?appid=311&uin={uin}&cellid={cellid}&sm=1"
    encoded = base64.b64encode(inner.encode("utf-8")).decode("ascii")
    payload = {
        "app": "com.tencent.qzone",
        "meta": {"title": "动态"},
        "biz": plugin_main.QZONE_SHARE_BIZ,
        "url": f"mqqapi://qzoneschema/?schema={encoded}",
    }
    return {
        "message_id": 1,
        "message": [
            {"type": "json", "data": {"data": json.dumps(payload, ensure_ascii=False)}}
        ],
    }


def link_card(uin: str = "654321", cellid: str = "d4e5f6") -> dict:
    """形态 B：``qzone.qq.com/l?...u=...&i=...``。"""
    inner = f"https://qzone.qq.com/l?clicktime=1&u={uin}&i={cellid}&n=1"
    payload = {"biz": plugin_main.QZONE_SHARE_BIZ, "url": inner}
    return {
        "message_id": 2,
        "message": [
            {"type": "json", "data": {"data": json.dumps(payload, ensure_ascii=False)}}
        ],
    }


def html_escaped_card() -> str:
    """真实卡片形态：data.data 是 **HTML 转义** 过的 JSON 字符串。"""
    inner = "mqzone://arouse/detail?uin=777888&cellid=abcdef"
    encoded = base64.b64encode(inner.encode("utf-8")).decode("ascii")
    raw = json.dumps(
        {
            "biz": plugin_main.QZONE_SHARE_BIZ,
            "url": f"mqqapi://qzoneschema/?schema={encoded}",
        },
        ensure_ascii=False,
    )
    # 模拟 QQ 的两处转义：引号变 &quot;、斜杠变 \/
    return raw.replace('"', "&quot;").replace("/", "\\/")


# ---------------------------------------------------------------------------
# 卡片解析
# ---------------------------------------------------------------------------


class ParseCardTests(unittest.TestCase):
    def test_schema_base64_path(self) -> None:
        result = plugin_main.parse_share_card(schema_card("111", "aaa111"))
        assert result is not None
        self.assertEqual(result["uin"], "111")
        self.assertEqual(result["cellid"], "aaa111")
        self.assertEqual(result["via"], "schema")

    def test_link_path(self) -> None:
        result = plugin_main.parse_share_card(link_card("222", "bbb222"))
        assert result is not None
        self.assertEqual(result["uin"], "222")
        self.assertEqual(result["cellid"], "bbb222")
        self.assertIn(result["via"], ("link", "mixed"))

    def test_html_escaped_string_input(self) -> None:
        """真实卡片带 &quot; 与 \\/ —— 必须先 unescape 再匹配。"""
        result = plugin_main.parse_share_card(html_escaped_card())
        assert result is not None, "HTML 转义后的卡片必须能解析"
        self.assertEqual(result["uin"], "777888")
        self.assertEqual(result["cellid"], "abcdef")

    def test_plain_json_string_input(self) -> None:
        """接受裸 JSON 文本（用户直接把 data.data 贴进来）。"""
        raw = json.dumps(
            {
                "biz": plugin_main.QZONE_SHARE_BIZ,
                "url": "https://qzone.qq.com/l?u=333&i=ccc333",
            }
        )
        result = plugin_main.parse_share_card(raw)
        assert result is not None
        self.assertEqual(result["uin"], "333")

    def test_whole_message_fulltext_fallback(self) -> None:
        """卡片塞在意料之外的层级时靠 JSON 全文兜底。"""
        weird = {
            "message": [
                {"type": "text", "data": {"text": "看这个"}},
                {
                    "type": "mqqapi",
                    "data": {
                        # 不是标准的 type=json，也没有 data.data
                        "nested": {
                            "deep": "mqzone://arouse/detail?uin=444&cellid=ddd444"
                        }
                    },
                },
            ]
        }
        result = plugin_main.parse_share_card(weird)
        assert result is not None, "全文兜底必须生效"
        self.assertEqual(result["uin"], "444")

    def test_schema_and_link_mixed(self) -> None:
        """schema 只给 uin、链接只给 cellid 时要拼起来。"""
        inner = "mqzone://arouse/detail?uin=555"
        encoded = base64.b64encode(inner.encode("utf-8")).decode("ascii")
        card = {
            "message": [
                {
                    "type": "json",
                    "data": {
                        "data": json.dumps(
                            {
                                "biz": plugin_main.QZONE_SHARE_BIZ,
                                "a": f"mqqapi://qzoneschema/?schema={encoded}",
                                "b": "https://qzone.qq.com/l?i=eee555",
                            }
                        )
                    },
                }
            ]
        }
        result = plugin_main.parse_share_card(card)
        assert result is not None
        self.assertEqual(result["uin"], "555")
        self.assertEqual(result["cellid"], "eee555")
        self.assertEqual(result["via"], "mixed")

    def test_non_qzone_card_returns_none(self) -> None:
        card = {"message": [{"type": "json", "data": {"data": '{"app":"other"}'}}]}
        self.assertIsNone(plugin_main.parse_share_card(card))

    def test_empty_input_returns_none(self) -> None:
        self.assertIsNone(plugin_main.parse_share_card(""))
        self.assertIsNone(plugin_main.parse_share_card({}))

    def test_bad_base64_falls_back_to_link(self) -> None:
        """坏 base64 不能炸；有链接就靠链接。"""
        card = {
            "message": [
                {
                    "type": "json",
                    "data": {
                        "data": json.dumps(
                            {
                                "biz": plugin_main.QZONE_SHARE_BIZ,
                                "bad": "qzoneschema/?schema=!!!not-base64!!!",
                                "good": "https://qzone.qq.com/l?u=666&i=fff666",
                            }
                        )
                    },
                }
            ]
        }
        result = plugin_main.parse_share_card(card)
        assert result is not None
        self.assertEqual(result["uin"], "666")


# ---------------------------------------------------------------------------
# 媒体提取
# ---------------------------------------------------------------------------


class ExtractMediaTests(unittest.TestCase):
    def test_image_by_extension(self) -> None:
        raw = {"feedphoto": [{"url": "https://x.com/a.jpg"}]}
        media = plugin_main.extract_media(raw)
        self.assertEqual(len(media), 1)
        self.assertEqual(media[0]["kind"], "image")

    def test_video_by_key(self) -> None:
        raw = {"video": [{"play_url": "https://x.com/b"}]}
        media = plugin_main.extract_media(raw)
        self.assertEqual(media[0]["kind"], "video")

    def test_video_by_extension(self) -> None:
        raw = {"whatever": "https://x.com/c.mp4"}
        self.assertEqual(plugin_main.extract_media(raw)[0]["kind"], "video")

    def test_protocol_relative_url_is_normalized(self) -> None:
        raw = {"url": "//x.com/a.png"}
        media = plugin_main.extract_media(raw)
        self.assertEqual(media[0]["source"], "https://x.com/a.png")

    def test_escaped_slashes_are_normalized(self) -> None:
        raw = {"url": "https://x.com\\/a.png"}
        self.assertEqual(
            plugin_main.extract_media(raw)[0]["source"], "https://x.com/a.png"
        )

    def test_url_without_image_extension_or_key_is_ignored(self) -> None:
        """既不在图片 key 里、也没有图片扩展名的 URL 一律不收。

        这是原插件的实际口径：动态里混着大量统计上报 / 跳转链接，
        全收进来会得到一堆噪音。
        """
        raw = {"avatar": "https://x.com/avatar", "share": "https://x.com/s?id=1"}
        self.assertEqual(plugin_main.extract_media(raw), [])

    def test_extension_match_wins_over_key_name(self) -> None:
        """已知噪点，原实现就这样：扩展名命中就收，不看 key 是不是 icon。

        真实动态里的 ``icon: xxx.png`` 会被当成图片。这里**如实保留**这个行为
        （与旧实现一致），并在 README 的「已知问题」里写明。
        """
        raw = {"icon": "https://x.com/i.png?t=1"}
        media = plugin_main.extract_media(raw)
        self.assertEqual(len(media), 1)
        self.assertEqual(media[0]["kind"], "image")

    def test_dedup_and_order_preserved(self) -> None:
        raw = [
            {"url": "https://x.com/1.jpg"},
            {"url": "https://x.com/2.jpg"},
            {"url": "https://x.com/1.jpg"},
        ]
        media = plugin_main.extract_media(raw)
        self.assertEqual([m["source"] for m in media], ["https://x.com/1.jpg", "https://x.com/2.jpg"])

    def test_include_video_false_filters_videos(self) -> None:
        raw = {"video": [{"play_url": "https://x.com/v.mp4"}], "photo": [{"url": "https://x.com/p.jpg"}]}
        media = plugin_main.extract_media(raw, include_video=False)
        self.assertEqual([m["kind"] for m in media], ["image"])

    def test_max_items_cap(self) -> None:
        raw = [{"url": f"https://x.com/{i}.jpg"} for i in range(20)]
        self.assertEqual(len(plugin_main.extract_media(raw, max_items=3)), 3)

    def test_nested_structure(self) -> None:
        raw = {"a": {"b": [{"c": {"url": "https://x.com/deep.gif"}}]}}
        self.assertEqual(len(plugin_main.extract_media(raw)), 1)

    def test_non_url_strings_ignored(self) -> None:
        raw = {"text": "这不是链接", "url": "ftp://x.com/a.jpg"}
        self.assertEqual(plugin_main.extract_media(raw), [])


# ---------------------------------------------------------------------------
# 转发计划
# ---------------------------------------------------------------------------


class ForwardPlanTests(unittest.TestCase):
    def test_blocks_include_summary_then_media(self) -> None:
        plan = plugin_main.build_forward_plan(
            uin="1",
            name="老王",
            summary="今天天气不错",
            media=[{"kind": "image", "source": "https://x/a.jpg"}],
        )
        self.assertEqual([b["type"] for b in plan["blocks"]], ["text", "image"])
        self.assertFalse(plan["empty"])

    def test_empty_plan(self) -> None:
        plan = plugin_main.build_forward_plan(uin="1")
        self.assertTrue(plan["empty"])
        self.assertEqual(plan["media_count"], 0)

    def test_max_media_cap(self) -> None:
        media = [{"kind": "image", "source": f"https://x/{i}.jpg"} for i in range(20)]
        plan = plugin_main.build_forward_plan(uin="1", media=media, max_media=3)
        self.assertEqual(plan["media_count"], 3)

    def test_include_video_false_filters(self) -> None:
        media = [
            {"kind": "image", "source": "https://x/a.jpg"},
            {"kind": "video", "source": "https://x/b.mp4"},
        ]
        plan = plugin_main.build_forward_plan(uin="1", media=media, include_video=False)
        self.assertEqual([m["kind"] for m in plan["media"]], ["image"])

    def test_note_says_it_is_not_a_send(self) -> None:
        plan = plugin_main.build_forward_plan(uin="1")
        self.assertIn("不是转发动作", plan["note"])

    def test_empty_source_is_dropped(self) -> None:
        media = [{"kind": "image", "source": ""}, {"kind": "image", "source": "https://x/a.jpg"}]
        plan = plugin_main.build_forward_plan(uin="1", media=media)
        self.assertEqual(plan["media_count"], 1)


class SummaryTextTests(unittest.TestCase):
    def test_renders_name_summary_and_media(self) -> None:
        plan = plugin_main.build_forward_plan(
            uin="1",
            name="老王",
            summary="正文",
            media=[
                {"kind": "image", "source": "https://x/a.jpg"},
                {"kind": "video", "source": "https://x/b.mp4"},
            ],
        )
        text = plugin_main.format_summary(plan)
        self.assertIn("老王", text)
        self.assertIn("正文", text)
        self.assertIn("1 张图 / 1 个视频", text)
        self.assertIn("https://x/a.jpg", text)

    def test_no_media_says_so(self) -> None:
        plan = plugin_main.build_forward_plan(uin="1", name="x", summary="y")
        self.assertIn("没有媒体", plugin_main.format_summary(plan))


# ---------------------------------------------------------------------------
# 插件入口
# ---------------------------------------------------------------------------


class PluginTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = testing.FakeKbServer(with_qzone=True)
        self.server.__enter__()
        self.addCleanup(self.server.__exit__, None, None, None)

    def make_plugin(self, **overrides) -> "plugin_main.QzoneShareResolver":
        plugin = plugin_main.QzoneShareResolver()
        plugin.cfg.update({"qzone_api_base": self.server.base_url})
        plugin.cfg.update(overrides)
        return plugin

    def test_parse_tool_ok(self) -> None:
        plugin = self.make_plugin()
        result = plugin.tool_parse({"card": json.dumps(schema_card("999", "abc999"))})
        self.assertTrue(result["ok"])
        self.assertEqual(result["uin"], "999")

    def test_parse_tool_rejects_empty(self) -> None:
        self.assertFalse(self.make_plugin().tool_parse({"card": "  "})["ok"])

    def test_parse_tool_explains_what_input_is_needed(self) -> None:
        result = self.make_plugin().tool_parse({"card": '{"app":"other"}'})
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "not_qzone_card")
        self.assertIn("type=json", result["error"])

    def test_resolve_without_qzone_client_says_partial(self) -> None:
        """没配 qzone_api_base → 明确说缺登录态，而不是回空动态。"""
        plugin = self.make_plugin(qzone_api_base="")
        result = plugin.tool_resolve({"card": json.dumps(schema_card())})
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "detail_unavailable")
        self.assertIn("登录态", result["error"])
        # 卡片解析本身是成功的
        self.assertIn("uin", result["parsed"])

    def test_resolve_end_to_end(self) -> None:
        plugin = self.make_plugin()
        self.server.qzone.seed(
            "123456",
            "a1b2c3",
            summary="今天去了海边",
            nickname="老王",
            raw={
                "feedphoto": [{"url": "https://img.example.com/1.jpg"}],
                "video": [{"play_url": "https://img.example.com/v.mp4"}],
            },
        )
        result = plugin.tool_resolve({"card": json.dumps(schema_card())})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["plan"]["name"], "老王")
        self.assertEqual(result["plan"]["media_count"], 2)
        self.assertIn("今天去了海边", result["text"])

    def test_resolve_missing_feed_is_reported(self) -> None:
        plugin = self.make_plugin()
        # cellid 必须是 hex（真实值是 hex）；否则卡片解析阶段就会被判不是空间卡片。
        result = plugin.tool_resolve({"card": json.dumps(schema_card("111", "dead0001"))})
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "detail_unavailable")
        self.assertIn("404", result["error"])

    def test_resolve_respects_max_media(self) -> None:
        plugin = self.make_plugin(max_media=2)
        self.server.qzone.seed(
            "123456",
            "a1b2c3",
            raw=[{"url": f"https://img.example.com/{i}.jpg"} for i in range(10)],
        )
        result = plugin.tool_resolve({"card": json.dumps(schema_card())})
        self.assertEqual(result["plan"]["media_count"], 2)

    def test_resolve_excludes_video_when_configured(self) -> None:
        plugin = self.make_plugin(include_video=False)
        self.server.qzone.seed(
            "123456",
            "a1b2c3",
            raw={
                "video": [{"play_url": "https://x.com/v.mp4"}],
                "photo": [{"url": "https://x.com/p.jpg"}],
            },
        )
        result = plugin.tool_resolve({"card": json.dumps(schema_card())})
        self.assertEqual([m["kind"] for m in result["plan"]["media"]], ["image"])

    def test_extract_tool(self) -> None:
        plugin = self.make_plugin()
        raw = json.dumps({"feedphoto": [{"url": "https://x.com/a.jpg"}]})
        result = plugin.tool_extract({"raw": raw})
        self.assertTrue(result["ok"])
        self.assertEqual(result["count"], 1)

    def test_extract_tool_rejects_bad_json(self) -> None:
        result = self.make_plugin().tool_extract({"raw": "{not json"})
        self.assertFalse(result["ok"])
        self.assertIn("不是合法 JSON", result["error"])

    def test_capability_report_lists_gaps(self) -> None:
        report = self.make_plugin().tool_capability({})
        self.assertEqual(report["status"], "partial")
        joined = " ".join(report["missing"])
        for gap in ("引用消息", "get_msg", "登录态", "合并转发"):
            self.assertIn(gap, joined)
        self.assertTrue(report["inputs"]["detail"].startswith("qzone_api_base"))

    def test_qzone_client_down_is_reported(self) -> None:
        plugin = self.make_plugin(qzone_api_base="http://127.0.0.1:1")
        result = plugin.tool_resolve({"card": json.dumps(schema_card())})
        self.assertFalse(result["ok"])
        self.assertIn("连不上", result["error"])


class DeclarationTests(unittest.TestCase):
    def test_tools_registered(self) -> None:
        import plugin_api

        registry = plugin_api.default_registry()
        self.assertIn("qzone-share-resolver", registry.plugins)
        for name in (
            "qzone_parse_card",
            "qzone_resolve_share",
            "qzone_capability",
            "qzone_extract_media",
        ):
            self.assertIn(name, registry.tools)


if __name__ == "__main__":
    unittest.main()
