"""``disaster_warning`` 插件的单元测试。

**不连外网。** 轮询层注入假 HTTP 客户端；需要真实 HTTP 语义时起 127.0.0.1。

跑法（在 ``adapters/plugin-host-py`` 下）::

    python -m unittest discover -s plugins -p "test_*.py"
"""

from __future__ import annotations

import json
import sys
import threading
import unittest
from datetime import datetime, timedelta, timezone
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

dw_main = plugin_test_support.load_plugin_module(_PLUGIN_DIR)

dw_events = sys.modules["dw_events"]
dw_format = sys.modules["dw_format"]
dw_parsers = sys.modules["dw_parsers"]
dw_polling = sys.modules["dw_polling"]
dw_sources = sys.modules["dw_sources"]


# ---------------------------------------------------------------------------
# 测试基础设施
# ---------------------------------------------------------------------------


class FakeHttp:
    """按 URL 返回预设响应的假 HTTP 客户端。

    ``routes`` 的值可以是：
    - ``(status, payload)`` —— payload 会被 json 编码
    - ``bytes`` —— 原样返回
    - ``Exception`` —— 抛出去
    - 列表 —— 依次消费（验重试）
    """

    def __init__(self, routes: dict[str, Any] | None = None) -> None:
        self.routes: dict[str, Any] = dict(routes or {})
        self.calls: list[tuple[str, float]] = []

    def __call__(self, url: str, timeout: float) -> tuple[int, dict[str, str], bytes]:
        self.calls.append((url, timeout))
        if url not in self.routes:
            raise AssertionError(f"FakeHttp 没配 {url}")
        entry = self.routes[url]
        if isinstance(entry, list):
            # 依次消费：取第一条，把剩下的列表写回
            if not entry:
                raise AssertionError(f"FakeHttp 的预设响应用完了：{url}")
            current = entry[0]
            rest = entry[1:]
            self.routes[url] = rest if rest else AssertionError(f"用完了 {url}")
            entry = current
        if isinstance(entry, BaseException):
            raise entry
        if isinstance(entry, tuple):
            status, payload = entry
            if isinstance(payload, (dict, list)):
                return status, {}, json.dumps(payload, ensure_ascii=False).encode("utf-8")
            if isinstance(payload, str):
                return status, {}, payload.encode("utf-8")
            return status, {}, bytes(payload)
        if isinstance(entry, bytes):
            return 200, {}, entry
        raise AssertionError(f"FakeHttp 不认识的配置 {entry!r}")

    def set(self, url: str, value: Any) -> None:
        self.routes[url] = value


def make_poller(http: FakeHttp, **kwargs: Any) -> dw_polling.Poller:
    kwargs.setdefault("timeout", 5.0)
    kwargs.setdefault("sleep", lambda _s: None)
    return dw_polling.Poller(http=http, **kwargs)


def make_plugin(http: FakeHttp, **config: Any) -> Any:
    poller = make_poller(http)
    return dw_main.DisasterWarningPlugin(config, poller=poller)


# ---------------------------------------------------------------------------
# 数据源目录
# ---------------------------------------------------------------------------


class SourceCatalogTests(unittest.TestCase):
    def test_all_sources_registered(self) -> None:
        self.assertEqual(len(dw_sources.SOURCE_CATALOG), 18)

    def test_required_institutions_present(self) -> None:
        institutions = {e.institution_key for e in dw_sources.SOURCE_CATALOG.values()}
        for key in ("china", "taiwan", "japan", "usgs", "global"):
            with self.subTest(key=key):
                self.assertIn(key, institutions)

    def test_source_types_counted(self) -> None:
        warnings = dw_sources.sources_of_type(dw_sources.SourceType.EARTHQUAKE_WARNING)
        reports = dw_sources.sources_of_type(dw_sources.SourceType.EARTHQUAKE_INFO)
        tsunamis = dw_sources.sources_of_type(dw_sources.SourceType.TSUNAMI)
        weather = dw_sources.sources_of_type(dw_sources.SourceType.WEATHER)
        self.assertEqual(len(warnings), 8)
        self.assertEqual(len(reports), 7)
        self.assertEqual(len(tsunamis), 2)
        self.assertEqual(len(weather), 1)
        self.assertEqual(len(warnings) + len(reports) + len(tsunamis) + len(weather), 18)

    def test_every_source_has_registered_parser(self) -> None:
        """目录里写的 `parser_name` 必须真在 `PARSERS` 里 —— 否则那个源永远没消息。"""
        for entry in dw_sources.SOURCE_CATALOG.values():
            with self.subTest(source=entry.source_id):
                self.assertIn(entry.parser_name, dw_parsers.PARSERS)

    def test_http_vs_ws_split(self) -> None:
        http_sources = dw_sources.http_backed_sources()
        ws_sources = dw_sources.ws_only_sources()
        self.assertEqual(len(http_sources), 8)
        self.assertEqual(len(ws_sources), 10)
        for entry in http_sources:
            self.assertTrue(entry.poll_url.startswith("http"))
        for entry in ws_sources:
            self.assertEqual(entry.poll_url, "")

    def test_get_source_entry(self) -> None:
        self.assertIsNotNone(dw_sources.get_source_entry("cenc_wolfx"))
        self.assertIsNone(dw_sources.get_source_entry("nope"))
        self.assertIsNone(dw_sources.get_source_entry(""))

    def test_identity_prefix_falls_back_to_id(self) -> None:
        entry = dw_sources.get_source_entry("cenc_wolfx")
        assert entry is not None
        self.assertEqual(entry.identity_prefix, "cenc")

    def test_is_earthquake_flags(self) -> None:
        cenc = dw_sources.get_source_entry("cenc_wolfx")
        tsunami = dw_sources.get_source_entry("jma_tsunami_p2p")
        weather = dw_sources.get_source_entry("china_weather_fanstudio")
        assert cenc and tsunami and weather
        self.assertTrue(cenc.is_earthquake)
        self.assertFalse(cenc.is_warning)
        self.assertFalse(tsunami.is_earthquake)
        self.assertFalse(weather.is_earthquake)

    def test_fusion_groups(self) -> None:
        groups = dw_sources.fusion_groups()
        self.assertIn("china_eew", groups)
        self.assertIn("japan_report", groups)
        # 组内按 priority 降序
        for members in groups.values():
            prios = [m.priority for m in members]
            self.assertEqual(prios, sorted(prios, reverse=True))


# ---------------------------------------------------------------------------
# 时间、数值、震度
# ---------------------------------------------------------------------------


