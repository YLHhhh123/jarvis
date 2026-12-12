"""``phigros`` 插件的单元测试。

**不连外网。** API 层用「假 opener」直接拦 `urllib.request.urlopen`；
需要真实 HTTP 语义（状态码、429、Retry-After）时起 127.0.0.1 的 `http.server`。

跑法（在 ``adapters/plugin-host-py`` 下）::

    python -m unittest discover -s plugins -p "test_*.py"
"""

from __future__ import annotations

import io
import json
import sys
import threading
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

_PLUGIN_DIR = Path(__file__).resolve().parent
_HOST_ROOT = _PLUGIN_DIR.parent.parent
if str(_HOST_ROOT) not in sys.path:
    sys.path.insert(0, str(_HOST_ROOT))

import plugin_api  # noqa: E402
import plugin_test_support  # noqa: E402
import platform_api  # noqa: E402

phi_main = plugin_test_support.load_plugin_module(_PLUGIN_DIR)

phi_api = sys.modules["phi_api"]
phi_bindings = sys.modules["phi_bindings"]
phi_format = sys.modules["phi_format"]
phi_player = sys.modules["phi_player"]
phi_songdata = sys.modules["phi_songdata"]


# ---------------------------------------------------------------------------
# 假 HTTP
# ---------------------------------------------------------------------------


class FakeResponse:
    """够用的假响应：``read()`` / ``status`` / 上下文管理器。"""

    def __init__(self, body: bytes, status: int = 200, headers: dict[str, str] | None = None) -> None:
        self._body = body
        self.status = status
        self.headers = headers or {}

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *_exc: Any) -> None:
        return None


class FakeOpener:
    """按调用次数依次返回预设响应（或抛预设异常）。记录每次请求的 URL 与 body。"""

    def __init__(self, *steps: Any) -> None:
        self.steps = list(steps)
        self.calls: list[dict[str, Any]] = []

    def __call__(self, request, timeout: float | None = None):  # noqa: ANN001
        self.calls.append(
            {
                "url": request.full_url,
                "method": request.get_method(),
                "headers": dict(request.headers),
                "body": request.data,
                "timeout": timeout,
            }
        )
        if not self.steps:
            raise AssertionError("FakeOpener 的预设响应用完了")
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step


def json_step(payload: Any, status: int = 200) -> FakeResponse:
    return FakeResponse(json.dumps(payload, ensure_ascii=False).encode("utf-8"), status=status)


def http_error(status: int, body: Any = None, headers: dict[str, str] | None = None):
    raw = json.dumps(body or {}, ensure_ascii=False).encode("utf-8")
    return urllib.error.HTTPError(
        url="http://x", code=status, msg="err", hdrs=headers or {}, fp=io.BytesIO(raw)
    )


class SilentClock:
    """假时钟 + 假 sleep：让退避不真的等。"""

    def __init__(self) -> None:
        self.now = 1_000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += max(0.0, seconds)


