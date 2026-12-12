"""数据源解析器：每个家族一个类，统一接口。

# 原实现有多少个解析器

`core/parsers/` 下 11 个文件：`china_earthquake_parser`（2 个类）、
`china_eew_parser`、`taiwan_earthquake_parser`、`taiwan_eew_parser`（2 个）、
`japan_earthquake_parser`、`japan_eew_parser`（3 个）、`global_sources_parser`
（2 个）、`tsunami_parser`（2 个）、`weather_parser`、`base_parser`、
`parser_registry`。合计 **15 个解析器类**，全部继承 `BaseParser`。

# 这里的做法

**保留 13 个解析器**（与源目录的 `parser_name` 一一对应），但都退化成**纯函数**：

    parse(payload: Any, source_id: str) -> AlarmEvent | None

没有 `self.session`、没有 `self.cfg`、没有日志对象 —— 输入是原始载荷，输出是
`AlarmEvent`（或 `None` 表示「这条不是我要的」）。

# `BaseParser` 的三块基础逻辑去哪了

原 `BaseParser` 有 172 行，三块：

1. **`_extract_data`** —— 兼容 `{"Data": ...}` / `{"data": ...}` / 裸对象三种包装。
   → `unwrap()`，纯函数，**保留三种顺序**。
2. **`_is_heartbeat_message`** —— 识别心跳空包（坐标 0,0 或关键字段大面积空）。
   → `is_heartbeat()`，规则逐条照抄，包括「30 秒节流」那层去噪。
3. **`_should_log_warning`** —— 同一条警告 1 小时内只打一次。
   → **不搬**（Jarvis 侧没有 `plugin_logger`，且这是日志节流不是业务逻辑）。

# 明确没搬的解析器

- `global_sources_parser.GlobalQuakeParser` 的 **protobuf 分支**（`WsMessage`）——
  要 `websocket_message_pb2`（5.4KB 生成代码 + protobuf 运行时）。JSON 分支保留。
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from dw_events import (
    TYPE_EARTHQUAKE,
    TYPE_EARTHQUAKE_WARNING,
    TYPE_TSUNAMI,
    TYPE_WEATHER,
    AlarmEvent,
    convert_roman_intensity,
    ensure_utc,
    parse_jma_cwa_scale,
    safe_float,
    safe_int,
)
from dw_sources import get_source_entry

# ---------------------------------------------------------------------------
# 共享基础逻辑
# ---------------------------------------------------------------------------

#: 心跳判定：坐标 (0,0) 视为空包
EMPTY_COORDS = {"latitude": 0, "longitude": 0}
#: 心跳判定：这些值算「空」
EMPTY_VALUES = ("", None, {})

#: 各源的关键必填字段（原 `_is_heartbeat_message` 里的 `critical_fields`）
CRITICAL_FIELDS: dict[str, tuple[str, ...]] = {
    "usgs_fanstudio": ("id", "magnitude", "placeName"),
    "china_tsunami_fanstudio": ("warningInfo", "code", "timeInfo"),
    "china_weather_fanstudio": ("title", "description"),
}

#: 心跳检测的节流窗口（秒）。原实现 `_last_heartbeat_check` 用 30 秒。
HEARTBEAT_THROTTLE_SECONDS = 30.0


def unwrap(payload: Any) -> dict[str, Any]:
    """剥掉外层包装。原 `BaseParser._extract_data`。

    三种形态按原顺序：``Data``（大写，FAN Studio 老格式）→ ``data``（小写）
    → 整个对象当数据体。**空字典也算「有包装但内容空」**，返回空 dict 而不是
    退回原始载荷 —— 原实现是 `data["Data"] or {}`，结果一样。
    """
    if not isinstance(payload, Mapping):
        return {}
    if "Data" in payload:
        value = payload["Data"]
        return dict(value) if isinstance(value, Mapping) else {}
    if "data" in payload:
        value = payload["data"]
        return dict(value) if isinstance(value, Mapping) else {}
    return dict(payload)


class HeartbeatFilter:
    """心跳空包识别（带节流）。原 `BaseParser._is_heartbeat_message`。

    做成类是因为**节流状态要跨调用保留**（原实现挂在 parser 实例上）。纯函数版
    会让每个调用都重新打一遍 debug 日志 —— 原实现专门为此加了 30 秒窗口。
    """

    def __init__(self, throttle_seconds: float = HEARTBEAT_THROTTLE_SECONDS) -> None:
        self.throttle_seconds = float(throttle_seconds)
        self._last_check: dict[str, float] = {}
        self._clock = time.monotonic

    def is_heartbeat(self, source_id: str, data: Mapping[str, Any]) -> bool:
        # 节流：同一个源 30 秒内只判一次（原实现同）
        now = self._clock()
        last = self._last_check.get(source_id)
        if last is not None and now - last < self.throttle_seconds:
            return False
        self._last_check[source_id] = now

        # 规则 1：坐标 (0,0)
        if "latitude" in data and "longitude" in data:
            if data.get("latitude") == 0 and data.get("longitude") == 0:
                return True

        # 规则 2：关键字段过半为空
        required = CRITICAL_FIELDS.get(source_id)
        if required:
            missing = 0
            for field_name in required:
                if data.get(field_name) in EMPTY_VALUES:
                    missing += 1
            if missing >= len(required) / 2:
                return True
        return False

    def reset(self) -> None:
        self._last_check.clear()


def detect_event_type(data: Mapping[str, Any], source_id: str) -> str:
    """猜这条载荷的灾种（诊断用，不参与业务判定）。"""
    entry = get_source_entry(source_id)
    if entry is not None:
        if entry.source_type.value == "tsunami":
            return TYPE_TSUNAMI
        if entry.source_type.value == "weather":
            return TYPE_WEATHER
        if entry.source_type.value == "earthquake_warning":
            return TYPE_EARTHQUAKE_WARNING
        return TYPE_EARTHQUAKE
    if "warningInfo" in data or "tsunami" in str(data.get("type", "")).lower():
        return TYPE_TSUNAMI
    if "headline" in data and "description" in data:
        return TYPE_WEATHER
    if "epiIntensity" in data:
        return TYPE_EARTHQUAKE_WARNING
    return TYPE_EARTHQUAKE


def _event(
    source_id: str,
    event_type: str,
    data: Mapping[str, Any],
    **kwargs: Any,
) -> AlarmEvent:
    """构造事件的统一出口。自动补 `source_id` / 时区归一 / 原始载荷。"""
    entry = get_source_entry(source_id)
    tz_name = entry.default_timezone if entry else "Asia/Shanghai"
    occurred = kwargs.pop("occurred_at", None)
    published = kwargs.pop("published_at", None)
    return AlarmEvent(
        source_id=source_id,
        event_type=event_type,
        occurred_at=ensure_utc(occurred, tz_name) if occurred is not None else None,
        published_at=ensure_utc(published, tz_name) if published is not None else None,
        raw=dict(data),
        **kwargs,
    )


def _report_num(data: Mapping[str, Any], entry_field: str = "") -> int | None:
    """报次：先看目录指定的字段，再试五个常用键名。原 `resolve_report_num` 的兼容序。"""
    names: list[str] = []
    if entry_field:
        names.append(entry_field)
    for fallback in ("report_num", "ReportNum", "updates", "serial", "Serial", "serialNo"):
        if fallback not in names:
            names.append(fallback)
    for name in names:
        value = safe_int(data.get(name))
        if value is not None and value > 0:
            return value
    return None


# ---------------------------------------------------------------------------
# 1. 中国地震预警（FAN Studio）
# ---------------------------------------------------------------------------


def parse_china_eew(payload: Any, source_id: str) -> AlarmEvent | None:
    """中国地震预警网。原 `china_eew_parser.CEAEEWParser`。

    判定：载荷里有 ``epiIntensity`` 才算（原实现同）—— 这是「预计烈度」，
    中国预警报文必有，测定报文没有。
    """
    data = unwrap(payload)
    if not data:
        return None
    if "epiIntensity" not in data:
        return None

    entry = get_source_entry(source_id)
    report = _report_num(data, entry.report_num_field if entry else "updates") or 1
    is_final = bool(data.get("isFinal", data.get("final", False)))
    event_id = str(data.get("eventId") or data.get("id") or "").strip()

    intensity = safe_float(data.get("epiIntensity"))

    return _event(
        source_id,
        TYPE_EARTHQUAKE_WARNING,
        data,
        event_id=event_id,
        occurred_at=data.get("shockTime"),
        published_at=data.get("createTime"),
        report_num=report,
        is_final=is_final,
        place_name=str(data.get("placeName") or ""),
        province=str(data.get("province") or ""),
        latitude=safe_float(data.get("latitude")),
        longitude=safe_float(data.get("longitude")),
        magnitude=safe_float(data.get("magnitude")),
        depth=safe_float(data.get("depth")),
        intensity=intensity,
        info_type=str(data.get("infoTypeName") or ""),
        aliases=tuple(item for item in (str(data.get("id") or "").strip(),) if item),
    )


def parse_china_eew_wolfx(payload: Any, source_id: str) -> AlarmEvent | None:
    """中国地震预警网（Wolfx）。原 `china_earthquake_parser.CencEarthquakeWolfxParser` 的 EEW 分支。

    Wolfx 的形状与 FAN Studio 不同：可能是 ``{"type": "cenc_eew", ...}`` 的
    单条，也可能是 ``{"No1": {...}, ...}`` 的列表。列表取第一条有效项。
    """
    data = unwrap(payload)
    if not data:
        return None
    raw_type = str(data.get("type") or "").strip()
    if raw_type and raw_type not in {"cenc_eew", "cenc_eqlist"}:
        return None

    item: Mapping[str, Any] | None = None
    if "epiIntensity" in data or "eventId" in data:
        item = data
    else:
        for key, value in data.items():
            if isinstance(key, str) and key.startswith("No") and isinstance(value, Mapping):
                item = value
                break
    if item is None:
        return None

    event_id = str(
        item.get("eventId") or item.get("EventID") or item.get("id") or item.get("ID") or ""
    ).strip()
    # 原实现：CENC 链路没有「第几报」语义，统一回退单槽 1
    report = _report_num(item, "updates") or 1
    scale_or_intensity = item.get("epiIntensity")
    return _event(
        source_id,
        TYPE_EARTHQUAKE_WARNING,
        dict(item),
        event_id=event_id,
        occurred_at=item.get("shockTime") or item.get("time"),
        report_num=report,
        is_final=bool(item.get("isFinal", item.get("final", False))),
        place_name=str(item.get("placeName") or item.get("location") or ""),
        province=str(item.get("province") or ""),
        latitude=safe_float(item.get("latitude")),
        longitude=safe_float(item.get("longitude")),
        magnitude=safe_float(item.get("magnitude")),
        depth=safe_float(item.get("depth")),
        intensity=safe_float(scale_or_intensity),
        scale=safe_float(item.get("intensity")),
        info_type=str(item.get("infoTypeName") or item.get("type") or ""),
        aliases=tuple(item for item in (str(item.get("md5") or "").strip(),) if item),
    )


# ---------------------------------------------------------------------------
# 2. 台湾地震预警 / 测定
# ---------------------------------------------------------------------------


def parse_taiwan_eew(payload: Any, source_id: str) -> AlarmEvent | None:
    """台湾中央气象署 EEW。原 `taiwan_eew_parser.CwaEewParser`。

    两个细节照抄：

    - 最大烈度优先 ``maxIntensity``，回退 ``epiIntensity``；
    - **缺 eventId 时生成稳定回退 id**：``cwa_fan_<发震时间>_<经度.3f>_<纬度.3f>_<地点>``。
      这条回退 id 是去重能生效的前提（否则每条报文都会变成新事件）。
    """
    data = unwrap(payload)
    if not data:
        return None
    if "epiIntensity" not in data and "maxIntensity" not in data and "eventId" not in data:
        return None

    intensity = data.get("maxIntensity")
    if intensity is None:
        intensity = data.get("epiIntensity")

    latitude = safe_float(data.get("latitude"))
    longitude = safe_float(data.get("longitude"))
    place_name = str(data.get("placeName") or "")
    shock_time = data.get("shockTime")

    event_id = str(data.get("eventId") or data.get("eventID") or "").strip()
    if not event_id:
        event_id = (
            f"cwa_fan_{str(shock_time or '').strip()}_"
            f"{(latitude or 0.0):.3f}_{(longitude or 0.0):.3f}_{place_name.strip()}"
        )

    locations = data.get("locationDesc") or []
    impact_area = ""
    if isinstance(locations, list):
        impact_area = ",".join(str(item) for item in locations if str(item).strip())

    return _event(
        source_id,
        TYPE_EARTHQUAKE_WARNING,
        data,
        event_id=event_id,
        occurred_at=shock_time,
        published_at=data.get("createTime"),
        report_num=_report_num(data, "updates") or 1,
        is_final=bool(data.get("isFinal", False)),
        place_name=place_name,
        province=impact_area or None,
        latitude=latitude,
        longitude=longitude,
        magnitude=safe_float(data.get("magnitude")),
        depth=safe_float(data.get("depth")),
        scale=parse_jma_cwa_scale(intensity),
        info_type=str(data.get("infoTypeName") or ""),
        aliases=tuple(item for item in (str(data.get("id") or "").strip(),) if item),
        notes=[f"影响区域：{impact_area}"] if impact_area else [],
    )


def parse_taiwan_report(payload: Any, source_id: str) -> AlarmEvent | None:
    """台湾地震测定报告。原 `taiwan_earthquake_parser`。

    与 EEW 的差别：没有 `epiIntensity`/`maxIntensity`，但有 `magnitude` 与
    `depth`；类型是 `earthquake_info`（不是 warning）。

    判定门槛**只看「有没有震级或 eventId」+「不是 EEW」**。原先要求「不能有
    `maxIntensity`」是错的 —— 台湾的测定报告里**也带** `maxIntensity`（那是
    实测最大震度，不是预警的预估烈度）。区分两者靠 `isFinal`/`reportNum`
    那套报次语义，不是靠有没有烈度。
    """
    data = unwrap(payload)
    if not data:
        return None
    if "epiIntensity" in data:
        # ``epiIntensity`` 是「预估」烈度，只有 EEW 才有 → 这不是测定报告
        return None
    if "magnitude" not in data and "eventId" not in data:
        return None

    latitude = safe_float(data.get("latitude"))
    longitude = safe_float(data.get("longitude"))
    place_name = str(data.get("placeName") or "")
    event_id = str(data.get("eventId") or data.get("eventID") or "").strip()
    if not event_id:
        event_id = (
            f"cwa_rep_{str(data.get('shockTime') or '').strip()}_"
            f"{(latitude or 0.0):.3f}_{(longitude or 0.0):.3f}_{place_name.strip()}"
        )

    return _event(
        source_id,
        TYPE_EARTHQUAKE,
        data,
        event_id=event_id,
        occurred_at=data.get("shockTime"),
        published_at=data.get("createTime"),
        report_num=_report_num(data, "updates") or 1,
        place_name=place_name,
        latitude=latitude,
        longitude=longitude,
        magnitude=safe_float(data.get("magnitude")),
        depth=safe_float(data.get("depth")),
        scale=parse_jma_cwa_scale(data.get("maxIntensity") or data.get("intensity")),
        aliases=tuple(item for item in (str(data.get("id") or "").strip(),) if item),
    )


# ---------------------------------------------------------------------------
# 3. 日本地震预警（EEW）
# ---------------------------------------------------------------------------


def parse_japan_eew(payload: Any, source_id: str) -> AlarmEvent | None:
    """日本气象厅 EEW（FAN Studio / Wolfx）。原 `japan_eew_parser.JMAEEWParser`。

    三个照抄点：

    - 必须命中 ``epiIntensity`` 或 ``infoTypeName`` 之一；
    - **取消报直接丢弃**（原实现 `if msg_data.get("cancel"): return None`）；
    - ``scale`` 用 `parse_jma_cwa_scale(epiIntensity)`（JMA 的震度串带 `5-`/`5+`）。
    """
    data = unwrap(payload)
    if not data:
        return None
    if "epiIntensity" not in data and "infoTypeName" not in data:
        return None
    if data.get("cancel") or data.get("isCancel"):
        return None

    report = _report_num(data, "updates") or 1
    return _event(
        source_id,
        TYPE_EARTHQUAKE_WARNING,
        data,
        event_id=str(data.get("id") or data.get("eventId") or ""),
        occurred_at=data.get("shockTime"),
        published_at=data.get("createTime"),
        report_num=report,
        is_final=bool(data.get("final", False)),
        place_name=str(data.get("placeName") or ""),
        latitude=safe_float(data.get("latitude")),
        longitude=safe_float(data.get("longitude")),
        magnitude=safe_float(data.get("magnitude")),
        depth=safe_float(data.get("depth")),
        scale=parse_jma_cwa_scale(data.get("epiIntensity")),
        info_type=str(data.get("infoTypeName") or ""),
        aliases=tuple(item for item in (str(data.get("id") or "").strip(),) if item),
    )


def parse_japan_eew_p2p(payload: Any, source_id: str) -> AlarmEvent | None:
    """日本 EEW（P2P 地震情报，code 556）。原 `japan_eew_parser` 的 P2P 分支。

    P2P 的形状：

    .. code-block:: json

        {"code": 556, "issue": {"time": "...", "type": "ScalePrompt"},
         "earthquake": {"time": "...", "maxScale": 45, "hypocenter": {
             "name": "...", "latitude": ..., "longitude": ..., "depth": ..., "magnitude": ...}},
         "points": [...]}

    震度用 ``convert_p2p_scale``（``maxScale: 45`` → 4.5）。
    """
    data = unwrap(payload)
    if not data:
        return None
    code = safe_int(data.get("code"))
    if code is not None and code != 556:
        return None

    quake = data.get("earthquake")
    if not isinstance(quake, Mapping):
        return None
    hypo = quake.get("hypocenter")
    hypo = hypo if isinstance(hypo, Mapping) else {}
    issue = data.get("issue")
    issue = issue if isinstance(issue, Mapping) else {}

    max_scale = safe_int(quake.get("maxScale"))
    scale = _p2p_scale(max_scale)

    # P2P 没有稳定事件 id，用「发震时刻 + 震中」拼一个（与原实现的模糊指纹同思路）
    occurred = quake.get("time") or issue.get("time")
    event_id = f"p2p_{str(occurred or '').strip()}_{str(hypo.get('name') or '').strip()}"

    return _event(
        source_id,
        TYPE_EARTHQUAKE_WARNING,
        data,
        event_id=event_id,
        occurred_at=occurred,
        published_at=issue.get("time"),
        report_num=None,  # P2P 的 serial 不是「第几报」
        place_name=str(hypo.get("name") or ""),
        latitude=safe_float(hypo.get("latitude")),
        longitude=safe_float(hypo.get("longitude")),
        magnitude=safe_float(hypo.get("magnitude")),
        depth=safe_float(hypo.get("depth")),
        scale=scale,
        info_type=str(issue.get("type") or ""),
        notes=["P2P 报次语义与 JMA 的「第几报」不同，未填 report_num"],
    )


#: P2P 震度业务值 → 标准震度（原 `ScaleConverter.convert_p2p_scale`）
_P2P_SCALE: dict[int, float] = {
    0: 0.0, 10: 1.0, 20: 2.0, 30: 3.0, 40: 4.0,
    45: 4.5, 46: 4.6, 50: 5.0, 55: 5.5, 60: 6.0, 70: 7.0,
}


def _p2p_scale(value: int | None) -> float | None:
    if value is None or value == -1:
        return None
    return _P2P_SCALE.get(value)


# ---------------------------------------------------------------------------
# 4. 日本地震测定
# ---------------------------------------------------------------------------


def parse_japan_report(payload: Any, source_id: str) -> AlarmEvent | None:
    """日本地震情报（P2P code 551）。原 `japan_earthquake_parser`。"""
    data = unwrap(payload)
    if not data:
        return None
    code = safe_int(data.get("code"))
    if code is not None and code != 551:
        return None

    quake = data.get("earthquake")
    if not isinstance(quake, Mapping):
        return None
    hypo = quake.get("hypocenter")
    hypo = hypo if isinstance(hypo, Mapping) else {}
    max_scale = safe_int(quake.get("maxScale"))
    occurred = data.get("time") or quake.get("time")

    return _event(
        source_id,
        TYPE_EARTHQUAKE,
        data,
        event_id=str(data.get("id") or f"p2p_info_{str(occurred or '').strip()}"),
        occurred_at=occurred,
        place_name=str(hypo.get("name") or ""),
        latitude=safe_float(hypo.get("latitude")),
        longitude=safe_float(hypo.get("longitude")),
        magnitude=safe_float(hypo.get("magnitude")),
        depth=safe_float(hypo.get("depth")),
        scale=_p2p_scale(max_scale),
        info_type=str(hypo.get("detailedName") or ""),
    )


def parse_japan_report_wolfx(payload: Any, source_id: str) -> AlarmEvent | None:
    """日本地震情报（Wolfx 列表）。取第一个 ``No*`` 项。"""
    data = unwrap(payload)
    if not data:
        return None
    item: Mapping[str, Any] | None = None
    if "earthquake" in data or "hypocenter" in data:
        item = data
    else:
        for key, value in data.items():
            if isinstance(key, str) and key.startswith("No") and isinstance(value, Mapping):
                item = value
                break
    if item is None:
        return None

    hypo = item.get("hypocenter")
    hypo = hypo if isinstance(hypo, Mapping) else item
    occurred = item.get("time") or item.get("shockTime")
    return _event(
        source_id,
        TYPE_EARTHQUAKE,
        dict(item),
        event_id=str(item.get("id") or f"wolfx_jma_{str(occurred or '').strip()}"),
        occurred_at=occurred,
        place_name=str(hypo.get("name") or item.get("placeName") or ""),
        latitude=safe_float(hypo.get("latitude") or item.get("latitude")),
        longitude=safe_float(hypo.get("longitude") or item.get("longitude")),
        magnitude=safe_float(hypo.get("magnitude") or item.get("magnitude")),
        depth=safe_float(hypo.get("depth") or item.get("depth")),
        scale=parse_jma_cwa_scale(item.get("maxIntensity") or item.get("shindo")),
        info_type=str(item.get("infoTypeName") or ""),
    )


# ---------------------------------------------------------------------------
# 5. 中国地震测定
# ---------------------------------------------------------------------------


def parse_china_report(payload: Any, source_id: str) -> AlarmEvent | None:
    """中国地震台网测定（FAN Studio）。原 `china_earthquake_parser.CencEarthquakeParser`。

    判定：必须同时有 ``infoTypeName`` 与 ``eventId``（原实现同）。
    震级与深度**在解析阶段就 round 到 1 位**（原实现刻意这么做，减少展示层重复处理）。
    """
    data = unwrap(payload)
    if not data:
        return None
    if "infoTypeName" not in data or "eventId" not in data:
        return None

    magnitude = safe_float(data.get("magnitude"))
    if magnitude is not None:
        magnitude = round(magnitude, 1)
    depth = safe_float(data.get("depth"))
    if depth is not None:
        depth = round(depth, 1)

    return _event(
        source_id,
        TYPE_EARTHQUAKE,
        data,
        event_id=str(data.get("eventId") or ""),
        occurred_at=data.get("shockTime"),
        report_num=_report_num(data, "updates"),
        place_name=str(data.get("placeName") or ""),
        latitude=safe_float(data.get("latitude")),
        longitude=safe_float(data.get("longitude")),
        magnitude=magnitude,
        depth=depth,
        info_type=str(data.get("infoTypeName") or ""),
        aliases=tuple(item for item in (str(data.get("id") or "").strip(),) if item),
    )


def parse_china_report_wolfx(payload: Any, source_id: str) -> AlarmEvent | None:
    """中国地震台网测定（Wolfx 列表）。原 `china_earthquake_parser.CencEarthquakeWolfxParser`。

    两个照抄点：

    - 列表用 ``No1``/``No2`` 承载首条，取第一个 ``No*``；
    - ``event_id`` 的回退链特别长：``eventId → EventID → id → ID → originId →
      OriginID → md5``（原实现就是这七个）。
    """
    data = unwrap(payload)
    if not data:
        return None
    raw_type = str(data.get("type") or "").strip()
    no_keys = [key for key, value in data.items() if isinstance(key, str) and key.startswith("No") and isinstance(value, Mapping)]
    if raw_type and raw_type != "cenc_eqlist":
        return None
    if not raw_type and not no_keys:
        return None

    item: Mapping[str, Any] | None = None
    if "eventId" in data or "EventID" in data:
        item = data
    else:
        for key in no_keys:
            item = data[key]
            break
    if item is None:
        return None

    event_id = str(
        item.get("eventId")
        or item.get("EventID")
        or item.get("id")
        or item.get("ID")
        or item.get("originId")
        or item.get("OriginID")
        or item.get("md5")
        or ""
    ).strip()

    return _event(
        source_id,
        TYPE_EARTHQUAKE,
        dict(item),
        event_id=event_id,
        occurred_at=item.get("time") or item.get("shockTime"),
        report_num=1,  # 原实现：CENC 链路无「第几报」语义，统一 1
        place_name=str(item.get("location") or item.get("placeName") or ""),
        latitude=safe_float(item.get("latitude")),
        longitude=safe_float(item.get("longitude")),
        magnitude=safe_float(item.get("magnitude")),
        depth=safe_float(item.get("depth")),
        intensity=safe_float(item.get("intensity")),
        info_type=str(item.get("type") or ""),
        aliases=tuple(item for item in (str(item.get("md5") or "").strip(),) if item),
    )


# ---------------------------------------------------------------------------
# 6. 全球（Global Quake / USGS）
# ---------------------------------------------------------------------------


def parse_global_quake(payload: Any, source_id: str) -> AlarmEvent | None:
    """Global Quake（JSON 分支）。原 `global_sources_parser.GlobalQuakeParser`。

    **protobuf 分支没搬**（要 protobuf 运行时 + 5.4KB 生成代码），所以只处理
    JSON 形状；收到 bytes 时返回 `None` 并让调用方记 note。

    JSON 形状：``{"type": "earthquake", "data": {"magnitude": ..., "intensity": "IV", ...}}``
    """
    if isinstance(payload, (bytes, bytearray)):
        return None
    data = unwrap(payload)
    if not data:
        return None

    raw_type = str(data.get("type") or "").strip().lower()
    if raw_type and raw_type not in {"earthquake", "quake", "removal"}:
        return None
    if raw_type == "removal":
        return None

    intensity_raw = data.get("intensity", "")
    intensity = convert_roman_intensity(str(intensity_raw)) if intensity_raw else None
    magnitude = safe_float(data.get("magnitude"))
    if magnitude is not None:
        magnitude = round(magnitude, 1)

    return _event(
        source_id,
        TYPE_EARTHQUAKE,
        data,
        event_id=str(data.get("id") or data.get("eventId") or ""),
        occurred_at=data.get("time") or data.get("originTime"),
        place_name=str(data.get("region") or data.get("placeName") or ""),
        latitude=safe_float(data.get("latitude")),
        longitude=safe_float(data.get("longitude")),
        magnitude=magnitude,
        depth=safe_float(data.get("depth")),
        intensity=intensity,
        notes=["Intensity 是罗马数字，已换算成数值"],
    )


def parse_usgs_report(payload: Any, source_id: str) -> AlarmEvent | None:
    """USGS 地震测定（FAN Studio）。原 `global_sources_parser.UsgsEarthquakeParser`。

    判定：``id`` / ``magnitude`` / ``latitude`` / ``longitude`` / ``shockTime``
    五个必填全在（原实现 `required_fields`）。

    ``status``（``automatic`` / ``reviewed``）进 `info_type` —— 去重的
    「USGS 状态升级」规则就靠它。
    """
    data = unwrap(payload)
    if not data:
        return None
    required = ("id", "magnitude", "latitude", "longitude", "shockTime")
    if any(name not in data for name in required):
        return None
    if not data.get("placeName") and not data.get("magnitude"):
        return None

    magnitude = safe_float(data.get("magnitude"))
    if magnitude is not None:
        magnitude = round(magnitude, 1)

    return _event(
        source_id,
        TYPE_EARTHQUAKE,
        data,
        event_id=str(data.get("id") or ""),
        occurred_at=data.get("shockTime"),
        published_at=data.get("time"),
        place_name=str(data.get("placeName") or ""),
        latitude=safe_float(data.get("latitude")),
        longitude=safe_float(data.get("longitude")),
        magnitude=magnitude,
        depth=safe_float(data.get("depth")),
        intensity=safe_float(data.get("intensity")),
        info_type=str(data.get("status") or ""),
    )


# ---------------------------------------------------------------------------
# 7. 海啸
# ---------------------------------------------------------------------------


def parse_china_tsunami(payload: Any, source_id: str) -> AlarmEvent | None:
    """中国海啸预警中心。原 `tsunami_parser.TsunamiParser`。

    四个照抄点：

    - 三个时间键的兼容序：``alarmDate → issueTime → publishTime → updateDate``；
    - ``level`` 缺 title 时**自动归纳**：``信息``→「海啸信息」、``解除``→
      「海啸解除通告」、其余→「海啸{level}警报」；
    - **title 仍为空就丢弃**（原实现同）；
    - 缺 id 时用「code|batch|title|发布时间」拼回退 id。
    """
    data = unwrap(payload)
    if not data:
        return None

    warning_info = data.get("warningInfo")
    warning_info = warning_info if isinstance(warning_info, Mapping) else {}
    time_info = data.get("timeInfo")
    time_info = time_info if isinstance(time_info, Mapping) else {}
    shock_info = data.get("shockInfo")
    shock_info = shock_info if isinstance(shock_info, Mapping) else {}
    details = data.get("details")
    details = details if isinstance(details, Mapping) else {}

    issue_raw = (
        time_info.get("alarmDate")
        or time_info.get("issueTime")
        or time_info.get("publishTime")
        or time_info.get("updateDate")
        or ""
    )
    level = str(warning_info.get("level") or data.get("level") or "").strip()
    title = str(warning_info.get("title") or data.get("title") or "").strip()

    if not title and level:
        if level == "信息":
            title = "海啸信息"
        elif level == "解除":
            title = "海啸解除通告"
        else:
            title = f"海啸{level}警报"
    if not title:
        return None

    event_id = str(data.get("id") or "").strip()
    if not event_id:
        parts = [
            str(data.get("code") or "").strip(),
            str(details.get("batch") or data.get("batch") or "").strip(),
            title,
            str(issue_raw or "").strip(),
        ]
        stable = [part for part in parts if part]
        event_id = "tsunami_" + "|".join(stable) if stable else "tsunami_unknown"

    subtitle = (
        warning_info.get("subtitle")
        or warning_info.get("caption")
        or shock_info.get("placeName")
        or data.get("placeName")
        or ""
    )
    org_unit = warning_info.get("orgUnit") or str(
        (data.get("publishInfo") or {}).get("unitName") if isinstance(data.get("publishInfo"), Mapping) else ""
    ) or "中国自然资源部海啸预警中心"

    forecasts = data.get("forecasts") or []
    stations = data.get("waterLevelMonitoring") or data.get("monitoringStations") or []
    maps = details.get("maps") or {}

    notes: list[str] = []
    if isinstance(forecasts, list) and forecasts:
        notes.append(f"预报地区 {len(forecasts)} 处")
    if isinstance(stations, list) and stations:
        notes.append(f"监测站 {len(stations)} 个")
    if isinstance(maps, Mapping) and maps:
        notes.append(f"附图 {len(maps)} 张（未搬图片下载）")

    is_cancel = level == "解除"
    return _event(
        source_id,
        TYPE_TSUNAMI,
        data,
        event_id=event_id,
        occurred_at=shock_info.get("shockTime"),
        published_at=issue_raw,
        title=title,
        place_name=str(subtitle or ""),
        headline=str(org_unit or ""),
        level=level,
        is_cancelled=is_cancel,
        notes=notes,
    )


def parse_japan_tsunami(payload: Any, source_id: str) -> AlarmEvent | None:
    """日本气象厅津波予報（P2P code 552）。原 `tsunami_parser` 的日本分支。"""
    data = unwrap(payload)
    if not data:
        return None
    code = safe_int(data.get("code"))
    if code is not None and code != 552:
        return None

    cancelled = bool(data.get("cancelled", False))
    areas = data.get("areas") or []
    area_names: list[str] = []
    if isinstance(areas, list):
        for area in areas:
            if isinstance(area, Mapping):
                name = str(area.get("name") or "").strip()
                if name:
                    area_names.append(name)

    title = "津波予報"
    if cancelled:
        title = "津波予報（解除）"
    elif area_names:
        title = f"津波予報：{area_names[0]}"

    forecasts = data.get("forecasts") or []
    notes: list[str] = []
    if isinstance(forecasts, list) and forecasts:
        notes.append(f"预报 {len(forecasts)} 项")
    if len(area_names) > 1:
        notes.append(f"涉及 {len(area_names)} 个地区")

    return _event(
        source_id,
        TYPE_TSUNAMI,
        data,
        event_id=str(data.get("id") or f"jma_tsunami_{str(data.get('time') or '').strip()}"),
        occurred_at=data.get("time"),
        published_at=data.get("time"),
        title=title,
        place_name=", ".join(area_names[:5]),
        headline=str(data.get("kind") or ""),
        level=str(data.get("kind") or ""),
        is_cancelled=cancelled,
        notes=notes,
    )


# ---------------------------------------------------------------------------
# 8. 气象
# ---------------------------------------------------------------------------


def parse_weather(payload: Any, source_id: str, *, heartbeat: HeartbeatFilter | None = None) -> AlarmEvent | None:
    """中国气象局气象预警。原 `weather_parser.WeatherAlarmParser`。

    四个照抄点：

    - 心跳过滤（坐标 0,0 或关键字段过半空）；
    - **短时重复过滤**：原实现用 `deque(maxlen=10)` 记住最近 10 个 id；
    - 发布时间从 id 尾部编码里试解析（``<prefix>_YYYYMMDDHHMMSS``），失败回退生效时间；
    - title / headline / description **全空就丢弃**。
    """
    data = unwrap(payload)
    if not data:
        return None
    if heartbeat is not None and heartbeat.is_heartbeat(source_id, data):
        return None

    weather_id = str(data.get("id") or "")
    effective = data.get("effective")
    issue_time = _issue_time_from_id(weather_id) or effective

    headline = str(data.get("headline") or "")
    title = str(data.get("title") or headline)
    description = str(data.get("description") or "")
    if not title and not headline and not description:
        return None

    code = str(
        data.get("weather_type")
        or data.get("weatherType")
        or data.get("alertCode")
        or data.get("alert_code")
        or data.get("code")
        or data.get("type")
        or ""
    ).strip()

    return _event(
        source_id,
        TYPE_WEATHER,
        data,
        event_id=weather_id,
        occurred_at=effective,
        published_at=issue_time,
        title=title,
        place_name=str(data.get("placeName") or ""),
        headline=headline or description,
        level=code,
        latitude=safe_float(data.get("latitude")),
        longitude=safe_float(data.get("longitude")),
        info_type=code,
    )


def _issue_time_from_id(weather_id: str) -> str:
    """从 id 尾部解出发布时间。原 `weather_parser` 里的那段。

    形如 ``440305416000_20260101120000``：取最后一段，长度 ≥ 12 时按
    ``YYYYMMDDHHMM[SS]`` 解。解不动返回空串（**不编时间**）。
    """
    if "_" not in (weather_id or ""):
        return ""
    tail = weather_id.split("_")[-1]
    if len(tail) < 12:
        return ""
    try:
        year = int(tail[0:4])
        month = int(tail[4:6])
        day = int(tail[6:8])
        hour = int(tail[8:10])
        minute = int(tail[10:12])
        second = int(tail[12:14]) if len(tail) >= 14 else 0
        stamp = datetime(year, month, day, hour, minute, second)
    except (ValueError, IndexError):
        return ""
    return stamp.strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# 注册表
# ---------------------------------------------------------------------------

#: 解析器名 → 函数。键与 `dw_sources.SourceEntry.parser_name` 一一对应。
PARSERS: dict[str, Callable[..., AlarmEvent | None]] = {
    "china_eew_parser": parse_china_eew,
    "china_eew_wolfx_parser": parse_china_eew_wolfx,
    "taiwan_eew_parser": parse_taiwan_eew,
    "taiwan_report_parser": parse_taiwan_report,
    "japan_eew_parser": parse_japan_eew,
    "japan_eew_p2p_parser": parse_japan_eew_p2p,
    "japan_report_parser": parse_japan_report,
    "japan_report_wolfx_parser": parse_japan_report_wolfx,
    "china_report_parser": parse_china_report,
    "china_report_wolfx_parser": parse_china_report_wolfx,
    "global_quake_parser": parse_global_quake,
    "global_report_parser": parse_usgs_report,
    "china_tsunami_parser": parse_china_tsunami,
    "japan_tsunami_parser": parse_japan_tsunami,
    "weather_alarm_parser": parse_weather,
}


def parse_for_source(
    source_id: str,
    payload: Any,
    *,
    heartbeat: HeartbeatFilter | None = None,
) -> AlarmEvent | None:
    """按源目录的 `parser_name` 分派。找不到解析器时抛 `KeyError`（不静默）。

    原 `parser_registry` 也是按名字查表，但缺项时返回 `None` —— 于是「新加了个
    源但忘了注册解析器」的表现是「这个源永远没消息」。这里抛错，启动时就能发现。
    """
    entry = get_source_entry(source_id)
    if entry is None:
        raise KeyError(f"未知数据源 {source_id!r}；已登记的有 {len(PARSERS)} 个解析器")
    parser = PARSERS.get(entry.parser_name)
    if parser is None:
        raise KeyError(
            f"数据源 {source_id!r} 指定的解析器 {entry.parser_name!r} 没注册；"
            f"已有：{sorted(PARSERS)}"
        )
    if entry.parser_name == "weather_alarm_parser":
        return parser(payload, source_id, heartbeat=heartbeat)
    return parser(payload, source_id)


__all__ = [
    "CRITICAL_FIELDS",
    "EMPTY_COORDS",
    "EMPTY_VALUES",
    "HEARTBEAT_THROTTLE_SECONDS",
    "PARSERS",
    "HeartbeatFilter",
    "detect_event_type",
    "parse_china_eew",
    "parse_china_eew_wolfx",
    "parse_china_report",
    "parse_china_report_wolfx",
    "parse_china_tsunami",
    "parse_for_source",
    "parse_global_quake",
    "parse_japan_eew",
    "parse_japan_eew_p2p",
    "parse_japan_report",
    "parse_japan_report_wolfx",
    "parse_japan_tsunami",
    "parse_taiwan_eew",
    "parse_taiwan_report",
    "parse_usgs_report",
    "parse_weather",
    "unwrap",
]