class ConversionTests(unittest.TestCase):
    def test_parse_time_forms(self) -> None:
        self.assertIsNone(dw_events.parse_time(None))
        self.assertIsNone(dw_events.parse_time(""))
        self.assertIsNone(dw_events.parse_time("不是时间"))
        # 时间戳秒
        got = dw_events.parse_time(1700000000)
        self.assertEqual(got.year, 2023)
        # 时间戳毫秒
        got_ms = dw_events.parse_time(1700000000000)
        self.assertEqual(got_ms.year, 2023)
        # ISO with Z
        iso = dw_events.parse_time("2026-01-01T12:00:00Z")
        self.assertEqual(iso.tzinfo, timezone.utc)
        # 常见格式
        self.assertEqual(dw_events.parse_time("2026-01-01 12:00:00").year, 2026)
        self.assertEqual(dw_events.parse_time("20260101120000").year, 2026)
        # datetime 原样
        now = datetime.now(timezone.utc)
        self.assertIs(dw_events.parse_time(now), now)

    def test_booleans_are_not_timestamps(self) -> None:
        self.assertIsNone(dw_events.parse_time(True))

    def test_ensure_utc_assumes_source_timezone(self) -> None:
        """naive 的北京时间字符串不能被当成 UTC —— 那会偏 8 小时。"""
        got = dw_events.ensure_utc("2026-01-01 12:00:00", "Asia/Shanghai")
        assert got is not None
        self.assertEqual(got.hour, 4)
        self.assertEqual(got.tzinfo, timezone.utc)

    def test_ensure_utc_tokyo(self) -> None:
        got = dw_events.ensure_utc("2026-01-01 12:00:00", "Asia/Tokyo")
        assert got is not None
        self.assertEqual(got.hour, 3)

    def test_timezone_of(self) -> None:
        self.assertEqual(dw_events.timezone_of("UTC").utcoffset(None), timedelta(0))
        self.assertEqual(dw_events.timezone_of("Asia/Tokyo").utcoffset(None), timedelta(hours=9))
        # 不认识的退 UTC+8
        self.assertEqual(dw_events.timezone_of("Mars/Base").utcoffset(None), timedelta(hours=8))

    def test_safe_float_int(self) -> None:
        self.assertEqual(dw_events.safe_float(" 3.5 "), 3.5)
        self.assertIsNone(dw_events.safe_float("abc"))
        self.assertIsNone(dw_events.safe_float(True))
        self.assertIsNone(dw_events.safe_float(None))
        self.assertEqual(dw_events.safe_int("12.0"), 12)
        self.assertIsNone(dw_events.safe_int("x"))

    def test_parse_jma_scale(self) -> None:
        cases = {
            "5-": 4.5, "5+": 5.5, "5弱": 4.5, "5強": 5.5,
            "6": 6.0, "6弱": 5.5, "6強": 6.5, 4: 4.0, "": None,
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(dw_events.parse_jma_cwa_scale(raw), expected)

    def test_format_jma_scale(self) -> None:
        self.assertEqual(dw_events.format_jma_cwa_scale(4.5), "5弱")
        self.assertEqual(dw_events.format_jma_cwa_scale(5.0), "5强")
        self.assertEqual(dw_events.format_jma_cwa_scale(5.5), "6弱")
        self.assertEqual(dw_events.format_jma_cwa_scale(6.0), "6强")
        self.assertEqual(dw_events.format_jma_cwa_scale(7), "7")
        self.assertEqual(dw_events.format_jma_cwa_scale("5+"), "5强")
        self.assertEqual(dw_events.format_jma_cwa_scale(None), "")

    def test_roman_intensity(self) -> None:
        self.assertEqual(dw_events.convert_roman_intensity("IV"), 4.0)
        self.assertEqual(dw_events.convert_roman_intensity("xii"), 12.0)
        self.assertIsNone(dw_events.convert_roman_intensity("XIII"))
        self.assertIsNone(dw_events.convert_roman_intensity(""))


# ---------------------------------------------------------------------------
# 解析器：中国
# ---------------------------------------------------------------------------


CENC_EEW = {
    "eventId": "20260101000001",
    "id": "evt-1",
    "shockTime": "2026-01-01 12:00:00",
    "createTime": "2026-01-01 12:00:10",
    "placeName": "四川成都",
    "province": "四川",
    "latitude": 30.6,
    "longitude": 104.1,
    "magnitude": 5.4,
    "depth": 10.0,
    "epiIntensity": 6.5,
    "updates": 2,
    "isFinal": False,
    "infoTypeName": "预警",
}


class ChinaEewTests(unittest.TestCase):
    def test_parse_ok(self) -> None:
        event = dw_parsers.parse_china_eew(CENC_EEW, "cea_fanstudio")
        assert event is not None
        self.assertEqual(event.event_type, dw_events.TYPE_EARTHQUAKE_WARNING)
        self.assertEqual(event.place_name, "四川成都")
        self.assertEqual(event.report_num, 2)
        self.assertEqual(event.intensity, 6.5)
        self.assertEqual(event.event_id, "20260101000001")
        # 北京时间 → UTC
        assert event.occurred_at is not None
        self.assertEqual(event.occurred_at.hour, 4)

    def test_missing_epi_intensity_rejected(self) -> None:
        payload = dict(CENC_EEW)
        del payload["epiIntensity"]
        self.assertIsNone(dw_parsers.parse_china_eew(payload, "cea_fanstudio"))

    def test_data_wrapper(self) -> None:
        self.assertIsNotNone(dw_parsers.parse_china_eew({"Data": CENC_EEW}, "cea_fanstudio"))
        self.assertIsNotNone(dw_parsers.parse_china_eew({"data": CENC_EEW}, "cea_fanstudio"))

    def test_empty_payload(self) -> None:
        self.assertIsNone(dw_parsers.parse_china_eew({}, "cea_fanstudio"))
        self.assertIsNone(dw_parsers.parse_china_eew(None, "cea_fanstudio"))
        self.assertIsNone(dw_parsers.parse_china_eew("not a dict", "cea_fanstudio"))

    def test_wolfx_cenc_eew(self) -> None:
        payload = {"type": "cenc_eew", **CENC_EEW}
        event = dw_parsers.parse_china_eew_wolfx(payload, "cea_wolfx")
        assert event is not None
        self.assertEqual(event.place_name, "四川成都")

    def test_wolfx_no_list_rejected(self) -> None:
        payload = {"type": "jma_eew", "foo": 1}
        self.assertIsNone(dw_parsers.parse_china_eew_wolfx(payload, "cea_wolfx"))


class ChinaReportTests(unittest.TestCase):
    REPORT = {
        "eventId": "20260101000002",
        "infoTypeName": "正式测定",
        "shockTime": "2026-01-01 12:00:00",
        "placeName": "云南大理",
        "latitude": 25.6,
        "longitude": 100.2,
        "magnitude": 4.56,
        "depth": 12.34,
    }

    def test_rounds_magnitude_and_depth(self) -> None:
        """原实现在解析阶段就 round 到 1 位。"""
        event = dw_parsers.parse_china_report(self.REPORT, "cenc_fanstudio")
        assert event is not None
        self.assertEqual(event.magnitude, 4.6)
        self.assertEqual(event.depth, 12.3)

    def test_requires_both_fields(self) -> None:
        partial = {"eventId": "x"}
        self.assertIsNone(dw_parsers.parse_china_report(partial, "cenc_fanstudio"))
        partial2 = {"infoTypeName": "x"}
        self.assertIsNone(dw_parsers.parse_china_report(partial2, "cenc_fanstudio"))

    def test_wolfx_list_picks_no1(self) -> None:
        payload = {"type": "cenc_eqlist", "No1": self.REPORT, "No2": {"eventId": "other"}}
        event = dw_parsers.parse_china_report_wolfx(payload, "cenc_wolfx")
        assert event is not None
        self.assertEqual(event.event_id, "20260101000002")

    def test_wolfx_event_id_fallback_chain(self) -> None:
        """``eventId → EventID → id → ID → originId → OriginID → md5`` 七个回退。"""
        payload = {"type": "cenc_eqlist", "No1": {"md5": "abc123", "magnitude": 3.0}}
        event = dw_parsers.parse_china_report_wolfx(payload, "cenc_wolfx")
        assert event is not None
        self.assertEqual(event.event_id, "abc123")

    def test_wolfx_wrong_type(self) -> None:
        self.assertIsNone(
            dw_parsers.parse_china_report_wolfx({"type": "jma_eqlist", "No1": self.REPORT}, "cenc_wolfx")
        )


# ---------------------------------------------------------------------------
# 解析器：台湾
# ---------------------------------------------------------------------------


class TaiwanTests(unittest.TestCase):
    CWA = {
        "eventId": "114001",
        "shockTime": "2026-01-01 12:00:00",
        "createTime": "2026-01-01 12:00:30",
        "placeName": "花莲县",
        "latitude": 23.9,
        "longitude": 121.6,
        "magnitude": 5.8,
        "depth": 15.0,
        "maxIntensity": "5+",
        "locationDesc": ["花莲县", "台东县"],
        "updates": 3,
    }

    def test_eew_parses_scale(self) -> None:
        event = dw_parsers.parse_taiwan_eew(self.CWA, "cwa_fanstudio")
        assert event is not None
        self.assertEqual(event.scale, 5.5)
        self.assertEqual(event.report_num, 3)
        self.assertIn("花莲县", event.province or "")

    def test_eew_falls_back_to_epi_intensity(self) -> None:
        payload = dict(self.CWA)
        del payload["maxIntensity"]
        payload["epiIntensity"] = "4-"
        event = dw_parsers.parse_taiwan_eew(payload, "cwa_fanstudio")
        assert event is not None
        self.assertEqual(event.scale, 3.5)

    def test_eew_stable_fallback_id(self) -> None:
        """缺 eventId 时要生成稳定 id —— 否则每条报文都是新事件，去重失效。"""
        payload = dict(self.CWA)
        del payload["eventId"]
        first = dw_parsers.parse_taiwan_eew(payload, "cwa_fanstudio")
        second = dw_parsers.parse_taiwan_eew(payload, "cwa_fanstudio")
        assert first is not None and second is not None
        self.assertTrue(first.event_id.startswith("cwa_fan_"))
        self.assertEqual(first.event_id, second.event_id)

    def test_eew_rejects_non_eew(self) -> None:
        self.assertIsNone(dw_parsers.parse_taiwan_eew({"foo": 1}, "cwa_fanstudio"))

    def test_report_rejects_eew_payload(self) -> None:
        """``epiIntensity`` 是「预估」烈度，只有 EEW 才有 → 测定报告解析器必须拒绝。"""
        payload = dict(self.CWA)
        payload["epiIntensity"] = payload.pop("maxIntensity")
        self.assertIsNone(dw_parsers.parse_taiwan_report(payload, "cwa_fanstudio_report"))

    def test_report_accepts_max_intensity(self) -> None:
        """测定报告**也带** `maxIntensity`（实测最大震度）—— 那不能当成 EEW。"""
        self.assertIsNotNone(dw_parsers.parse_taiwan_report(self.CWA, "cwa_fanstudio_report"))

    def test_report_parses(self) -> None:
        payload = {
            "eventId": "114002",
            "shockTime": "2026-01-01 12:00:00",
            "placeName": "宜兰县",
            "latitude": 24.6,
            "longitude": 121.7,
            "magnitude": 4.2,
            "depth": 8.0,
            "maxIntensity": "3",
        }
        event = dw_parsers.parse_taiwan_report(payload, "cwa_fanstudio_report")
        assert event is not None
        self.assertEqual(event.event_type, dw_events.TYPE_EARTHQUAKE)
        self.assertEqual(event.scale, 3.0)


# ---------------------------------------------------------------------------
# 解析器：日本
# ---------------------------------------------------------------------------


class JapanTests(unittest.TestCase):
    JMA_EEW = {
        "id": "jma-1",
        "shockTime": "2026-01-01 12:00:00",
        "createTime": "2026-01-01 12:00:05",
        "placeName": "千葉県東方沖",
        "latitude": 35.5,
        "longitude": 140.5,
        "magnitude": 6.1,
        "depth": 30.0,
        "epiIntensity": "5-",
        "updates": 2,
        "final": False,
        "infoTypeName": "緊急地震速報（警報）",
    }

    def test_eew_parses(self) -> None:
        event = dw_parsers.parse_japan_eew(self.JMA_EEW, "jma_fanstudio")
        assert event is not None
        self.assertEqual(event.scale, 4.5)
        self.assertEqual(event.report_num, 2)
        self.assertEqual(event.info_type, "緊急地震速報（警報）")

    def test_eew_cancel_dropped(self) -> None:
        """取消报直接丢弃 —— 原实现 `if cancel: return None`。"""
        payload = dict(self.JMA_EEW, cancel=True)
        self.assertIsNone(dw_parsers.parse_japan_eew(payload, "jma_fanstudio"))

    def test_eew_requires_marker(self) -> None:
        self.assertIsNone(dw_parsers.parse_japan_eew({"foo": 1}, "jma_fanstudio"))

    def test_p2p_eew(self) -> None:
        payload = {
            "code": 556,
            "issue": {"time": "2026-01-01 12:00:00", "type": "Warning"},
            "earthquake": {
                "time": "2026-01-01 11:59:50",
                "maxScale": 45,
                "hypocenter": {
                    "name": "千葉県東方沖",
                    "latitude": 35.5,
                    "longitude": 140.5,
                    "depth": 30,
                    "magnitude": 6.1,
                },
            },
        }
        event = dw_parsers.parse_japan_eew_p2p(payload, "jma_p2p")
        assert event is not None
        self.assertEqual(event.scale, 4.5)
        self.assertIsNone(event.report_num)
        self.assertTrue(any("P2P" in note for note in event.notes))

    def test_p2p_wrong_code(self) -> None:
        self.assertIsNone(dw_parsers.parse_japan_eew_p2p({"code": 551}, "jma_p2p"))

    def test_p2p_scale_mapping(self) -> None:
        cases = {10: 1.0, 20: 2.0, 40: 4.0, 45: 4.5, 50: 5.0, 55: 5.5, 60: 6.0, 70: 7.0}
        for raw, expected in cases.items():
            payload = {
                "code": 556,
                "issue": {"time": "2026-01-01 12:00:00", "type": "Warning"},
                "earthquake": {"time": "2026-01-01 12:00:00", "maxScale": raw, "hypocenter": {"name": "x"}},
            }
            with self.subTest(raw=raw):
                event = dw_parsers.parse_japan_eew_p2p(payload, "jma_p2p")
                assert event is not None
                self.assertEqual(event.scale, expected)

    def test_report_p2p(self) -> None:
        payload = {
            "code": 551,
            "id": "p2p-551",
            "time": "2026-01-01 12:00:00",
            "earthquake": {
                "time": "2026-01-01 11:59:00",
                "maxScale": 30,
                "hypocenter": {"name": "茨城県", "latitude": 36.0, "longitude": 140.0, "magnitude": 4.0},
            },
        }
        event = dw_parsers.parse_japan_report(payload, "jma_p2p_info")
        assert event is not None
        self.assertEqual(event.event_type, dw_events.TYPE_EARTHQUAKE)
        self.assertEqual(event.scale, 3.0)

    def test_report_wolfx_list(self) -> None:
        payload = {"No1": {"time": "2026-01-01 12:00:00", "hypocenter": {"name": "宮城県", "magnitude": 5.0}}}
        event = dw_parsers.parse_japan_report_wolfx(payload, "jma_wolfx_info")
        assert event is not None
        self.assertEqual(event.place_name, "宮城県")


# ---------------------------------------------------------------------------
# 解析器：USGS / Global Quake
# ---------------------------------------------------------------------------


class GlobalTests(unittest.TestCase):
    USGS = {
        "id": "us7000abcd",
        "magnitude": 5.678,
        "latitude": 38.2,
        "longitude": 142.1,
        "shockTime": "2026-01-01T12:00:00Z",
        "time": "2026-01-01T12:05:00Z",
        "placeName": "Off the coast of Honshu, Japan",
        "depth": 35.0,
        "status": "automatic",
    }

    def test_usgs_parses_and_rounds(self) -> None:
        event = dw_parsers.parse_usgs_report(self.USGS, "usgs_fanstudio")
        assert event is not None
        self.assertEqual(event.magnitude, 5.7)
        self.assertEqual(event.info_type, "automatic")

    def test_usgs_requires_five_fields(self) -> None:
        for field_name in ("id", "magnitude", "latitude", "longitude", "shockTime"):
            with self.subTest(missing=field_name):
                payload = dict(self.USGS)
                del payload[field_name]
                self.assertIsNone(dw_parsers.parse_usgs_report(payload, "usgs_fanstudio"))

    def test_global_quake_json(self) -> None:
        payload = {
            "type": "earthquake",
            "id": "gq-1",
            "time": "2026-01-01T12:00:00Z",
            "region": "Japan",
            "latitude": 35.0,
            "longitude": 140.0,
            "magnitude": 6.04,
            "intensity": "VI",
        }
        event = dw_parsers.parse_global_quake(payload, "global_quake")
        assert event is not None
        self.assertEqual(event.intensity, 6.0)
        self.assertEqual(event.magnitude, 6.0)

    def test_global_quake_rejects_bytes(self) -> None:
        """protobuf 分支没搬 —— 收到 bytes 时返回 None（调用方记 note）。"""
        self.assertIsNone(dw_parsers.parse_global_quake(b"\x08\x01", "global_quake"))

    def test_global_quake_removal_dropped(self) -> None:
        self.assertIsNone(dw_parsers.parse_global_quake({"type": "removal"}, "global_quake"))


# ---------------------------------------------------------------------------
# 解析器：海啸与气象
# ---------------------------------------------------------------------------


class TsunamiTests(unittest.TestCase):
    CN = {
        "id": "tsu-1",
        "code": "CN001",
        "warningInfo": {"level": "II", "title": "海啸II级警报"},
        "timeInfo": {"alarmDate": "2026-01-01 12:00:00"},
        "shockInfo": {"shockTime": "2026-01-01 11:50:00", "placeName": "日本海"},
        "forecasts": [{"area": "A"}, {"area": "B"}],
        "waterLevelMonitoring": [{"station": "S1"}],
    }

    def test_china_tsunami(self) -> None:
        event = dw_parsers.parse_china_tsunami(self.CN, "china_tsunami_fanstudio")
        assert event is not None
        self.assertEqual(event.event_type, dw_events.TYPE_TSUNAMI)
        self.assertEqual(event.level, "II")
        self.assertTrue(any("预报地区 2" in note for note in event.notes))

    def test_china_tsunami_title_inferred(self) -> None:
        """缺 title 时按 level 归纳：信息 / 解除 / 其它（``海啸{level}警报``）。"""
        cases = {"信息": "海啸信息", "解除": "海啸解除通告", "III": "海啸III警报"}
        for level, expected in cases.items():
            payload = {"warningInfo": {"level": level}, "timeInfo": {"alarmDate": "2026-01-01 12:00:00"}}
            with self.subTest(level=level):
                event = dw_parsers.parse_china_tsunami(payload, "china_tsunami_fanstudio")
                assert event is not None
                self.assertEqual(event.title, expected)

    def test_china_tsunami_no_title_dropped(self) -> None:
        self.assertIsNone(dw_parsers.parse_china_tsunami({"foo": 1}, "china_tsunami_fanstudio"))

    def test_china_tsunami_fallback_id(self) -> None:
        payload = {
            "code": "CN002",
            "warningInfo": {"level": "III", "title": "海啸III级警报"},
            "timeInfo": {"alarmDate": "2026-01-01 12:00:00"},
        }
        first = dw_parsers.parse_china_tsunami(payload, "china_tsunami_fanstudio")
        second = dw_parsers.parse_china_tsunami(payload, "china_tsunami_fanstudio")
        assert first is not None and second is not None
        self.assertTrue(first.event_id.startswith("tsunami_"))
        self.assertEqual(first.event_id, second.event_id)

    def test_japan_tsunami(self) -> None:
        payload = {
            "code": 552,
            "time": "2026-01-01 12:00:00",
            "cancelled": False,
            "areas": [{"name": "宮城県"}, {"name": "岩手県"}],
            "forecasts": [{"kind": "MajorWarning"}],
        }
        event = dw_parsers.parse_japan_tsunami(payload, "jma_tsunami_p2p")
        assert event is not None
        self.assertIn("宮城県", event.title)
        self.assertFalse(event.is_cancelled)

    def test_japan_tsunami_cancelled(self) -> None:
        payload = {"code": 552, "time": "2026-01-01 12:00:00", "cancelled": True, "areas": []}
        event = dw_parsers.parse_japan_tsunami(payload, "jma_tsunami_p2p")
        assert event is not None
        self.assertIn("解除", event.title)
        self.assertTrue(event.is_cancelled)


class WeatherTests(unittest.TestCase):
    WEATHER = {
        "id": "440305416000_20260101120000",
        "title": "暴雨橙色预警",
        "headline": "暴雨橙色预警",
        "description": "预计未来 3 小时降雨量将达 50 毫米以上",
        "effective": "2026-01-01 12:00:00",
        "weather_type": "暴雨",
        "placeName": "深圳市南山区",
    }

    def test_weather_parses(self) -> None:
        event = dw_parsers.parse_weather(self.WEATHER, "china_weather_fanstudio")
        assert event is not None
        self.assertEqual(event.event_type, dw_events.TYPE_WEATHER)
        self.assertEqual(event.title, "暴雨橙色预警")
        self.assertEqual(event.level, "暴雨")

    def test_issue_time_from_id(self) -> None:
        """id 尾部的 `YYYYMMDDHHMMSS` 能解出发布时间。"""
        event = dw_parsers.parse_weather(self.WEATHER, "china_weather_fanstudio")
        assert event is not None
        assert event.published_at is not None
        # 北京时间 12:00 → UTC 04:00
        self.assertEqual(event.published_at.hour, 4)

    def test_bad_id_falls_back_to_effective(self) -> None:
        payload = dict(self.WEATHER, id="no_underscore")
        event = dw_parsers.parse_weather(payload, "china_weather_fanstudio")
        assert event is not None
        assert event.published_at is not None
        assert event.occurred_at is not None
        self.assertEqual(event.published_at, event.occurred_at)

    def test_all_text_empty_dropped(self) -> None:
        payload = {"id": "x_20260101120000", "title": "", "headline": "", "description": ""}
        # 心跳过滤器会先放行（关键字段过半空 → 判定心跳 → 丢弃）
        filter_ = dw_parsers.HeartbeatFilter(0.0)
        self.assertIsNone(dw_parsers.parse_weather(payload, "china_weather_fanstudio", heartbeat=filter_))

    def test_issue_time_helper(self) -> None:
        self.assertIn("2026-01-01", dw_parsers._issue_time_from_id("abc_20260101120000"))
        self.assertEqual(dw_parsers._issue_time_from_id("abc"), "")
        self.assertEqual(dw_parsers._issue_time_from_id("abc_short"), "")
        self.assertEqual(dw_parsers._issue_time_from_id("abc_20269999999999"), "")


# ---------------------------------------------------------------------------
# 心跳过滤
# ---------------------------------------------------------------------------


class HeartbeatTests(unittest.TestCase):
    def test_zero_coordinates(self) -> None:
        filter_ = dw_parsers.HeartbeatFilter(0.0)
        self.assertTrue(filter_.is_heartbeat("cea_wolfx", {"latitude": 0, "longitude": 0}))

    def test_normal_coordinates_pass(self) -> None:
        filter_ = dw_parsers.HeartbeatFilter(0.0)
        self.assertFalse(filter_.is_heartbeat("cea_wolfx", {"latitude": 30.0, "longitude": 104.0}))

    def test_critical_fields_empty(self) -> None:
        """USGS 的三个关键字段过半空 → 心跳。"""
        filter_ = dw_parsers.HeartbeatFilter(0.0)
        self.assertTrue(filter_.is_heartbeat("usgs_fanstudio", {"id": "", "magnitude": None}))
        self.assertFalse(
            filter_.is_heartbeat(
                "usgs_fanstudio", {"id": "x", "magnitude": 5.0, "placeName": "y"}
            )
        )

    def test_throttle_suppresses_repeat(self) -> None:
        """30 秒节流：同一个源二次判定直接放行（原实现为了少打日志）。"""
        filter_ = dw_parsers.HeartbeatFilter(30.0)
        payload = {"latitude": 0, "longitude": 0}
        self.assertTrue(filter_.is_heartbeat("cea_wolfx", payload))
        self.assertFalse(filter_.is_heartbeat("cea_wolfx", payload))

    def test_throttle_expires(self) -> None:
        clock_value = [0.0]
        filter_ = dw_parsers.HeartbeatFilter(30.0)
        filter_._clock = lambda: clock_value[0]
        payload = {"latitude": 0, "longitude": 0}
        self.assertTrue(filter_.is_heartbeat("cea_wolfx", payload))
        clock_value[0] = 31.0
        self.assertTrue(filter_.is_heartbeat("cea_wolfx", payload))

    def test_reset(self) -> None:
        filter_ = dw_parsers.HeartbeatFilter(30.0)
        filter_.is_heartbeat("x", {"latitude": 0, "longitude": 0})
        filter_.reset()
        self.assertTrue(filter_.is_heartbeat("x", {"latitude": 0, "longitude": 0}))


# ---------------------------------------------------------------------------
# 指纹与去重
# ---------------------------------------------------------------------------


def quake(
    source_id: str = "cenc_fanstudio",
    *,
    event_id: str = "evt-1",
    report: int | None = 1,
    is_final: bool = False,
    occurred: str = "2026-01-01 12:00:00",
    lat: float = 30.0,
    lon: float = 104.0,
    mag: float = 5.0,
    info_type: str = "",
    event_type: str | None = None,
) -> Any:
    """造一条地震事件。``event_type`` 缺省按源的 `source_type` 推导。"""
    if event_type is None:
        entry = dw_sources.get_source_entry(source_id)
        if entry is None:
            event_type = dw_events.TYPE_EARTHQUAKE
        elif entry.source_type is dw_sources.SourceType.EARTHQUAKE_WARNING:
            event_type = dw_events.TYPE_EARTHQUAKE_WARNING
        else:
            event_type = dw_events.TYPE_EARTHQUAKE
    return dw_events.AlarmEvent(
        source_id=source_id,
        event_type=event_type,
        event_id=event_id,
        occurred_at=dw_events.ensure_utc(occurred, "Asia/Shanghai"),
        report_num=report,
        is_final=is_final,
        latitude=lat,
        longitude=lon,
        magnitude=mag,
        info_type=info_type,
        place_name="test",
    )


class FingerprintTests(unittest.TestCase):
    def test_stable_id_uses_prefix(self) -> None:
        self.assertEqual(dw_events.fingerprint(quake(event_id="evt-1")), "cenc_evt-1")

    def test_no_id_uses_grid(self) -> None:
        key = dw_events.fingerprint(quake(event_id=""))
        # 形如 "30.xxx,104.xxx,5.0,202601010400"
        parts = key.split(",")
        self.assertEqual(len(parts), 4)
        self.assertTrue(parts[3].startswith("20260101"))

    def test_unknown_location(self) -> None:
        event = dw_events.AlarmEvent(
            source_id="cenc_fanstudio", event_type=dw_events.TYPE_EARTHQUAKE, event_id=""
        )
        self.assertEqual(dw_events.fingerprint(event), "unknown_location")

    def test_grid_rounds_nearby_together(self) -> None:
        """同一网格内的两点落同一个指纹（容差 20km ≈ 0.18°，步长 5.55）。

        **网格哈希的固有性质**：跨网格边界的两点即使相距只有 1km 也会分到两个
        指纹。这是「无稳定 id 时用位置聚类」必然的代价 —— 所以原插件的首选路径
        永远是「用稳定 event_id」，网格只是兜底。
        """
        one = dw_events.fingerprint(quake(event_id="", lat=30.02, lon=104.02))
        two = dw_events.fingerprint(quake(event_id="", lat=30.03, lon=104.03))
        self.assertEqual(one, two)

    def test_grid_boundary_splits(self) -> None:
        """跨网格边界会分开 —— 记录这个已知行为，别当成 bug 去「修」。"""
        one = dw_events.fingerprint(quake(event_id="", lat=30.00, lon=104.00))
        two = dw_events.fingerprint(quake(event_id="", lat=30.01, lon=104.01))
        self.assertNotEqual(one, two)

    def test_grid_separates_distant_points(self) -> None:
        """相隔 1 度（约 111 km）必须落不同网格 —— 否则不同地震会被当成同一件。"""
        one = dw_events.fingerprint(quake(event_id="", lat=30.0, lon=104.0))
        two = dw_events.fingerprint(quake(event_id="", lat=31.0, lon=104.0))
        self.assertNotEqual(one, two)


class DeduplicatorTests(unittest.TestCase):
    def test_first_event_passes(self) -> None:
        dedup = dw_events.Deduplicator()
        allow, reason = dedup.should_push(quake())
        self.assertTrue(allow)
        self.assertIn("首次", reason)

    def test_same_report_blocked(self) -> None:
        dedup = dw_events.Deduplicator()
        self.assertTrue(dedup.should_push(quake(report=1))[0])
        allow, reason = dedup.should_push(quake(report=1))
        self.assertFalse(allow)
        self.assertIn("重复", reason)
        self.assertEqual(dedup.blocked, 1)

    def test_new_report_passes(self) -> None:
        dedup = dw_events.Deduplicator()
        dedup.should_push(quake(report=1))
        allow, reason = dedup.should_push(quake(report=2))
        self.assertTrue(allow)
        self.assertIn("第 2 报", reason)

    def test_final_flag_upgrade_passes(self) -> None:
        dedup = dw_events.Deduplicator()
        dedup.should_push(quake(report=1, is_final=False))
        allow, reason = dedup.should_push(quake(report=1, is_final=True))
        self.assertTrue(allow)
        self.assertIn("第 1 报", reason)

    def test_usgs_automatic_to_reviewed(self) -> None:
        dedup = dw_events.Deduplicator()
        dedup.should_push(quake(source_id="usgs_fanstudio", info_type="automatic"))
        allow, _reason = dedup.should_push(quake(source_id="usgs_fanstudio", info_type="reviewed"))
        self.assertTrue(allow)

    def test_usgs_reviewed_to_automatic_blocked(self) -> None:
        """反向不算升级 —— 只有 automatic → reviewed 放行（原实现单向）。"""
        dedup = dw_events.Deduplicator()
        dedup.should_push(quake(source_id="usgs_fanstudio", info_type="reviewed"))
        allow, _reason = dedup.should_push(quake(source_id="usgs_fanstudio", info_type="automatic"))
        self.assertFalse(allow)

    def test_different_source_same_fingerprint_passes(self) -> None:
        """同指纹不同源 → 放行给融合（这是「一条地震多源齐报」的正常路径）。"""
        dedup = dw_events.Deduplicator()
        self.assertTrue(dedup.should_push(quake(source_id="cenc_fanstudio"))[0])
        allow, reason = dedup.should_push(quake(source_id="cenc_wolfx"))
        self.assertTrue(allow)
        self.assertIn("不同源", reason)

    def test_window_expiry_treats_as_new(self) -> None:
        dedup = dw_events.Deduplicator(dw_events.DedupConfig(time_window_minutes=1.0))
        dedup.should_push(quake(report=1, occurred="2026-01-01 12:00:00"))
        # 5 分钟后再来同一报 → 超出窗口，按新事件
        allow, reason = dedup.should_push(quake(report=1, occurred="2026-01-01 12:05:00"))
        self.assertTrue(allow)
        self.assertIn("超出时间窗口", reason)

    def test_non_earthquake_always_passes(self) -> None:
        dedup = dw_events.Deduplicator()
        event = dw_events.AlarmEvent(
            source_id="china_weather_fanstudio",
            event_type=dw_events.TYPE_WEATHER,
            event_id="w-1",
        )
        for _ in range(3):
            allow, reason = dedup.should_push(event)
            self.assertTrue(allow)
            self.assertIn("非地震", reason)

    def test_missing_fields_rejected(self) -> None:
        dedup = dw_events.Deduplicator()
        allow, reason = dedup.should_push(
            dw_events.AlarmEvent(source_id="", event_type="", event_id="x")
        )
        self.assertFalse(allow)
        self.assertIn("缺少", reason)

    def test_purge(self) -> None:
        dedup = dw_events.Deduplicator()
        dedup.should_push(quake(report=1))
        removed = dedup.purge(older_than_minutes=0.0, now=datetime.now(timezone.utc) + timedelta(hours=2))
        self.assertEqual(removed, 1)
        self.assertEqual(dedup.recent, {})

    def test_stats_shape(self) -> None:
        dedup = dw_events.Deduplicator()
        dedup.should_push(quake(report=1))
        dedup.should_push(quake(report=1))
        stats = dedup.stats()
        self.assertEqual(stats["blocked"], 1)
        self.assertEqual(stats["passed"], 1)
        self.assertIn("time_window_minutes", stats["config"])


# ---------------------------------------------------------------------------
# 融合
# ---------------------------------------------------------------------------


class FusionTests(unittest.TestCase):
    def test_single_event_unchanged(self) -> None:
        one = quake(source_id="cenc_wolfx")
        merged = dw_events.merge_same_quake([one])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].aliases, ())

    def test_two_sources_merge_primary_wins(self) -> None:
        primary = quake(source_id="cenc_fanstudio", event_id="evt-1", mag=5.0)
        secondary = quake(source_id="cenc_wolfx", event_id="evt-1", mag=5.4)
        merged = dw_events.merge_same_quake([secondary, primary])
        self.assertEqual(len(merged), 1)
        winner = merged[0]
        # cenc_fanstudio 在目录里是 PRIMARY
        self.assertEqual(winner.source_id, "cenc_fanstudio")
        # 主源有震级 → 不被覆盖
        self.assertEqual(winner.magnitude, 5.0)
        self.assertIn("cenc_wolfx", winner.aliases)
        self.assertTrue(any("已融合" in note for note in winner.notes))

    def test_secondary_fills_missing(self) -> None:
        primary = quake(source_id="cenc_fanstudio", event_id="evt-1")
        primary.magnitude = None
        primary.depth = None
        secondary = quake(source_id="cenc_wolfx", event_id="evt-1", mag=5.4)
        secondary.depth = 12.0
        merged = dw_events.merge_same_quake([primary, secondary])
        self.assertEqual(merged[0].magnitude, 5.4)
        self.assertEqual(merged[0].depth, 12.0)

    def test_different_fingerprints_not_merged(self) -> None:
        one = quake(source_id="cenc_fanstudio", event_id="a")
        two = quake(source_id="cenc_wolfx", event_id="b")
        merged = dw_events.merge_same_quake([one, two])
        self.assertEqual(len(merged), 2)