def make_client(opener: FakeOpener, *, clock: SilentClock | None = None, **kwargs: Any) -> Any:
    clock = clock or SilentClock()
    return phi_api.PhigrosClient(
        base_url="http://fake.local/api",
        api_token="tok-123",
        clock=clock,
        sleep=clock.sleep,
        opener=opener,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# 1. 曲目数据（本地静态表）
# ---------------------------------------------------------------------------


class SongDataTests(unittest.TestCase):
    def test_table_loaded_fully(self) -> None:
        """两张表都是原 CSV 的完整 299 首，不是抽样。"""
        self.assertEqual(len(phi_songdata.DIFFICULTY), 299)
        self.assertEqual(len(phi_songdata.INFO), 299)
        self.assertEqual(set(phi_songdata.DIFFICULTY), set(phi_songdata.INFO))

    def test_payload_shape(self) -> None:
        payload = phi_songdata.song_payload("Glaciaxion.SunsetRay")
        self.assertEqual(payload["id"], "Glaciaxion.SunsetRay")
        self.assertEqual(payload["song"], "Glaciaxion")
        self.assertEqual(payload["composer"], "SunsetRay")
        self.assertEqual(payload["constants"]["IN"], 12.6)
        self.assertEqual(payload["difficulties"], ["EZ", "HD", "IN"])
        self.assertEqual(payload["max_constant"], 12.6)
        self.assertIn("IN", payload["charters"])

    def test_payload_is_json_serialisable(self) -> None:
        raw = json.dumps(phi_songdata.song_payload("Credits.Frums"), ensure_ascii=False)
        self.assertIn("Credits", raw)

    def test_unknown_song_payload_does_not_crash(self) -> None:
        payload = phi_songdata.song_payload("不存在.的曲")
        self.assertEqual(payload["id"], "不存在.的曲")
        self.assertEqual(payload["constants"], {})
        self.assertEqual(payload["max_constant"], 0.0)

    def test_constants_skip_missing_levels(self) -> None:
        table = phi_songdata.constants_of("Glaciaxion.SunsetRay")
        self.assertNotIn("AT", table)
        self.assertAlmostEqual(table["EZ"], 1.0)

    def test_resolve_id_three_forms(self) -> None:
        self.assertEqual(phi_songdata.resolve_id("Glaciaxion.SunsetRay"), "Glaciaxion.SunsetRay")
        # 曲名 → 完整 id
        found = phi_songdata.resolve_id("Spasmodic")
        self.assertTrue(found.startswith("Spasmodic."))
        # 大小写不敏感
        self.assertEqual(phi_songdata.resolve_id("spasmodic"), found)
        self.assertEqual(phi_songdata.resolve_id("完全不存在"), "")
        self.assertEqual(phi_songdata.resolve_id(""), "")

    def test_search_exact_name_first(self) -> None:
        rows = phi_songdata.search_songs("Spasmodic", limit=5)
        self.assertTrue(rows)
        self.assertEqual(rows[0]["song"], "Spasmodic")

    def test_search_by_composer(self) -> None:
        rows = phi_songdata.search_songs("LeaF", limit=5)
        self.assertTrue(rows)
        self.assertTrue(all("LeaF" in row["composer"] or "LeaF" in row["id"] for row in rows))

    def test_search_empty_and_no_hit(self) -> None:
        self.assertEqual(phi_songdata.search_songs(""), [])
        self.assertEqual(phi_songdata.search_songs("zzzzzzz不可能匹配zzzzzz"), [])

    def test_search_limit_respected(self) -> None:
        rows = phi_songdata.search_songs("a", limit=3)
        self.assertLessEqual(len(rows), 3)

    def test_hardest_songs_sorted(self) -> None:
        rows = phi_songdata.hardest_songs(5)
        self.assertEqual(len(rows), 5)
        values = [row["max_constant"] for row in rows]
        self.assertEqual(values, sorted(values, reverse=True))

    def test_all_songs_sorted(self) -> None:
        rows = phi_songdata.all_songs()
        self.assertEqual(len(rows), 299)
        values = [row["max_constant"] for row in rows]
        self.assertEqual(values, sorted(values, reverse=True))


# ---------------------------------------------------------------------------
# 2. API 客户端：成功路径
# ---------------------------------------------------------------------------


SAVE_PAYLOAD = {
    "save": {
        "summaryParsed": {"nickname": "某玩家", "playerId": "abc123", "avatar": "https://a.jpg"},
        "user": {"nickname": "某玩家", "avatar": "https://a.jpg"},
        "game_progress": {"challengeModeRank": 438},
        "game_record": {
            "Spasmodic.姜米條": [
                {"difficulty": "IN", "score": 998000, "accuracy": 99.85, "is_full_combo": True},
                {"difficulty": "AT", "score": 950000, "accuracy": 97.2},
            ],
            "Glaciaxion.SunsetRay": [
                {"difficulty": "IN", "score": 1000000, "accuracy": 100.0, "is_full_combo": True},
            ],
        },
    },
    "rks": {
        "totalRks": 13.5678,
        "b30Charts": [
            {"songId": "Spasmodic.姜米條", "difficulty": "AT", "rks": 15.2},
            {"songId": "Glaciaxion.SunsetRay", "difficulty": "IN", "rks": 12.9},
        ],
    },
}


class ClientSuccessTests(unittest.TestCase):
    def test_get_save_posts_token_and_version(self) -> None:
        opener = FakeOpener(json_step(SAVE_PAYLOAD))
        client = make_client(opener)
        data = client.get_save("sess-1", taptap_version="cn")
        self.assertEqual(data["rks"]["totalRks"], 13.5678)

        call = opener.calls[0]
        self.assertEqual(call["method"], "POST")
        self.assertIn("/api/save", call["url"])
        self.assertIn("calculate_rks=true", call["url"])
        # 请求头里的 key 大小写被 urllib 规范化过
        headers = {k.lower(): v for k, v in call["headers"].items()}
        self.assertEqual(headers["x-openapi-token"], "tok-123")
        body = json.loads(call["body"].decode("utf-8"))
        self.assertEqual(body["sessionToken"], "sess-1")
        self.assertEqual(body["taptapVersion"], "cn")

    def test_get_save_global_version(self) -> None:
        opener = FakeOpener(json_step({"rks": {"totalRks": 1}}))
        make_client(opener).get_save("s", taptap_version="global")
        body = json.loads(opener.calls[0]["body"].decode("utf-8"))
        self.assertEqual(body["taptapVersion"], "global")

    def test_calculate_rks_false(self) -> None:
        opener = FakeOpener(json_step({}))
        make_client(opener).get_save("s", calculate_rks=False)
        self.assertIn("calculate_rks=false", opener.calls[0]["url"])

    def test_rks_history_body(self) -> None:
        opener = FakeOpener(json_step({"items": [], "total": 0}))
        make_client(opener).get_rks_history("s", limit=7, offset=3)
        body = json.loads(opener.calls[0]["body"].decode("utf-8"))
        self.assertEqual(body["auth"]["sessionToken"], "s")
        self.assertEqual(body["limit"], 7)
        self.assertEqual(body["offset"], 3)

    def test_bestn_image_raw_text(self) -> None:
        opener = FakeOpener(FakeResponse(b"<svg>...</svg>", status=200))
        raw = make_client(opener).get_bestn_image("s", n=30, theme="black", image_format="svg")
        self.assertIn("<svg>", raw)
        self.assertIn("format=svg", opener.calls[0]["url"])
        body = json.loads(opener.calls[0]["body"].decode("utf-8"))
        self.assertEqual(body["n"], 30)
        self.assertEqual(body["theme"], "black")

    def test_search_and_leaderboard_are_get(self) -> None:
        opener = FakeOpener(
            json_step({"items": [], "total": 0}),
            json_step({"items": [{"rank": 1, "alias": "x", "score": 16.1}]}),
            json_step({"items": [{"rank": 5, "alias": "y", "score": 15.0}]}),
            json_step([{"version": "3.0.0"}]),
        )
        client = make_client(opener)
        client.search_songs("spasmodic", limit=3)
        client.get_leaderboard()
        client.get_by_rank(start=5, end=6)
        client.song_updates()

        methods = [call["method"] for call in opener.calls]
        self.assertEqual(methods, ["GET", "GET", "GET", "GET"])
        self.assertIn("/api/songs/search?q=spasmodic", opener.calls[0]["url"])
        self.assertIn("limit=3", opener.calls[0]["url"])
        self.assertIn("start=5", opener.calls[2]["url"])
        self.assertIn("end=6", opener.calls[2]["url"])

    def test_by_rank_uses_count_without_end(self) -> None:
        opener = FakeOpener(json_step({"items": []}))
        make_client(opener).get_by_rank(start=100, count=5)
        self.assertIn("start=100", opener.calls[0]["url"])
        self.assertIn("count=5", opener.calls[0]["url"])
        self.assertNotIn("end=", opener.calls[0]["url"])

    def test_song_image_candidates(self) -> None:
        payload = {"candidates": [{"id": "A.x", "name": "A"}, {"id": "B.y", "name": "B"}]}
        opener = FakeOpener(FakeResponse(json.dumps(payload).encode(), status=200))
        raw = make_client(opener).get_song_image("s", "A")
        parsed = phi_api.parse_song_image_response(raw)
        self.assertEqual(parsed["kind"], "candidates")
        self.assertEqual(len(parsed["candidates"]), 2)

    def test_song_image_svg(self) -> None:
        opener = FakeOpener(FakeResponse(b"<svg width='1'></svg>", status=200))
        raw = make_client(opener).get_song_image("s", "A")
        self.assertEqual(phi_api.parse_song_image_response(raw)["kind"], "svg")


# ---------------------------------------------------------------------------
# 3. API 客户端：参数校验（不发请求）
# ---------------------------------------------------------------------------


class ClientValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.opener = FakeOpener()
        self.client = make_client(self.opener)

    def test_empty_token(self) -> None:
        with self.assertRaises(phi_api.ValidationError) as caught:
            self.client.get_save("")
        self.assertEqual(caught.exception.field_name, "sessionToken")
        self.assertEqual(self.opener.calls, [])

    def test_bad_taptap_version(self) -> None:
        with self.assertRaises(phi_api.ValidationError):
            self.client.get_save("s", taptap_version="jp")
        self.assertEqual(self.opener.calls, [])

    def test_rks_limit_bounds(self) -> None:
        for bad in (0, 101, -1):
            with self.subTest(limit=bad):
                with self.assertRaises(phi_api.ValidationError):
                    self.client.get_rks_history("s", limit=bad)
        self.assertEqual(self.opener.calls, [])

    def test_rks_negative_offset(self) -> None:
        with self.assertRaises(phi_api.ValidationError):
            self.client.get_rks_history("s", offset=-1)

    def test_bestn_bounds(self) -> None:
        for bad in (0, 51):
            with self.subTest(n=bad):
                with self.assertRaises(phi_api.ValidationError):
                    self.client.get_bestn_image("s", n=bad)
        with self.assertRaises(phi_api.ValidationError):
            self.client.get_bestn_image("s", theme="grey")
        with self.assertRaises(phi_api.ValidationError):
            self.client.get_bestn_image("s", image_format="webp")
        self.assertEqual(self.opener.calls, [])

    def test_search_empty(self) -> None:
        with self.assertRaises(phi_api.ValidationError):
            self.client.search_songs("  ")

    def test_by_rank_bounds(self) -> None:
        with self.assertRaises(phi_api.ValidationError):
            self.client.get_by_rank(start=0)
        with self.assertRaises(phi_api.ValidationError):
            self.client.get_by_rank(start=10, end=5)

    def test_song_image_empty_name(self) -> None:
        with self.assertRaises(phi_api.ValidationError):
            self.client.get_song_image("s", "  ")


# ---------------------------------------------------------------------------
# 4. API 客户端：错误与重试
# ---------------------------------------------------------------------------


class ClientErrorTests(unittest.TestCase):
    def test_404_not_retried(self) -> None:
        """4xx 不重试 —— 原实现会把一次明确失败放大成三次等待。"""
        clock = SilentClock()
        opener = FakeOpener(http_error(404, {"detail": "not found"}))
        client = make_client(opener, clock=clock)
        with self.assertRaises(phi_api.ApiStatusError) as caught:
            client.get_leaderboard()
        self.assertEqual(caught.exception.status, 404)
        self.assertIn("not found", str(caught.exception))
        self.assertEqual(len(opener.calls), 1)
        self.assertEqual(clock.sleeps, [])

    def test_500_retried_then_succeeds(self) -> None:
        clock = SilentClock()
        opener = FakeOpener(http_error(500), json_step({"items": []}))
        client = make_client(opener, clock=clock)
        data = client.get_leaderboard()
        self.assertEqual(data, {"items": []})
        self.assertEqual(len(opener.calls), 2)
        self.assertEqual(len(clock.sleeps), 1)
        self.assertGreater(clock.sleeps[0], 0)

    def test_500_exhausts_attempts(self) -> None:
        clock = SilentClock()
        opener = FakeOpener(http_error(500), http_error(500), http_error(500))
        client = make_client(opener, clock=clock)
        with self.assertRaises(phi_api.ApiStatusError):
            client.get_leaderboard()
        self.assertEqual(len(opener.calls), 3)
        self.assertEqual(client.stats.failures, 1)
        self.assertEqual(client.stats.retries, 2)

    def test_429_uses_retry_after(self) -> None:
        clock = SilentClock()
        opener = FakeOpener(
            http_error(429, {"detail": "slow down"}, headers={"Retry-After": "7"}),
            json_step({"items": []}),
        )
        client = make_client(opener, clock=clock)
        client.get_leaderboard()
        self.assertEqual(clock.sleeps, [7.0])

    def test_network_error_retried(self) -> None:
        clock = SilentClock()
        opener = FakeOpener(urllib.error.URLError("boom"), json_step({"items": []}))
        client = make_client(opener, clock=clock)
        client.get_leaderboard()
        self.assertEqual(len(opener.calls), 2)
        self.assertEqual(client.stats.retries, 1)

    def test_network_error_exhausted(self) -> None:
        clock = SilentClock()
        opener = FakeOpener(
            urllib.error.URLError("a"), urllib.error.URLError("b"), urllib.error.URLError("c")
        )
        client = make_client(opener, clock=clock)
        with self.assertRaises(phi_api.NetworkError):
            client.get_leaderboard()

    def test_bad_json_raises_decode(self) -> None:
        opener = FakeOpener(FakeResponse(b"<html>not json</html>", status=200))
        with self.assertRaises(phi_api.DecodeError):
            make_client(opener).get_leaderboard()

    def test_updates_must_be_array(self) -> None:
        opener = FakeOpener(json_step({"not": "array"}))
        with self.assertRaises(phi_api.DecodeError):
            make_client(opener).song_updates()

    def test_save_must_be_object(self) -> None:
        opener = FakeOpener(json_step([1, 2, 3]))
        with self.assertRaises(phi_api.DecodeError):
            make_client(opener).get_save("s")

    def test_empty_bestn_body(self) -> None:
        opener = FakeOpener(FakeResponse(b"   ", status=200))
        with self.assertRaises(phi_api.DecodeError):
            make_client(opener).get_bestn_image("s")

    def test_stats_recorded(self) -> None:
        opener = FakeOpener(json_step({"items": []}), http_error(400))
        client = make_client(opener)
        client.get_leaderboard()
        with self.assertRaises(phi_api.ApiStatusError):
            client.get_leaderboard()
        stats = client.stats.as_dict()
        self.assertEqual(stats["calls"], 2)
        self.assertEqual(stats["failures"], 1)
        self.assertIn("/leaderboard/rks/top", stats["by_endpoint"])


class RateLimiterTests(unittest.TestCase):
    def test_window_allows_then_blocks(self) -> None:
        clock = SilentClock()
        limiter = phi_api.RateLimiter(max_requests=2, window_seconds=10, clock=clock)
        self.assertTrue(limiter.try_acquire())
        self.assertTrue(limiter.try_acquire())
        self.assertFalse(limiter.try_acquire())
        self.assertEqual(limiter.remaining(), 0)

    def test_window_slides(self) -> None:
        clock = SilentClock()
        limiter = phi_api.RateLimiter(max_requests=1, window_seconds=10, clock=clock)
        self.assertTrue(limiter.try_acquire())
        self.assertFalse(limiter.try_acquire())
        clock.now += 11
        self.assertTrue(limiter.try_acquire())

    def test_zero_means_unlimited(self) -> None:
        limiter = phi_api.RateLimiter(max_requests=0, window_seconds=10, clock=SilentClock())
        for _ in range(100):
            self.assertTrue(limiter.try_acquire())

    def test_client_raises_when_limit_hit(self) -> None:
        clock = SilentClock()
        opener = FakeOpener(json_step({"items": []}))
        client = make_client(opener, clock=clock, max_requests=1, window_seconds=60)
        client.get_leaderboard()
        with self.assertRaises(phi_api.RateLimitError):
            client.get_leaderboard()
        # 第二次不该打网络
        self.assertEqual(len(opener.calls), 1)


# ---------------------------------------------------------------------------
# 5. 存档解析
# ---------------------------------------------------------------------------


class PlayerViewTests(unittest.TestCase):
    def test_save_shape(self) -> None:
        view = phi_player.extract_save(SAVE_PAYLOAD)
        self.assertEqual(view.shape, "save")
        self.assertEqual(view.nickname, "某玩家")
        self.assertEqual(view.player_id, "abc123")
        self.assertAlmostEqual(view.rks, 13.5678)
        self.assertEqual(view.challenge_mode_rank, 438)
        self.assertEqual(view.challenge_color, "金色")
        self.assertEqual(len(view.records), 2)

    def test_b30_sorted_desc(self) -> None:
        view = phi_player.extract_save(SAVE_PAYLOAD)
        rks = [item.rks for item in view.b30]
        self.assertEqual(rks, sorted(rks, reverse=True))

    def test_b30_average(self) -> None:
        view = phi_player.extract_save(SAVE_PAYLOAD)
        self.assertAlmostEqual(view.b30_average, (15.2 + 12.9) / 2)

    def test_constant_resolved_locally(self) -> None:
        view = phi_player.extract_save(SAVE_PAYLOAD)
        by_song = {item.song_name: item for item in view.records}
        # Spasmodic 的 AT 定数来自本地表
        self.assertGreater(by_song["Spasmodic"].constant, 16.0)

    def test_full_score_is_phi(self) -> None:
        view = phi_player.extract_save(SAVE_PAYLOAD)
        by_song = {item.song_name: item for item in view.records}
        self.assertTrue(by_song["Glaciaxion"].is_perfect)
        self.assertEqual(by_song["Glaciaxion"].rating, "φ")

    def test_flat_shape(self) -> None:
        flat = {
            "nickname": "扁平玩家",
            "rks": 12.5,
            "challengeModeRank": 300,
            "b30Charts": [{"songId": "Credits.Frums", "difficulty": "AT", "rks": 15.8}],
            "game_record": {"Credits.Frums": [{"difficulty": "AT", "score": 900000, "accuracy": 96.5}]},
        }
        view = phi_player.extract_save(flat)
        self.assertEqual(view.shape, "flat")
        self.assertEqual(view.nickname, "扁平玩家")
        # 300 落在最低一档（>= 0）→ 白色。原 `design_system.py` 的阈值表就是「其余白色」
        self.assertEqual(view.challenge_color, "白色")
        self.assertEqual(len(view.records), 1)

    def test_summary_shape_notes_degradation(self) -> None:
        view = phi_player.extract_save({"summaryParsed": {"nickname": "只有摘要"}, "rks": 11.0})
        self.assertEqual(view.shape, "summary")
        self.assertEqual(view.nickname, "只有摘要")
        self.assertTrue(any("summaryParsed" in note for note in view.notes))

    def test_missing_record_still_kept(self) -> None:
        """b30 里有、game_record 里没有 → 条目保留（rks 有值，score 归零）。"""
        payload = {
            "save": {"summaryParsed": {"nickname": "x"}, "game_record": {}},
            "rks": {"totalRks": 10, "b30Charts": [{"songId": "A.b", "difficulty": "IN", "rks": 12.0}]},
        }
        view = phi_player.extract_save(payload)
        self.assertEqual(len(view.records), 1)
        self.assertEqual(view.records[0].score, 0)
        self.assertAlmostEqual(view.records[0].rks, 12.0)
        self.assertTrue(any("没有完整成绩" in note for note in view.notes))

    def test_empty_payload(self) -> None:
        view = phi_player.extract_save({})
        self.assertEqual(view.shape, "flat")
        self.assertEqual(view.nickname, "")
        self.assertEqual(len(view.records), 0)

    def test_non_mapping_payload(self) -> None:
        view = phi_player.extract_save("不是对象")
        self.assertEqual(view.shape, "unknown")
        self.assertTrue(view.notes)

    def test_nickname_html_stripped(self) -> None:
        view = phi_player.extract_save(
            {"save": {"summaryParsed": {"nickname": "<b>粗体</b>昵称"}, "game_record": {}}, "rks": {}}
        )
        self.assertEqual(view.nickname, "粗体昵称")

    def test_challenge_thresholds(self) -> None:
        cases = {
            450: "彩色", 449: "金色", 420: "金色", 419: "红色",
            390: "红色", 389: "蓝色", 360: "蓝色", 359: "绿色",
            330: "绿色", 329: "白色", 0: "", None: "",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(phi_player.challenge_rank_color(value), expected)

    def test_highest_constant(self) -> None:
        view = phi_player.extract_save(SAVE_PAYLOAD)
        rows = view.highest_constant(1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].song_name, "Spasmodic")

    def test_to_dict_json_safe(self) -> None:
        view = phi_player.extract_save(SAVE_PAYLOAD)
        raw = json.dumps(view.to_dict(), ensure_ascii=False)
        self.assertIn("某玩家", raw)
        self.assertIn("b30", raw)

    def test_compare_players(self) -> None:
        left = phi_player.extract_save(SAVE_PAYLOAD)
        right = phi_player.extract_save({"nickname": "弱", "rks": 5.0})
        diff = phi_player.compare_players(left, right)
        self.assertEqual(diff["winner"], "left")
        self.assertGreater(diff["rks_delta"], 0)

    def test_rating_buckets(self) -> None:
        cases = [(100.0, "φ"), (99.5, "S"), (98.5, "A"), (96.5, "B"), (95.0, "C")]
        for acc, expected in cases:
            with self.subTest(acc=acc):
                record = phi_player.ChartRecord(song_id="a.b", difficulty="IN", accuracy=acc)
                self.assertEqual(record.rating, expected)

    def test_record_index_key_shape(self) -> None:
        index = phi_player.build_record_index(
            {"A.b": [{"difficulty": "IN", "score": 1}, {"difficulty": "HD", "score": 2}]}
        )
        self.assertEqual(set(index), {"A.IN", "A.HD"})


# ---------------------------------------------------------------------------
# 6. 格式化
# ---------------------------------------------------------------------------


class FormattingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.view = phi_player.extract_save(SAVE_PAYLOAD)

    def test_score_acc_rks(self) -> None:
        self.assertEqual(phi_format.format_score(1234567), "1,234,567")
        self.assertEqual(phi_format.format_score("bad"), "0")
        self.assertEqual(phi_format.format_acc(99.856), "99.86%")
        self.assertEqual(phi_format.format_rks(13.56789), "13.5679")
        self.assertEqual(phi_format.format_constant(12.64), "12.6")

    def test_header_contains_key_fields(self) -> None:
        text = phi_format.format_player_header(self.view)
        self.assertIn("某玩家", text)
        self.assertIn("13.5678", text)
        self.assertIn("438", text)
        self.assertIn("金色", text)

    def test_header_no_challenge(self) -> None:
        view = phi_player.PlayerView(nickname="p", rks=1.0)
        text = phi_format.format_player_header(view)
        self.assertIn("RKS", text)
        self.assertNotIn("课题模式", text)

    def test_b30_lines(self) -> None:
        text = phi_format.format_b30(self.view)
        self.assertIn("Best30", text)
        self.assertIn("#1", text)
        self.assertIn("Spasmodic", text)
        self.assertIn("FC", text)

    def test_b30_limit(self) -> None:
        text = phi_format.format_b30(self.view, limit=1)
        self.assertIn("#1", text)
        self.assertNotIn("#2", text)

    def test_b30_empty(self) -> None:
        text = phi_format.format_b30(phi_player.PlayerView(nickname="空"))
        self.assertIn("没有成绩记录", text)

    def test_format_song_by_id(self) -> None:
        text = phi_format.format_song("Glaciaxion.SunsetRay")
        self.assertIn("Glaciaxion", text)
        self.assertIn("SunsetRay", text)
        self.assertIn("12.6", text)
        self.assertIn("谱师", text)

    def test_format_song_with_record(self) -> None:
        record = phi_player.ChartRecord(
            song_id="Glaciaxion.SunsetRay", difficulty="IN", score=999000, accuracy=99.2, rks=12.9
        )
        text = phi_format.format_song("Glaciaxion.SunsetRay", record)
        self.assertIn("你的成绩", text)
        self.assertIn("999,000", text)

    def test_search_results(self) -> None:
        rows = phi_songdata.search_songs("Spasmodic", limit=2)
        text = phi_format.format_search_results("Spasmodic", rows)
        self.assertIn("Spasmodic", text)
        self.assertIn("曲师", text)
        self.assertIn("定数", text)

    def test_search_no_hit(self) -> None:
        text = phi_format.format_search_results("zzz", [])
        self.assertIn("没有找到", text)

    def test_leaderboard(self) -> None:
        data = {"items": [{"rank": 1, "alias": "甲", "score": 16.5}, {"rank": 2, "alias": "乙", "score": 16.1}]}
        text = phi_format.format_leaderboard(data)
        self.assertIn("1. 甲", text)
        self.assertIn("16.5000", text)

    def test_leaderboard_empty(self) -> None:
        self.assertIn("为空", phi_format.format_leaderboard({"items": []}))

    def test_rank_range(self) -> None:
        text = phi_format.format_rank_range(
            {"start": 5, "end": 6, "items": [{"rank": 5, "alias": "x", "score": 15.0}]}
        )
        self.assertIn("名次 5–6", text)

    def test_rks_history_with_spark(self) -> None:
        data = {
            "items": [
                {"rks": 12.0, "rksJump": 0.5, "createdAt": "2026-01-01T00:00:00Z"},
                {"rks": 12.3, "rksJump": 0.3, "createdAt": "2026-01-02T00:00:00Z"},
                {"rks": 12.1, "rksJump": -0.2, "createdAt": "2026-01-03T00:00:00Z"},
            ],
            "total": 3,
            "currentRks": 12.1,
            "peakRks": 12.3,
        }
        text = phi_format.format_rks_history(data)
        self.assertIn("当前", text)
        self.assertIn("+0.5000", text)
        self.assertIn("-0.2000", text)
        self.assertIn("趋势", text)

    def test_rks_history_empty(self) -> None:
        text = phi_format.format_rks_history({"items": [], "total": 0})
        self.assertIn("暂无历史记录", text)

    def test_updates_cleans_markdown(self) -> None:
        rows = [{"version": "3.0.0", "updateDate": "2026-01-01", "content": "## 新曲\n**加粗**\n---\n内容"}]
        text = phi_format.format_updates(rows, count=1)
        self.assertIn("3.0.0", text)
        self.assertIn("新曲", text)
        self.assertNotIn("**", text)
        self.assertNotIn("---", text)

    def test_updates_empty(self) -> None:
        self.assertIn("没有新曲数据", phi_format.format_updates([]))

    def test_candidates(self) -> None:
        text = phi_format.format_candidates([{"id": "A.x", "name": "A"}])
        self.assertIn("A.x", text)
        self.assertIn("准确 ID", text)

    def test_candidates_empty(self) -> None:
        self.assertIn("没找到", phi_format.format_candidates([]))

    def test_sparkline_shapes(self) -> None:
        self.assertEqual(phi_format.sparkline([]), "")
        self.assertEqual(phi_format.sparkline([None, None]), "")
        # 全相同时用中间档，不是贴底
        flat = phi_format.sparkline([5.0, 5.0, 5.0])
        self.assertEqual(len(flat), 3)
        self.assertEqual(len(set(flat)), 1)
        rising = phi_format.sparkline([1.0, 2.0, 3.0, 4.0])
        self.assertEqual(len(rising), 4)
        self.assertNotEqual(rising[0], rising[-1])

    def test_metrics_text(self) -> None:
        text = phi_format.format_metrics(
            {"calls": 3, "failures": 1, "retries": 2, "avg_ms": 12.5, "by_endpoint": {"/save": 3}},
            extra={"绑定数": 2},
        )
        self.assertIn("API 调用：3", text)
        self.assertIn("12.5 ms", text)
        self.assertIn("/save: 3", text)
        self.assertIn("绑定数：2", text)

    def test_cjk_width_clipping(self) -> None:
        """长 CJK 行会被截断（按显示宽度，CJK 算 2）。"""
        long_line = "测" * 100
        clipped = phi_format._clip(long_line, limit=20)
        self.assertLessEqual(len(clipped), 20)
        self.assertTrue(clipped.endswith("…"))


# ---------------------------------------------------------------------------
# 7. 绑定存储
# ---------------------------------------------------------------------------


class BindingStoreTests(unittest.TestCase):
    def test_memory_only(self) -> None:
        store = phi_bindings.BindingStore(None)
        store.bind("qq", "1", "token-a")
        self.assertEqual(store.get("qq", "1").session_token, "token-a")
        self.assertTrue(store.is_bound("qq", "1"))
        self.assertEqual(store.stats()["persist"], False)

    def test_empty_token_rejected(self) -> None:
        store = phi_bindings.BindingStore(None)
        with self.assertRaises(ValueError):
            store.bind("qq", "1", "   ")

    def test_bad_version_rejected(self) -> None:
        store = phi_bindings.BindingStore(None)
        with self.assertRaises(ValueError):
            store.bind("qq", "1", "t", taptap_version="kr")

    def test_unbind(self) -> None:
        store = phi_bindings.BindingStore(None)
        store.bind("qq", "1", "t")
        self.assertTrue(store.unbind("qq", "1"))
        self.assertFalse(store.unbind("qq", "1"))
        self.assertIsNone(store.get("qq", "1"))

    def test_persist_roundtrip(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sub" / "phi_users.json"
            store = phi_bindings.BindingStore(path)
            store.bind("qq", "42", "token-z", taptap_version="global", bind_time="2026-01-01")
            self.assertTrue(path.exists())

            reloaded = phi_bindings.BindingStore(path)
            found = reloaded.get("qq", "42")
            self.assertIsNotNone(found)
            self.assertEqual(found.session_token, "token-z")
            self.assertEqual(found.taptap_version, "global")

    def test_atomic_write_leaves_bak(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "phi_users.json"
            store = phi_bindings.BindingStore(path)
            store.bind("qq", "1", "first")
            store.bind("qq", "2", "second")
            backups = list(Path(folder).glob("*.bak"))
            self.assertTrue(backups, "第二次写入应留下 .bak")

    def test_corrupt_file_raises_and_quarantines(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "phi_users.json"
            path.write_bytes(b"{not json")
            with self.assertRaises(phi_bindings.StoreError):
                phi_bindings.BindingStore(path)
            self.assertTrue(path.with_suffix(path.suffix + ".bad").exists())

    def test_clear(self) -> None:
        store = phi_bindings.BindingStore(None)
        store.bind("qq", "1", "a")
        store.bind("qq", "2", "b")
        self.assertEqual(store.clear(), 2)
        self.assertEqual(len(store), 0)

    def test_key_format(self) -> None:
        self.assertEqual(phi_bindings.binding_key("qq", "123"), "qq:123")


# ---------------------------------------------------------------------------
# 8. 插件工具面（端到端）
# ---------------------------------------------------------------------------


class PluginToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.shell = plugin_test_support.activate(
            phi_main, plugin_id="phigros", cls=phi_main.PhigrosPlugin,
            capabilities=[plugin_api.CAP_TOOLS],
        )

    def _plugin(self, steps: Any = None, **kwargs: Any) -> Any:
        clock = SilentClock()
        opener = FakeOpener(*(steps or ()))
        client = make_client(opener, clock=clock, **kwargs)
        return phi_main.PhigrosPlugin({}, client=client, store=phi_bindings.BindingStore(None))

    def test_tools_registered(self) -> None:
        self.assertEqual(
            self.shell.tool_names(),
            [
                "phi_b30",
                "phi_bind",
                "phi_bn_image",
                "phi_leaderboard",
                "phi_metrics",
                "phi_rank",
                "phi_rks_history",
                "phi_save",
                "phi_search",
                "phi_song",
                "phi_song_image",
                "phi_unbind",
                "phi_updates",
            ],
        )

    def test_bind_then_save(self) -> None:
        shell = plugin_test_support.activate(
            phi_main, plugin_id="phigros", cls=phi_main.PhigrosPlugin,
            capabilities=[plugin_api.CAP_TOOLS],
        )
        opener = FakeOpener(json_step(SAVE_PAYLOAD))
        plugin = phi_main.PhigrosPlugin(
            {}, client=make_client(opener), store=phi_bindings.BindingStore(None)
        )
        bound = plugin_api.run_sync(
            plugin.phi_bind({"platform": "qq", "user_id": "7", "session_token": "tok"})
        )
        self.assertTrue(bound["ok"])

        out = plugin_api.run_sync(plugin.phi_save({"platform": "qq", "user_id": "7"}))
        self.assertTrue(out["ok"])
        self.assertEqual(out["player"]["nickname"], "某玩家")
        self.assertIn("RKS", out["text"])

    def test_save_without_binding(self) -> None:
        plugin = self._plugin()
        out = plugin_api.run_sync(plugin.phi_save({}))
        self.assertEqual(out["error_kind"], "no_binding")

    def test_save_not_bound(self) -> None:
        plugin = self._plugin()
        out = plugin_api.run_sync(plugin.phi_save({"platform": "qq", "user_id": "nobody"}))
        self.assertEqual(out["error_kind"], "not_bound")

    def test_save_with_explicit_token(self) -> None:
        plugin = self._plugin([json_step(SAVE_PAYLOAD)])
        out = plugin_api.run_sync(plugin.phi_save({"session_token": "direct"}))
        self.assertTrue(out["ok"])

    def test_save_expired_token(self) -> None:
        plugin = self._plugin([http_error(401, {"detail": "token expired"})])
        out = plugin_api.run_sync(plugin.phi_save({"session_token": "bad"}))
        self.assertFalse(out["ok"])
        self.assertEqual(out["error_kind"], "status_error")
        self.assertEqual(out["status"], 401)

    def test_save_empty_payload(self) -> None:
        plugin = self._plugin([json_step({})])
        out = plugin_api.run_sync(plugin.phi_save({"session_token": "s"}))
        self.assertEqual(out["error_kind"], "empty_save")

    def test_b30_tool(self) -> None:
        plugin = self._plugin([json_step(SAVE_PAYLOAD)])
        out = plugin_api.run_sync(plugin.phi_b30({"session_token": "s", "limit": 10}))
        self.assertTrue(out["ok"])
        self.assertEqual(len(out["b30"]), 2)
        self.assertIn("Best10", out["text"])

    def test_b30_limit_bounds(self) -> None:
        plugin = self._plugin()
        out = plugin_api.run_sync(plugin.phi_b30({"session_token": "s", "limit": 99}))
        self.assertEqual(out["error_kind"], "bad_args")
        self.assertEqual(plugin.client.stats.calls, 0)

    def test_rks_history_tool(self) -> None:
        payload = {
            "items": [{"rks": 12.0, "rksJump": 0.1, "createdAt": "2026-01-01T00:00:00Z"}],
            "total": 1,
            "currentRks": 12.0,
            "peakRks": 12.0,
        }
        plugin = self._plugin([json_step(payload)])
        out = plugin_api.run_sync(plugin.phi_rks_history({"session_token": "s", "limit": 5}))
        self.assertTrue(out["ok"])
        self.assertIn("RKS 历史", out["text"])

    def test_rks_history_network_error(self) -> None:
        plugin = self._plugin([urllib.error.URLError("x")] * 3)
        out = plugin_api.run_sync(plugin.phi_rks_history({"session_token": "s"}))
        self.assertEqual(out["error_kind"], "network_error")

    def test_song_by_name(self) -> None:
        plugin = self._plugin()
        out = plugin_api.run_sync(plugin.phi_song({"song": "Spasmodic"}))
        self.assertTrue(out["ok"])
        self.assertEqual(out["song"]["song"], "Spasmodic")
        self.assertIn("曲师", out["text"])

    def test_song_not_found(self) -> None:
        plugin = self._plugin()
        out = plugin_api.run_sync(plugin.phi_song({"song": "zzz不存在zzz"}))
        self.assertEqual(out["error_kind"], "song_not_found")

    def test_song_empty(self) -> None:
        plugin = self._plugin()
        out = plugin_api.run_sync(plugin.phi_song({"song": "  "}))
        self.assertEqual(out["error_kind"], "bad_args")

    def test_song_with_record(self) -> None:
        plugin = self._plugin([json_step(SAVE_PAYLOAD)])
        out = plugin_api.run_sync(
            plugin.phi_song({"song": "Glaciaxion.SunsetRay", "session_token": "s"})
        )
        self.assertTrue(out["ok"])
        self.assertIsNotNone(out["record"])
        self.assertIn("你的成绩", out["text"])

    def test_search_tool(self) -> None:
        plugin = self._plugin()
        out = plugin_api.run_sync(plugin.phi_search({"keyword": "LeaF", "limit": 3}))
        self.assertTrue(out["ok"])
        self.assertLessEqual(len(out["items"]), 3)

    def test_search_empty_keyword(self) -> None:
        plugin = self._plugin()
        out = plugin_api.run_sync(plugin.phi_search({"keyword": ""}))
        self.assertEqual(out["error_kind"], "bad_args")

    def test_search_limit_bounds(self) -> None:
        plugin = self._plugin()
        out = plugin_api.run_sync(plugin.phi_search({"keyword": "a", "limit": 99}))
        self.assertEqual(out["error_kind"], "bad_args")

    def test_leaderboard_tool(self) -> None:
        plugin = self._plugin(
            [json_step({"items": [{"rank": 1, "alias": "甲", "score": 16.4}]})]
        )
        out = plugin_api.run_sync(plugin.phi_leaderboard({"limit": 5}))
        self.assertTrue(out["ok"])
        self.assertIn("甲", out["text"])

    def test_rank_tool_defaults(self) -> None:
        plugin = self._plugin([json_step({"items": []})])
        out = plugin_api.run_sync(plugin.phi_rank({}))
        self.assertTrue(out["ok"])
        self.assertEqual(out["start"], 1)
        self.assertEqual(out["end"], 10)

    def test_rank_tool_range(self) -> None:
        plugin = self._plugin([json_step({"items": []})])
        out = plugin_api.run_sync(plugin.phi_rank({"start": 100, "end": 110}))
        self.assertEqual(out["start"], 100)
        self.assertEqual(out["end"], 110)

    def test_updates_tool(self) -> None:
        plugin = self._plugin(
            [json_step([{"version": "3.0.0", "updateDate": "2026-01-01", "content": "新曲"}])]
        )
        out = plugin_api.run_sync(plugin.phi_updates({"count": 1}))
        self.assertTrue(out["ok"])
        self.assertIn("3.0.0", out["text"])

    def test_updates_wrong_shape(self) -> None:
        plugin = self._plugin([json_step({"not": "array"})])
        out = plugin_api.run_sync(plugin.phi_updates({}))
        self.assertEqual(out["error_kind"], "decode_error")

    def test_updates_count_bounds(self) -> None:
        plugin = self._plugin()
        out = plugin_api.run_sync(plugin.phi_updates({"count": 0}))
        self.assertEqual(out["error_kind"], "bad_args")
        # 参数错了不该花配额
        self.assertEqual(plugin.client.stats.calls, 0)

    def test_unbind_tool(self) -> None:
        plugin = self._plugin()
        plugin_api.run_sync(
            plugin.phi_bind({"platform": "qq", "user_id": "1", "session_token": "t"})
        )
        out = plugin_api.run_sync(plugin.phi_unbind({"platform": "qq", "user_id": "1"}))
        self.assertTrue(out["ok"])

    def test_bn_image_missing_action(self) -> None:
        """宿主没 message.send_image 时，报 ``platform_capability_missing`` 带动作名。"""
        platform_api.reset_client()
        plugin = self._plugin([FakeResponse(b"<svg></svg>", status=200)])
        out = plugin_api.run_sync(plugin.phi_bn_image({"session_token": "s", "chat_id": "c1"}))
        self.assertTrue(out["ok"])
        self.assertTrue(out["missing"])
        first = out["missing"][0]
        self.assertEqual(first["error"], "platform_capability_missing")
        self.assertEqual(first["action"], "message.send_image")

    def test_bn_image_sends_raw_bytes(self) -> None:
        """``message.send_image`` 现在收原始字节 → 服务端 SVG 真的能发出去。"""
        client = plugin_test_support.RecordingClient(supported={"message.send_image"})
        previous = platform_api.set_client(client)
        try:
            plugin = self._plugin([FakeResponse(b"<svg></svg>", status=200)])
            out = plugin_api.run_sync(
                plugin.phi_bn_image({"session_token": "s", "chat_id": "c1"})
            )
        finally:
            platform_api.set_client(previous)

        self.assertTrue(out["ok"])
        self.assertEqual(out["missing"], [])
        self.assertEqual(out["sent"][0]["action"], "message.send_image")
        action, params = client.calls[0]
        self.assertEqual(action, "message.send_image")
        self.assertIsInstance(params["image"], (bytes, bytearray))

    def test_bn_image_without_chat_returns_preview(self) -> None:
        plugin = self._plugin([FakeResponse(b"<svg></svg>", status=200)])
        out = plugin_api.run_sync(plugin.phi_bn_image({"session_token": "s"}))
        self.assertTrue(out["ok"])
        self.assertIn("preview", out)

    def test_song_image_candidates(self) -> None:
        payload = {"candidates": [{"id": "A.x", "name": "A"}]}
        plugin = self._plugin([FakeResponse(json.dumps(payload).encode(), status=200)])
        out = plugin_api.run_sync(plugin.phi_song_image({"session_token": "s", "song": "A"}))
        self.assertFalse(out["ok"])
        self.assertEqual(out["error_kind"], "ambiguous")
        self.assertEqual(out["candidates"][0]["id"], "A.x")

    def test_render_disabled(self) -> None:
        clock = SilentClock()
        opener = FakeOpener()
        client = make_client(opener, clock=clock)
        plugin = phi_main.PhigrosPlugin(
            {"enable_server_render": False},
            client=client,
            store=phi_bindings.BindingStore(None),
        )
        out = plugin_api.run_sync(plugin.phi_bn_image({"session_token": "s"}))
        self.assertEqual(out["error_kind"], "render_disabled")
        self.assertEqual(opener.calls, [])

    def test_metrics_tool(self) -> None:
        plugin = self._plugin([json_step({"items": []})])
        plugin_api.run_sync(plugin.phi_leaderboard({}))
        out = plugin_api.run_sync(plugin.phi_metrics({}))
        self.assertTrue(out["ok"])
        self.assertEqual(out["api"]["calls"], 1)
        self.assertEqual(out["songs"]["total"], 299)
        self.assertIn("endpoints", out)
        self.assertIn("text", out)

    def test_config_coercion(self) -> None:
        config = phi_main.load_config({"timeout": "15", "persist_bindings": "true", "default_search_limit": "3"})
        self.assertEqual(config["timeout"], 15.0)
        self.assertIs(config["persist_bindings"], True)
        self.assertEqual(config["default_search_limit"], 3)

    def test_config_bad_value_falls_back(self) -> None:
        config = phi_main.load_config({"timeout": "不是数字"})
        self.assertEqual(config["timeout"], phi_main.DEFAULTS["timeout"])

    def test_manifest_matches(self) -> None:
        import tomllib

        data = tomllib.loads((_PLUGIN_DIR / "plugin.toml").read_bytes().decode("utf-8"))
        self.assertEqual(data["id"], phi_main.PLUGIN_ID)
        self.assertEqual(data["main"], "main.py")


# ---------------------------------------------------------------------------
# 9. 真 HTTP（验证状态码/Retry-After 的语义）
# ---------------------------------------------------------------------------


class LiveHttpTests(unittest.TestCase):
    """起 127.0.0.1 的 http.server，验一次「真网络栈」下的行为。"""

    def _serve(self, handler_body: bytes, status: int = 200, headers: dict[str, str] | None = None):
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_a: Any) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(handler_body)))
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(handler_body)

            do_POST = do_GET  # noqa: N815

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        host, port = server.server_address[:2]
        return server, f"http://{host}:{port}/api"

    def test_live_success(self) -> None:
        payload = json.dumps({"items": [{"rank": 1, "alias": "真", "score": 16.0}]}).encode()
        server, base = self._serve(payload)
        try:
            client = phi_api.PhigrosClient(base_url=base, timeout=5)
            data = client.get_leaderboard()
            self.assertEqual(data["items"][0]["alias"], "真")
        finally:
            server.shutdown()
            server.server_close()

    def test_live_429_retry_after(self) -> None:
        server, base = self._serve(b'{"detail":"too many"}', status=429, headers={"Retry-After": "3"})
        clock = SilentClock()
        try:
            client = phi_api.PhigrosClient(
                base_url=base, timeout=5, clock=clock, sleep=clock.sleep, max_requests=100
            )
            with self.assertRaises(phi_api.RateLimitError) as caught:
                client.get_leaderboard()
            self.assertEqual(caught.exception.retry_after, 3.0)
        finally:
            server.shutdown()
            server.server_close()

    def test_live_500_retried(self) -> None:
        server, base = self._serve(b'{"e":1}', status=500)
        clock = SilentClock()
        try:
            client = phi_api.PhigrosClient(
                base_url=base, timeout=5, clock=clock, sleep=clock.sleep, max_requests=100
            )
            with self.assertRaises(phi_api.ApiStatusError) as caught:
                client.get_leaderboard()
            self.assertEqual(caught.exception.status, 500)
            self.assertEqual(client.stats.retries, 2)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
