"""webchat 的单元测试。

七块：

1. HTML 转义与图片代理 —— 转义、代理只认 http(s)、SSRF 拒绝
2. origin —— 组装、解析、图标
3. 会话列表 —— 三份响应合成、剔自己、补全未在最近联系人的群
4. 消息渲染 —— 段渲染、**XSS 全转义**、share 链接 scheme 校验
5. 历史 —— NapCat 形状转换、去重、上限
6. 通道 —— 追加、去重、事件序号、since 轮询、快照
7. 路由与工具 —— 各 handler 直调、发送校验、缺能力 503

**不真起 HTTP 服务**（`handle_*` 直接调），也不发任何出网请求。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent.parent
for candidate in (str(HOST_DIR), str(HERE)):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

import platform_api  # noqa: E402
import plugin_test_support as sup  # noqa: E402

wc = sup.load_plugin_module(HERE, alias="webchat")


def seg(seg_type: str, **data) -> dict:
    return {"type": seg_type, "data": data}


def raw_message(*, user_id: str = "42", text: str = "hi", ts: int = 1787104800, card: str = "") -> dict:
    return {
        "message_id": f"m-{user_id}-{ts}",
        "time": ts,
        "sender": {"user_id": user_id, "card": card, "nickname": user_id},
        "segments": [seg("text", text=text)],
    }


class EscapeTest(unittest.TestCase):
    def test_basic(self):
        self.assertEqual(wc.escape_html("<b>"), "&lt;b&gt;")

    def test_quotes(self):
        self.assertIn("&quot;", wc.escape_html('"'))

    def test_none(self):
        self.assertEqual(wc.escape_html(None), "")

    def test_number(self):
        self.assertEqual(wc.escape_html(42), "42")


class ProxyTest(unittest.TestCase):
    def test_http_wrapped(self):
        url = wc.proxy_url("http://x/a.png")
        self.assertTrue(url.startswith("/api/img_proxy?url="))

    def test_https_wrapped(self):
        self.assertTrue(wc.proxy_url("https://x/a.png").startswith("/api/img_proxy?url="))

    def test_local_path_passthrough(self):
        self.assertEqual(wc.proxy_url("/local/a.png"), "/local/a.png")

    def test_empty(self):
        self.assertEqual(wc.proxy_url(""), "")
        self.assertEqual(wc.proxy_url(None), "")

    def test_quoted_safely(self):
        url = wc.proxy_url("http://x/a.png?b=1&c=2")
        self.assertIn("%26", url)  # & 必须被编码

    def test_safe_target(self):
        self.assertTrue(wc.is_safe_proxy_target("http://x/a.png"))
        self.assertTrue(wc.is_safe_proxy_target("https://x/a.png"))

    def test_unsafe_schemes(self):
        for bad in ("file:///etc/passwd", "gopher://x", "ftp://x", "javascript:alert(1)", "", "x"):
            with self.subTest(bad=bad):
                self.assertFalse(wc.is_safe_proxy_target(bad))


class OriginTest(unittest.TestCase):
    def test_make_group(self):
        self.assertEqual(wc.make_origin("qq", "group", "123"), "qq:GroupMessage:123")

    def test_make_friend(self):
        self.assertEqual(wc.make_origin("qq", "friend", "42"), "qq:FriendMessage:42")

    def test_make_default_platform(self):
        self.assertTrue(wc.make_origin("", "group", "1").startswith("unknown:"))

    def test_parse_group(self):
        self.assertEqual(wc.parse_origin("qq:GroupMessage:123"), ("group", "123"))

    def test_parse_friend(self):
        self.assertEqual(wc.parse_origin("qq:FriendMessage:42"), ("friend", "42"))

    def test_parse_two_parts(self):
        self.assertEqual(wc.parse_origin("GroupMessage:123"), ("group", "123"))

    def test_parse_fallback(self):
        self.assertEqual(wc.parse_origin("123"), ("group", "123"))

    def test_icon(self):
        self.assertEqual(wc.icon_of("group"), "群")
        self.assertEqual(wc.icon_of("friend"), "私")


class ConversationsTest(unittest.TestCase):
    def test_basic(self):
        result = wc.build_conversations(
            platform="qq",
            conversations=[{"id": "1", "type": "group", "name": "群A"}],
            groups=[{"id": "1", "name": "群A真名"}],
        )
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["repr"], "群A真名")
        self.assertEqual(result[0]["origin"], "qq:GroupMessage:1")

    def test_group_name_preferred_over_conversation(self):
        result = wc.build_conversations(
            platform="qq",
            conversations=[{"id": "1", "type": "group", "name": "旧名"}],
            groups=[{"id": "1", "name": "新名"}],
        )
        self.assertEqual(result[0]["repr"], "新名")

    def test_friend_name(self):
        result = wc.build_conversations(
            platform="qq",
            conversations=[{"id": "42", "type": "friend"}],
            friends=[{"id": "42", "name": "小明"}],
        )
        self.assertEqual(result[0]["repr"], "小明")

    def test_excludes_self(self):
        result = wc.build_conversations(
            platform="qq",
            conversations=[{"id": "999", "type": "group"}],
            self_id="999",
        )
        self.assertEqual(result, [])

    def test_adds_missing_groups(self):
        result = wc.build_conversations(
            platform="qq",
            conversations=[],
            groups=[{"id": "1", "name": "群A"}, {"id": "2", "name": "群B"}],
        )
        self.assertEqual(len(result), 2)

    def test_excludes_self_from_added_groups(self):
        result = wc.build_conversations(
            platform="qq", groups=[{"id": "999", "name": "自己"}], self_id="999"
        )
        self.assertEqual(result, [])

    def test_bad_items_skipped(self):
        result = wc.build_conversations(
            platform="qq", conversations=[None, "x", {"type": "group"}]
        )
        self.assertEqual(result, [])

    def test_last_preserved(self):
        result = wc.build_conversations(
            platform="qq", conversations=[{"id": "1", "type": "group", "last": "最后一句"}]
        )
        self.assertEqual(result[0]["last"], "最后一句")


class SegmentRenderTest(unittest.TestCase):
    def test_text_escaped(self):
        html = wc.render_segment(seg("text", text="<script>alert(1)</script>"))
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_image_proxied(self):
        html = wc.render_segment(seg("image", url="http://x/a.png"))
        self.assertIn("/api/img_proxy", html)
        self.assertIn('alt="图片"', html)

    def test_image_falls_back_to_file(self):
        html = wc.render_segment(seg("image", file="/local/a.png"))
        self.assertIn("/local/a.png", html)

    def test_at(self):
        self.assertIn("@42", wc.render_segment(seg("at", qq="42")))

    def test_at_all(self):
        self.assertIn("@全体成员", wc.render_segment(seg("at", qq="all")))

    def test_face(self):
        self.assertIn("[笑脸]", wc.render_segment(seg("face", name="笑脸")))

    def test_share_safe_link(self):
        html = wc.render_segment(seg("share", title="标题", url="http://x/a"))
        self.assertIn('href="http://x/a"', html)

    def test_share_dangerous_link_neutralized(self):
        html = wc.render_segment(seg("share", title="标题", url="javascript:alert(1)"))
        self.assertNotIn("javascript:", html)
        self.assertNotIn("href=", html)
        self.assertIn("标题", html)

    def test_share_title_escaped(self):
        html = wc.render_segment(seg("share", title="<img onerror=x>", url="http://x"))
        self.assertNotIn("<img", html)

    def test_unknown_segment(self):
        self.assertIn("[weird]", wc.render_segment(seg("weird")))

    def test_bad_input(self):
        self.assertEqual(wc.render_segment(None), "")
        self.assertEqual(wc.render_segment("x"), "")

    def test_message_html_sides(self):
        me = wc.render_message_html(
            {"side": "me", "name": "我", "segments": [seg("text", text="hi")]}
        )
        other = wc.render_message_html(
            {"side": "other", "name": "小明", "segments": [seg("text", text="hi")]}
        )
        self.assertIn("msg right", me)
        self.assertIn("msg left", other)

    def test_message_name_escaped(self):
        html = wc.render_message_html(
            {"side": "other", "name": "<b>", "segments": []}
        )
        self.assertNotIn("<b>", html)

    def test_message_bad(self):
        self.assertEqual(wc.render_message_html(None), "")


class TextOfSegmentsTest(unittest.TestCase):
    def test_text(self):
        self.assertEqual(wc.text_of_segments([seg("text", text="你好")]), "你好")

    def test_at(self):
        self.assertEqual(wc.text_of_segments([seg("at", qq="42")]), "@42")

    def test_at_all(self):
        self.assertEqual(wc.text_of_segments([seg("at", qq="all")]), "@全体成员")

    def test_other(self):
        self.assertIn("[图片]", wc.text_of_segments([seg("image")]))

    def test_empty(self):
        self.assertEqual(wc.text_of_segments([]), "")
        self.assertEqual(wc.text_of_segments(None), "")


class FrontMessageTest(unittest.TestCase):
    def test_me(self):
        front = wc.to_front_message(raw_message(user_id="999"), self_id="999")
        self.assertEqual(front["side"], "me")
        self.assertEqual(front["name"], "我")

    def test_other(self):
        front = wc.to_front_message(raw_message(user_id="42"), self_id="999")
        self.assertEqual(front["side"], "other")
        self.assertEqual(front["name"], "42")

    def test_nickname_wins_over_card(self):
        """原实现是 `nickname or card` —— nickname 优先，这里保留同一顺序。"""
        front = wc.to_front_message(
            raw_message(user_id="42", card="卡片名"), self_id="999"
        )
        self.assertEqual(front["name"], "42")  # helper 里 nickname == user_id

    def test_card_used_when_no_nickname(self):
        message = {
            "message_id": "m",
            "time": 1787104800,
            "sender": {"user_id": "42", "card": "卡片名"},
            "segments": [seg("text", text="hi")],
        }
        self.assertEqual(wc.to_front_message(message, self_id="999")["name"], "卡片名")

    def test_uin_fallback(self):
        message = {
            "message_id": "m",
            "sender": {"user_id": "42"},
            "segments": [],
        }
        self.assertEqual(wc.to_front_message(message, self_id="999")["name"], "42")

    def test_preview(self):
        front = wc.to_front_message(raw_message(text="你好啊"), self_id="")
        self.assertEqual(front["textPreview"], "你好啊")

    def test_preview_empty_message(self):
        message = {"message_id": "m", "sender": {"user_id": "1"}, "segments": []}
        front = wc.to_front_message(message)
        self.assertEqual(front["textPreview"], "[内容]")

    def test_time_formatted(self):
        front = wc.to_front_message(raw_message(ts=1787104800))
        self.assertRegex(front["time"], r"^\d{2}:\d{2}$")

    def test_no_self_id_means_other(self):
        front = wc.to_front_message(raw_message(user_id="42"), self_id="")
        self.assertEqual(front["side"], "other")

    def test_bad_input(self):
        self.assertEqual(wc.to_front_message(None), {})
        self.assertEqual(wc.to_front_message("x"), {})

    def test_dedupe_messages(self):
        items = [{"id": "1"}, {"id": "1"}, {"id": "2"}]
        self.assertEqual(len(wc.dedupe_messages(items)), 2)

    def test_dedupe_limit(self):
        items = [{"id": str(i)} for i in range(10)]
        self.assertEqual(len(wc.dedupe_messages(items, limit=3)), 3)

    def test_dedupe_no_ids_kept(self):
        items = [{"textPreview": "a"}, {"textPreview": "b"}]
        self.assertEqual(len(wc.dedupe_messages(items)), 2)


class ChannelTest(unittest.TestCase):
    def setUp(self) -> None:
        self.now = {"t": 1000.0}
        self.channel = wc.ChatChannel(clock=lambda: self.now["t"])

    def test_append(self):
        added = self.channel.append("qq:GroupMessage:1", {"id": "m1", "textPreview": "hi"})
        self.assertIsNotNone(added)
        self.assertEqual(len(self.channel.messages("qq:GroupMessage:1")), 1)

    def test_append_dedupes(self):
        origin = "qq:GroupMessage:1"
        self.channel.append(origin, {"id": "m1"})
        self.assertIsNone(self.channel.append(origin, {"id": "m1"}))
        self.assertEqual(len(self.channel.messages(origin)), 1)

    def test_append_limit(self):
        channel = wc.ChatChannel(history_limit=3)
        origin = "qq:GroupMessage:1"
        for index in range(5):
            channel.append(origin, {"id": f"m{index}"})
        self.assertEqual(len(channel.messages(origin)), 3)

    def test_append_empty_origin(self):
        self.assertIsNone(self.channel.append("", {"id": "m1"}))

    def test_append_bad_message(self):
        self.assertIsNone(self.channel.append("o", "x"))

    def test_labels(self):
        self.channel.touch("qq:GroupMessage:1", label="群A")
        snap = self.channel.snapshot()
        self.assertEqual(snap[0]["repr"], "群A")

    def test_events_sequence(self):
        origin = "qq:GroupMessage:1"
        self.channel.append(origin, {"id": "m1"})
        self.channel.append(origin, {"id": "m2"})
        self.assertEqual(self.channel.sequence, 2)

    def test_since(self):
        origin = "qq:GroupMessage:1"
        self.channel.append(origin, {"id": "m1"})
        first = self.channel.since(0)
        self.assertEqual(len(first["events"]), 1)
        self.channel.append(origin, {"id": "m2"})
        second = self.channel.since(first["sequence"])
        self.assertEqual(len(second["events"]), 1)

    def test_since_bad_marker(self):
        self.assertEqual(self.channel.since(-5)["events"], [])

    def test_replace_history(self):
        origin = "qq:GroupMessage:1"
        self.channel.append(origin, {"id": "m1"})
        clean = self.channel.replace_history(origin, [{"id": "x"}, {"id": "x"}])
        self.assertEqual(len(clean), 1)
        self.assertEqual(len(self.channel.messages(origin)), 1)

    def test_event_log_capped(self):
        origin = "qq:GroupMessage:1"
        for index in range(600):
            self.channel.append(origin, {"id": f"m{index}"})
        self.assertLessEqual(len(self.channel.events), 500)

    def test_snapshot_sorted(self):
        self.channel.append("qq:GroupMessage:1", {"id": "a"})
        self.channel.append("qq:GroupMessage:2", {"id": "b"})
        self.channel.append("qq:GroupMessage:2", {"id": "c"})
        snap = self.channel.snapshot()
        self.assertEqual(snap[0]["id"], "2")

    def test_clear(self):
        self.channel.append("qq:GroupMessage:1", {"id": "m"})
        self.channel.clear()
        self.assertEqual(self.channel.sessions, {})
        self.assertEqual(self.channel.sequence, 0)


class PageTest(unittest.TestCase):
    def test_page_contains_skeleton(self):
        page = wc.render_page()
        self.assertIn("<!DOCTYPE html>", page)
        self.assertIn("WebChat", page)
        self.assertIn("/api/conversations", page)
        self.assertIn("/api/events", page)
        self.assertIn("/api/send", page)

    def test_page_has_no_server_state(self):
        """页面是纯模板：不能把任何会话数据烤进去。"""
        page = wc.render_page()
        self.assertNotIn("GroupMessage:", page)

    def test_page_uses_polling_not_websocket(self):
        page = wc.render_page()
        self.assertNotIn("new WebSocket", page)
        self.assertIn("setInterval", page)

    def test_poll_interval_configurable(self):
        self.assertIn("POLL_MS = 5000", wc.render_page(poll_interval_ms=5000))

    def test_poll_interval_floor(self):
        self.assertIn("POLL_MS = 500", wc.render_page(poll_interval_ms=10))

    def test_title_escaped(self):
        page = wc.render_page(title="<script>x</script>")
        # 页面里有一个合法的 `<script>` 块（JS），所以按 title 的具体内容判。
        self.assertIn("&lt;script&gt;x&lt;/script&gt;", page)
        self.assertNotIn("<script>x</script>", page)

    def test_frontend_uses_textcontent(self):
        """前端必须用 textContent 写用户文本（不是 innerHTML）。"""
        page = wc.render_page()
        self.assertIn("textContent", page)
        self.assertNotIn(".innerHTML", page)


class QueryTest(unittest.TestCase):
    def test_parse(self):
        path, query = wc.parse_query("/api/history?origin=x&n=3")
        self.assertEqual(path, "/api/history")
        self.assertEqual(query["origin"], "x")

    def test_empty_query(self):
        path, query = wc.parse_query("/api/conversations")
        self.assertEqual(path, "/api/conversations")
        self.assertEqual(query, {})

    def test_root(self):
        self.assertEqual(wc.parse_query("/")[0], "/")

    def test_trailing_slash(self):
        self.assertEqual(wc.parse_query("/api/x/")[0], "/api/x")


class ValidateSendTest(unittest.TestCase):
    def test_ok(self):
        result = wc.validate_send("qq:GroupMessage:1", "hi")
        self.assertTrue(result["ok"])

    def test_missing_origin(self):
        self.assertFalse(wc.validate_send("", "hi")["ok"])

    def test_empty_text(self):
        self.assertFalse(wc.validate_send("o", "  ")["ok"])

    def test_too_long(self):
        self.assertFalse(wc.validate_send("o", "x" * (wc.MAX_TEXT_LEN + 1))["ok"])


class PluginTest(unittest.TestCase):
    def setUp(self) -> None:
        platform_api.reset_client()
        self.shell = sup.activate(wc)
        self.plugin = self.shell.instance
        self.plugin.port = 0
        self.plugin.channel = wc.ChatChannel()
        self.client = sup.RecordingClient(
            supported=("message.send_text",),
            results={"message.send_text": {"message_id": "m1"}},
        )
        self._platform = sup.fake_platform(self.client)
        self._platform.__enter__()

    def tearDown(self) -> None:
        self._platform.__exit__(None, None, None)
        platform_api.reset_client()

    def test_tools_registered(self):
        for expected in (
            "webchat_url",
            "webchat_start",
            "webchat_stop",
            "webchat_conversations",
            "webchat_ingest",
            "webchat_history",
            "webchat_capabilities",
        ):
            self.assertIn(expected, self.shell.tool_names())

    def test_page_route(self):
        status, content_type, body = self.plugin.handle_page()
        self.assertEqual(status, 200)
        self.assertIn("text/html", content_type)
        self.assertIn(b"WebChat", body)

    def test_conversations_route(self):
        self.plugin.channel.touch("qq:GroupMessage:1", label="群A")
        status, _ct, body = self.plugin.handle_conversations()
        self.assertEqual(status, 200)
        self.assertIn("群A", body.decode("utf-8"))

    def test_history_route(self):
        origin = "qq:GroupMessage:1"
        self.plugin.channel.append(origin, {"id": "m1", "textPreview": "hi"})
        status, _ct, body = self.plugin.handle_history({"origin": origin})
        self.assertEqual(status, 200)
        self.assertIn("hi", body.decode("utf-8"))

    def test_history_requires_origin(self):
        status, _ct, _body = self.plugin.handle_history({})
        self.assertEqual(status, 400)

    def test_events_route(self):
        self.plugin.channel.append("qq:GroupMessage:1", {"id": "m1"})
        status, _ct, body = self.plugin.handle_events({"since": "0"})
        self.assertEqual(status, 200)
        self.assertIn("events", body.decode("utf-8"))

    def test_events_bad_since(self):
        status, _ct, body = self.plugin.handle_events({"since": "abc"})
        self.assertEqual(status, 200)
        self.assertIn('"sequence"', body.decode("utf-8"))

    def test_img_proxy_rejects_bad(self):
        status, _ct, _body = self.plugin.handle_img_proxy({"url": "file:///etc/passwd"})
        self.assertEqual(status, 400)

    def test_img_proxy_accepts_http(self):
        status, _ct, body = self.plugin.handle_img_proxy({"url": "http://x/a.png"})
        self.assertEqual(status, 200)
        self.assertIn("没有出网取图能力", body.decode("utf-8"))

    def test_send_ok(self):
        status, _ct, body = wc.plugin_api.run_sync(
            self.plugin.handle_send({"origin": "qq:GroupMessage:1", "text": "hi"})
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.client.count("message.send_text"), 1)
        self.assertEqual(self.client.params_of("message.send_text")[0]["text"], "hi")

    def test_send_appends_locally(self):
        wc.plugin_api.run_sync(
            self.plugin.handle_send({"origin": "qq:GroupMessage:1", "text": "hi"})
        )
        messages = self.plugin.channel.messages("qq:GroupMessage:1")
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["side"], "me")

    def test_send_validation_400(self):
        status, _ct, _body = wc.plugin_api.run_sync(
            self.plugin.handle_send({"origin": "", "text": "hi"})
        )
        self.assertEqual(status, 400)

    def test_send_missing_capability_503(self):
        platform_api.reset_client()
        status, _ct, body = wc.plugin_api.run_sync(
            self.plugin.handle_send({"origin": "qq:GroupMessage:1", "text": "hi"})
        )
        self.assertEqual(status, 503)
        self.assertIn("message.send_text", body.decode("utf-8"))

    def test_send_platform_error_502(self):
        def boom(**_params):
            raise RuntimeError("平台炸了")

        client = sup.RecordingClient(
            supported=("message.send_text",), results={"message.send_text": boom}
        )
        with sup.fake_platform(client):
            status, _ct, body = wc.plugin_api.run_sync(
                self.plugin.handle_send({"origin": "qq:GroupMessage:1", "text": "hi"})
            )
        self.assertEqual(status, 502)
        self.assertIn("平台炸了", body.decode("utf-8"))

    def test_url_without_port(self):
        result = self.shell.call("webchat_url", {})
        self.assertFalse(result["ok"])
        self.assertIn("未配置端口", result["error"])

    def test_url_with_port(self):
        self.plugin.port = 6500
        result = self.shell.call("webchat_url", {})
        self.assertTrue(result["ok"])
        self.assertIn("6500", result["url"])

    def test_start_without_port(self):
        result = self.shell.call("webchat_start", {})
        self.assertFalse(result["started"])

    def test_start_bad_port(self):
        result = self.shell.call("webchat_start", {"port": "abc"})
        self.assertFalse(result["ok"])

    def test_stop_when_not_running(self):
        result = self.shell.call("webchat_stop", {})
        self.assertFalse(result["stopped"])

    def test_conversations_tool(self):
        self.plugin.channel.touch("qq:GroupMessage:1", label="群A")
        result = self.shell.call("webchat_conversations", {})
        self.assertEqual(result["count"], 1)
        self.assertIn("qq.list_conversations", result["missing"])

    def test_ingest_tool(self):
        result = self.shell.call(
            "webchat_ingest",
            {
                "origin": "qq:GroupMessage:1",
                "message": raw_message(text="你好"),
                "self_id": "999",
                "label": "群A",
            },
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["message"]["textPreview"], "你好")

    def test_ingest_dedupes(self):
        args = {"origin": "qq:GroupMessage:1", "message": raw_message()}
        self.shell.call("webchat_ingest", args)
        second = self.shell.call("webchat_ingest", args)
        self.assertTrue(second["deduped"])

    def test_ingest_requires_origin(self):
        self.assertFalse(self.shell.call("webchat_ingest", {"origin": "", "message": {}})["ok"])

    def test_ingest_requires_object(self):
        self.assertFalse(
            self.shell.call("webchat_ingest", {"origin": "o", "message": "x"})["ok"]
        )

    def test_history_tool(self):
        origin = "qq:GroupMessage:1"
        for index in range(5):
            self.plugin.channel.append(origin, {"id": f"m{index}"})
        result = self.shell.call("webchat_history", {"origin": origin, "limit": 2})
        self.assertEqual(result["count"], 2)

    def test_history_tool_requires_origin(self):
        self.assertFalse(self.shell.call("webchat_history", {"origin": ""})["ok"])

    def test_capabilities(self):
        result = self.shell.call("webchat_capabilities", {})
        self.assertIn("message.send_text", result["available"])
        self.assertIn("qq.list_conversations", result["unimplemented_actions"])
        self.assertIn("轮询", result["note"])


class ManifestTest(unittest.TestCase):
    def test_manifest(self):
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_text("utf-8"))
        self.assertEqual(tuple(data["requires_actions"]), wc.REQUIRED_ACTIONS)
        self.assertEqual(data["status"], "partial")

    def test_port_defaults_zero(self):
        """默认不开端口 —— 凭空开端口应该是显式决定。"""
        import tomllib

        data = tomllib.loads((HERE / "plugin.toml").read_text("utf-8"))
        self.assertEqual(data["config"]["port"], 0)
        self.assertEqual(data["config"]["host"], "127.0.0.1")

    def test_actions_in_catalog(self):
        for action in wc.REQUIRED_ACTIONS:
            with self.subTest(action=action):
                platform_api.spec(action)


if __name__ == "__main__":
    unittest.main()