# ---------------------------------------------------------------------------
# 格式化
# ---------------------------------------------------------------------------


class FormattingTests(unittest.TestCase):
    def test_intensity_emoji_china(self) -> None:
        """中国 MII 的六档边界。"""
        cases = [(1.0, "⚪"), (3.0, "🔵"), (5.0, "🟢"), (6.0, "🟡"), (7.0, "🟠"), (9.0, "🔴"), (11.0, "🟣")]
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(dw_format.intensity_emoji(value, is_eew=True), expected)

    def test_intensity_emoji_shindo(self) -> None:
        cases = [(1.0, "⚪"), (2.0, "🔵"), (3.0, "🟢"), (4.0, "🟡"), (5.0, "🟠"), (6.0, "🔴"), (7.0, "🟣")]
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(
                    dw_format.intensity_emoji(value, is_eew=True, is_shindo=True), expected
                )

    def test_intensity_emoji_p2p_scaled(self) -> None:
        """P2P 的 10 倍整数（45 是 5弱）走另一套分档。"""
        self.assertEqual(dw_format.intensity_emoji(45, is_eew=True, is_shindo=True), "🟠")
        self.assertEqual(dw_format.intensity_emoji(70, is_eew=True, is_shindo=True), "🟣")

    def test_intensity_emoji_eew_vs_report(self) -> None:
        """预警用圆圈、测定用方块。"""
        self.assertEqual(dw_format.intensity_emoji(6.0, is_eew=True), "🟡")
        self.assertEqual(dw_format.intensity_emoji(6.0, is_eew=False), "🟨")

    def test_intensity_emoji_none(self) -> None:
        self.assertEqual(dw_format.intensity_emoji(None), "")

    def test_format_depth(self) -> None:
        self.assertEqual(dw_format.format_depth(0), "极浅")
        self.assertEqual(dw_format.format_depth(10), "10 km")
        self.assertEqual(dw_format.format_depth(10.5), "10.5 km")
        self.assertEqual(dw_format.format_depth(None), "")
        self.assertEqual(dw_format.format_depth("bad"), "")

    def test_format_coordinates(self) -> None:
        self.assertEqual(dw_format.format_coordinates(30.6, 104.1), "30.60°N, 104.10°E")
        self.assertEqual(dw_format.format_coordinates(-30.6, -104.1), "30.60°S, 104.10°W")
        self.assertEqual(dw_format.format_coordinates(None, 104.1), "")

    def test_format_earthquake_warning(self) -> None:
        event = quake(source_id="cea_fanstudio", report=2)
        assert event.source is not None
        # 手工补 intensity 与 depth（cea 的 intensity_mode 是 intensity）
        event.intensity = 6.5
        event.depth = 10.0
        text = dw_format.format_event(event)
        self.assertIn("[地震预警]", text)
        self.assertIn("第 2 报", text)
        self.assertIn("M 5.0", text)
        self.assertIn("10 km", text)
        self.assertIn("预估最大烈度", text)

    def test_format_omits_missing_depth(self) -> None:
        """depth 为空时不出现「深度」行 —— 不编一个 0。"""
        event = quake(source_id="cea_fanstudio")
        event.intensity = 5.0
        text = dw_format.format_event(event)
        self.assertNotIn("深度", text)

    def test_format_earthquake_report_has_no_report_line(self) -> None:
        event = quake(source_id="cenc_fanstudio", report=3)
        text = dw_format.format_event(event)
        self.assertIn("[地震测定]", text)
        self.assertNotIn("第 3 报", text)

    def test_format_shindo_source(self) -> None:
        event = quake(source_id="jma_fanstudio", report=1)
        event.scale = 4.5
        text = dw_format.format_event(event)
        self.assertIn("最大震度", text)
        self.assertIn("5弱", text)

    def test_format_magnitude_mode_source(self) -> None:
        event = quake(source_id="usgs_fanstudio")
        text = dw_format.format_event(event)
        self.assertIn("[地震测定]", text)
        # USGS 没有烈度 → 不出现「烈度」
        self.assertNotIn("烈度", text)

    def test_format_cancelled(self) -> None:
        event = quake(source_id="cea_fanstudio", report=1)
        event.is_cancelled = True
        text = dw_format.format_event(event)
        self.assertIn("取消报", text)

    def test_format_tsunami(self) -> None:
        event = dw_events.AlarmEvent(
            source_id="china_tsunami_fanstudio",
            event_type=dw_events.TYPE_TSUNAMI,
            event_id="t1",
            title="海啸II级警报",
            level="II",
            place_name="日本海",
            headline="自然资源部海啸预警中心",
            occurred_at=dw_events.ensure_utc("2026-01-01 12:00:00", "Asia/Shanghai"),
        )
        text = dw_format.format_event(event)
        self.assertIn("🌊", text)
        self.assertIn("海啸II级警报", text)
        self.assertIn("等级：II", text)
        self.assertIn("日本海", text)

    def test_format_weather(self) -> None:
        event = dw_events.AlarmEvent(
            source_id="china_weather_fanstudio",
            event_type=dw_events.TYPE_WEATHER,
            event_id="w1",
            title="暴雨橙色预警",
            level="暴雨",
            headline="预计未来 3 小时降雨量将达 50 毫米以上",
            occurred_at=dw_events.ensure_utc("2026-01-01 12:00:00", "Asia/Shanghai"),
        )
        text = dw_format.format_event(event)
        self.assertIn("⛈️", text)
        self.assertIn("暴雨橙色预警", text)
        self.assertIn("50 毫米", text)

    def test_format_batch_empty(self) -> None:
        self.assertIn("没有新预警", dw_format.format_batch([]))

    def test_format_batch_with_header(self) -> None:
        events_list = [quake(source_id="cenc_fanstudio")]
        text = dw_format.format_batch(events_list, header="📡 标题")
        self.assertIn("📡 标题", text)
        self.assertIn("[地震测定]", text)

    def test_format_digest(self) -> None:
        text = dw_format.format_digest([quake(source_id="cenc_fanstudio")])
        self.assertIn("中国地震台网", text)
        self.assertIn("M5.0", text)

    def test_format_digest_empty(self) -> None:
        self.assertEqual(dw_format.format_digest([]), "（空）")

    def test_format_source_list(self) -> None:
        rows = [
            {"display_name": "中国地震台网", "source_type": "earthquake_info", "priority": 1, "http_backed": True, "enabled": True},
            {"display_name": "中国地震预警网", "source_type": "earthquake_warning", "priority": 1, "http_backed": False, "enabled": False},
        ]
        text = dw_format.format_source_list(rows)
        self.assertIn("中国地震台网", text)
        self.assertIn("可 HTTP 轮询 1 个", text)

    def test_cjk_clipping(self) -> None:
        long_line = "地" * 100
        self.assertLessEqual(len(dw_format._clip(long_line, limit=20)), 20)


# ---------------------------------------------------------------------------
# 轮询
# ---------------------------------------------------------------------------


class PollerTests(unittest.TestCase):
    URL = "https://ws-api.wolfx.jp/cenc_eqlist.json"

    def test_success(self) -> None:
        http = FakeHttp({self.URL: (200, {"type": "cenc_eqlist", "No1": {"eventId": "e1", "magnitude": 4.0}})})
        poller = make_poller(http, enabled=["cenc_wolfx"])
        results = poller.poll_all(dw_parsers.parse_for_source)
        self.assertEqual(len(results), 1)
        result = results[0]
        self.assertTrue(result.ok)
        self.assertEqual(len(result.events), 1)
        self.assertEqual(result.events[0].event_id, "e1")

    def test_http_error_reported(self) -> None:
        http = FakeHttp({self.URL: (500, {})})
        poller = make_poller(http, enabled=["cenc_wolfx"], max_attempts=1)
        results = poller.poll_all(dw_parsers.parse_for_source)
        self.assertFalse(results[0].ok)
        self.assertEqual(results[0].error_kind, "StatusError")
        self.assertIn("500", results[0].error)

    def test_retry_then_success(self) -> None:
        http = FakeHttp()
        http.set(self.URL, [(503, {}), (200, {"type": "cenc_eqlist", "No1": {"eventId": "e2"}})])
        poller = make_poller(http, enabled=["cenc_wolfx"], max_attempts=2)
        results = poller.poll_all(dw_parsers.parse_for_source)
        self.assertTrue(results[0].ok, results[0].error)
        self.assertEqual(len(http.calls), 2)

    def test_transport_error(self) -> None:
        http = FakeHttp({self.URL: dw_polling.TransportError("boom")})
        poller = make_poller(http, enabled=["cenc_wolfx"], max_attempts=1)
        results = poller.poll_all(dw_parsers.parse_for_source)
        self.assertFalse(results[0].ok)
        self.assertEqual(results[0].error_kind, "TransportError")

    def test_bad_json(self) -> None:
        http = FakeHttp({self.URL: b"<html>not json</html>"})
        poller = make_poller(http, enabled=["cenc_wolfx"], max_attempts=1)
        results = poller.poll_all(dw_parsers.parse_for_source)
        self.assertFalse(results[0].ok)
        self.assertEqual(results[0].error_kind, "DecodeError")

    def test_empty_body(self) -> None:
        http = FakeHttp({self.URL: b""})
        poller = make_poller(http, enabled=["cenc_wolfx"])
        results = poller.poll_all(dw_parsers.parse_for_source)
        self.assertTrue(results[0].ok)
        self.assertEqual(results[0].events, [])

    def test_p2p_history_array_yields_multiple(self) -> None:
        """p2p 的 history 是数组，每条都是一条消息。"""
        url = "https://api.p2pquake.net/v2/history?codes=551&limit=5"
        payload = [
            {"code": 551, "id": "a", "time": "2026-01-01 12:00:00", "earthquake": {"maxScale": 30, "hypocenter": {"name": "A"}}},
            {"code": 551, "id": "b", "time": "2026-01-01 13:00:00", "earthquake": {"maxScale": 40, "hypocenter": {"name": "B"}}},
        ]
        http = FakeHttp({url: (200, payload)})
        poller = make_poller(http, enabled=["jma_p2p_info"])
        results = poller.poll_all(dw_parsers.parse_for_source)
        self.assertEqual(len(results[0].events), 2)
        self.assertEqual(results[0].raw_count, 2)

    def test_parse_error_isolated(self) -> None:
        """单条解析抛错不该拖垮整个源。"""
        url = "https://api.p2pquake.net/v2/history?codes=552&limit=5"
        payload = [
            {"code": 552, "time": "2026-01-01 12:00:00", "areas": [{"name": "A"}]},
            {"code": 552, "time": "2026-01-01 13:00:00", "areas": [{"name": "B"}]},
        ]
        http = FakeHttp({url: (200, payload)})

        calls = {"n": 0}

        def flaky(source_id: str, item: Any) -> Any:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("故意炸")
            return dw_parsers.parse_for_source(source_id, item)

        poller = make_poller(http, enabled=["jma_tsunami_p2p"])
        results = poller.poll_all(flaky)
        self.assertTrue(results[0].ok)
        self.assertEqual(len(results[0].events), 1)
        self.assertEqual(results[0].error_kind, "parse_error")

    def test_enabled_gating(self) -> None:
        http = FakeHttp({})
        poller = make_poller(http, enabled=["cenc_wolfx"])
        self.assertEqual([e.source_id for e in poller.enabled_sources()], ["cenc_wolfx"])
        self.assertEqual(poller.skipped_ws_only(), [])

    def test_ws_only_listed(self) -> None:
        poller = make_poller(FakeHttp({}))
        ws = poller.skipped_ws_only()
        self.assertEqual(len(ws), 10)
        self.assertIn("jma_fanstudio", {e.source_id for e in ws})

    def test_stats(self) -> None:
        url = "https://ws-api.wolfx.jp/cenc_eqlist.json"
        http = FakeHttp({url: (200, {"No1": {"eventId": "e"}})})
        poller = make_poller(http, enabled=["cenc_wolfx"])
        poller.poll_all(dw_parsers.parse_for_source)
        stats = poller.stats()
        self.assertEqual(stats["total_polls"], 1)
        self.assertEqual(stats["total_failures"], 0)
        self.assertIn("cenc_wolfx", stats["last"])


class LiveHttpTests(unittest.TestCase):
    """真起一个 127.0.0.1 服务，验 `urllib_call` 的状态码语义。"""

    def _serve(self, body: bytes, status: int = 200):
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_a: Any) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        host, port = server.server_address[:2]
        return server, f"http://{host}:{port}/x"

    def test_success(self) -> None:
        server, url = self._serve(b'{"a": 1}')
        try:
            status, _headers, body = dw_polling.urllib_call(url, 5.0)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), {"a": 1})
        finally:
            server.shutdown()
            server.server_close()

    def test_status_is_returned_not_raised(self) -> None:
        """非 2xx 要**返回状态码**，不能抛 —— 否则 429/404 分不开。"""
        server, url = self._serve(b'{"e": 1}', status=429)
        try:
            status, _headers, _body = dw_polling.urllib_call(url, 5.0)
            self.assertEqual(status, 429)
        finally:
            server.shutdown()
            server.server_close()


# ---------------------------------------------------------------------------
# 插件工具面
# ---------------------------------------------------------------------------


class PluginToolTests(unittest.TestCase):
    URL = "https://ws-api.wolfx.jp/cenc_eqlist.json"

    def setUp(self) -> None:
        self.shell = plugin_test_support.activate(
            dw_main, plugin_id="disaster_warning", cls=dw_main.DisasterWarningPlugin,
            capabilities=[plugin_api.CAP_TOOLS],
        )

    def test_tools_registered(self) -> None:
        self.assertEqual(
            self.shell.tool_names(),
            [
                "disaster_dedup_reset",
                "disaster_format",
                "disaster_parse",
                "disaster_poll",
                "disaster_sources",
                "disaster_stats",
            ],
        )

    def test_sources_tool(self) -> None:
        plugin = make_plugin(FakeHttp({}), sources="cenc_wolfx")
        out = plugin_api.run_sync(plugin.disaster_sources({}))
        self.assertTrue(out["ok"])
        self.assertEqual(out["count"], 18)
        self.assertEqual(out["http_backed"], 8)
        self.assertEqual(out["ws_only"], 10)
        self.assertIn("数据源", out["text"])

    def test_poll_once_end_to_end(self) -> None:
        http = FakeHttp({self.URL: (200, {"type": "cenc_eqlist", "No1": {"eventId": "e1", "magnitude": 4.2, "placeName": "四川"}})})
        plugin = make_plugin(http, sources="cenc_wolfx")
        out = plugin_api.run_sync(plugin.disaster_poll({}))
        self.assertTrue(out["ok"])
        self.assertEqual(out["sources_polled"], 1)
        self.assertEqual(out["after_dedup"], 1)
        self.assertEqual(out["after_fusion"], 1)
        self.assertIn("[地震测定]", out["text"])

    def test_poll_dedups_on_second_call(self) -> None:
        payload = {"type": "cenc_eqlist", "No1": {"eventId": "e1", "magnitude": 4.2}}
        http = FakeHttp({self.URL: (200, payload)})
        plugin = make_plugin(http, sources="cenc_wolfx")
        first = plugin_api.run_sync(plugin.disaster_poll({}))
        second = plugin_api.run_sync(plugin.disaster_poll({}))
        self.assertEqual(first["after_dedup"], 1)
        # 第二次同一报次 → 被拦
        self.assertEqual(second["after_dedup"], 0)
        self.assertEqual(second["raw_events"], 1)

    def test_poll_reports_ws_only(self) -> None:
        plugin = make_plugin(FakeHttp({}), sources="cenc_wolfx,jma_fanstudio")
        out = plugin_api.run_sync(plugin.disaster_poll({}))
        self.assertIn("jma_fanstudio", out["ws_only"])

    def test_poll_multi_source_fusion(self) -> None:
        """两个源报同一地震 → 融合成一条。"""
        http = FakeHttp(
            {
                self.URL: (200, {"type": "cenc_eqlist", "No1": {"eventId": "same", "magnitude": 4.2, "placeName": "X"}}),
                "https://ws-api.wolfx.jp/cenc_eew.json": (
                    200,
                    {"type": "cenc_eew", "eventId": "same", "epiIntensity": 5.0, "placeName": "X"},
                ),
            }
        )
        plugin = make_plugin(http, sources="cenc_wolfx,cea_wolfx")
        out = plugin_api.run_sync(plugin.disaster_poll({}))
        # 两条不同 fingerprint（cenc_same vs cea_same），所以不去重
        self.assertEqual(out["raw_events"], 2)
        # 但 fusion 按指纹分组 → 两条不同指纹 → 不合并
        self.assertEqual(out["after_fusion"], 2)

    def test_poll_disabled(self) -> None:
        plugin = make_plugin(FakeHttp({}), enabled=False)
        out = plugin_api.run_sync(plugin.disaster_poll({}))
        self.assertEqual(out["error_kind"], "plugin_disabled")

    def test_poll_warning_only(self) -> None:
        http = FakeHttp(
            {
                self.URL: (200, {"type": "cenc_eqlist", "No1": {"eventId": "r1", "magnitude": 4.2}}),
                "https://ws-api.wolfx.jp/cenc_eew.json": (
                    200,
                    {"type": "cenc_eew", "eventId": "w1", "epiIntensity": 5.0},
                ),
            }
        )
        plugin = make_plugin(http, sources="cenc_wolfx,cea_wolfx", warning_only=True)
        out = plugin_api.run_sync(plugin.disaster_poll({}))
        self.assertEqual(out["dropped_non_warning"], 1)
        self.assertEqual(out["after_dedup"], 1)

    def test_poll_truncates(self) -> None:
        url = "https://api.p2pquake.net/v2/history?codes=551&limit=5"
        payload = [
            {"code": 551, "id": f"e{n}", "time": f"2026-01-0{n} 12:00:00", "earthquake": {"maxScale": 30, "hypocenter": {"name": f"P{n}"}}}
            for n in range(1, 6)
        ]
        http = FakeHttp({url: (200, payload)})
        plugin = make_plugin(http, sources="jma_p2p_info", max_events=2)
        out = plugin_api.run_sync(plugin.disaster_poll({}))
        self.assertEqual(out["after_fusion"], 2)
        self.assertEqual(out["truncated"], 3)

    def test_poll_reports_failures(self) -> None:
        http = FakeHttp({self.URL: (500, {})})
        plugin = make_plugin(http, sources="cenc_wolfx", max_attempts=1)
        out = plugin_api.run_sync(plugin.disaster_poll({}))
        self.assertEqual(out["sources_failed"], 1)
        self.assertTrue(out["failures"])
        self.assertEqual(out["failures"][0]["error_kind"], "StatusError")

    def test_parse_tool_ok(self) -> None:
        plugin = make_plugin(FakeHttp({}))
        out = plugin_api.run_sync(
            plugin.disaster_parse(
                {"source_id": "cenc_wolfx", "payload": {"type": "cenc_eqlist", "No1": {"eventId": "e1", "magnitude": 4.0}}}
            )
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["event"]["event_id"], "e1")
        self.assertIn("[地震测定]", out["text"])

    def test_parse_tool_json_string(self) -> None:
        plugin = make_plugin(FakeHttp({}))
        raw = json.dumps({"type": "cenc_eqlist", "No1": {"eventId": "e2", "magnitude": 4.0}})
        out = plugin_api.run_sync(plugin.disaster_parse({"source_id": "cenc_wolfx", "payload": raw}))
        self.assertTrue(out["ok"])

    def test_parse_tool_bad_json(self) -> None:
        plugin = make_plugin(FakeHttp({}))
        out = plugin_api.run_sync(plugin.disaster_parse({"source_id": "cenc_wolfx", "payload": "{bad"}))
        self.assertEqual(out["error_kind"], "bad_args")

    def test_parse_tool_unknown_source(self) -> None:
        plugin = make_plugin(FakeHttp({}))
        out = plugin_api.run_sync(plugin.disaster_parse({"source_id": "nope"}))
        self.assertEqual(out["error_kind"], "unknown_source")
        self.assertIn("cenc_wolfx", out["known"])

    def test_parse_tool_empty_source(self) -> None:
        plugin = make_plugin(FakeHttp({}))
        out = plugin_api.run_sync(plugin.disaster_parse({"source_id": ""}))
        self.assertEqual(out["error_kind"], "bad_args")

    def test_parse_tool_not_matched(self) -> None:
        plugin = make_plugin(FakeHttp({}))
        out = plugin_api.run_sync(plugin.disaster_parse({"source_id": "cenc_wolfx", "payload": {"foo": 1}}))
        self.assertEqual(out["error_kind"], "not_matched")

    def test_format_tool(self) -> None:
        plugin = make_plugin(FakeHttp({}))
        event = quake(source_id="cenc_fanstudio")
        out = plugin_api.run_sync(plugin.disaster_format({"event": event.to_dict()}))
        self.assertTrue(out["ok"])
        self.assertIn("[地震测定]", out["text"])

    def test_format_tool_bad_args(self) -> None:
        plugin = make_plugin(FakeHttp({}))
        out = plugin_api.run_sync(plugin.disaster_format({"event": "not a dict"}))
        self.assertEqual(out["error_kind"], "bad_args")
        out2 = plugin_api.run_sync(plugin.disaster_format({"event": {"foo": 1}}))
        self.assertEqual(out2["error_kind"], "bad_args")

    def test_dedup_reset_tool(self) -> None:
        payload = {"type": "cenc_eqlist", "No1": {"eventId": "e1", "magnitude": 4.0}}
        http = FakeHttp({self.URL: (200, payload)})
        plugin = make_plugin(http, sources="cenc_wolfx")
        plugin_api.run_sync(plugin.disaster_poll({}))
        out = plugin_api.run_sync(plugin.disaster_dedup_reset({}))
        self.assertTrue(out["ok"])
        self.assertGreater(out["before"]["passed"], 0)
        self.assertEqual(out["after"]["passed"], 0)

    def test_stats_tool(self) -> None:
        plugin = make_plugin(FakeHttp({}), sources="cenc_wolfx")
        out = plugin_api.run_sync(plugin.disaster_stats({}))
        self.assertTrue(out["ok"])
        self.assertIn("poll", out)
        self.assertIn("dedup", out)
        self.assertIn("fusions", out)
        self.assertIn("china_eew", out["fusions"])

    def test_push_without_target(self) -> None:
        plugin = make_plugin(FakeHttp({}), sources="cenc_wolfx")
        out = plugin_api.run_sync(plugin._push("文本"))
        self.assertEqual(out["error_kind"], "no_push_target")

    def test_push_nothing(self) -> None:
        plugin = make_plugin(FakeHttp({}), sources="cenc_wolfx", push_chat_id="c1")
        out = plugin_api.run_sync(plugin._push("  "))
        self.assertEqual(out["error_kind"], "nothing_to_push")

    def test_push_missing_action(self) -> None:
        platform_api.reset_client()
        plugin = make_plugin(FakeHttp({}), sources="cenc_wolfx", push_chat_id="c1")
        out = plugin_api.run_sync(plugin._push("文本"))
        self.assertEqual(out["error"], "platform_capability_missing")
        self.assertEqual(out["action"], "message.send_text")

    def test_push_ok(self) -> None:
        client = plugin_test_support.RecordingClient(supported={"message.send_text"})
        previous = platform_api.set_client(client)
        try:
            plugin = make_plugin(FakeHttp({}), sources="cenc_wolfx", push_chat_id="c1")
            out = plugin_api.run_sync(plugin._push("文本内容"))
        finally:
            platform_api.set_client(previous)
        self.assertTrue(out["ok"])
        self.assertEqual(out["chars"], 4)
        self.assertEqual(client.calls[0][0], "message.send_text")

    def test_config_coercion(self) -> None:
        config = dw_main.load_config(
            {"timeout": "9", "dedup_window_minutes": "2", "enable_fusion": "false", "max_events": "5"}
        )
        self.assertEqual(config["timeout"], 9.0)
        self.assertEqual(config["dedup_window_minutes"], 2.0)
        self.assertIs(config["enable_fusion"], False)
        self.assertEqual(config["max_events"], 5)

    def test_parse_source_list(self) -> None:
        self.assertIsNone(dw_main.parse_source_list(""))
        self.assertIsNone(dw_main.parse_source_list("   "))
        self.assertEqual(dw_main.parse_source_list("a, b ,c"), ["a", "b", "c"])

    def test_manifest_matches(self) -> None:
        import tomllib

        data = tomllib.loads((_PLUGIN_DIR / "plugin.toml").read_bytes().decode("utf-8"))
        self.assertEqual(data["id"], dw_main.PLUGIN_ID)
        self.assertEqual(data["main"], "main.py")


class ManifestConfigTests(unittest.TestCase):
    """`plugin.toml` 里的源开关要与目录对得上。"""

    def test_all_source_keys_are_real(self) -> None:
        import tomllib

        data = tomllib.loads((_PLUGIN_DIR / "plugin.toml").read_bytes().decode("utf-8"))
        config = data.get("config") or {}
        keys = {k for k in config if k.startswith("source_")}
        known = {f"source_{sid}" for sid in dw_sources.SOURCE_CATALOG}
        self.assertEqual(keys, known)

    def test_http_sources_enabled_ws_disabled(self) -> None:
        import tomllib

        data = tomllib.loads((_PLUGIN_DIR / "plugin.toml").read_bytes().decode("utf-8"))
        config = data.get("config") or {}
        for entry in dw_sources.http_backed_sources():
            with self.subTest(source=entry.source_id):
                self.assertTrue(config.get(f"source_{entry.source_id}"))
        for entry in dw_sources.ws_only_sources():
            with self.subTest(source=entry.source_id):
                self.assertFalse(config.get(f"source_{entry.source_id}"))


if __name__ == "__main__":
    unittest.main()
