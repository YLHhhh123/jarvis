"""统一预警模型与身份/去重。

# 原实现的三层

`core/domain/event_models.py`（地震/海啸/气象 + `EventEnvelope`）→
`core/services/identity/event_identity.py`（身份与时间归一）→
`core/services/identity/event_deduplication_service.py`（指纹 + 报次 + 融合）。

三层之间互相依赖（identity 要读 models，dedup 要读 identity），而且
`EventEnvelope` 的字段（`identity` / `event` / `received_at` / `payload` /
`metadata`）被 30 多个模块直接摸。

# 这里压成两层

1. **数据模型**（本模块前半）：`AlarmEvent` 一个类覆盖三种灾种 ——
   地震用 `latitude`/`longitude`/`magnitude`/`depth`/`scale`/`intensity`，
   海啸用 `title`/`level`，气象用 `title`/`headline`。共用的部分
   （`event_id`/`source_id`/`event_type`/`time`/`level`）提到顶层。
   **不做继承**：三种灾种的可选字段本来就大量重叠，三个子类只会让 `isinstance`
   分支满天飞（原实现就有）。
2. **身份与去重**（本模块后半）：`fingerprint()` 逐字照抄原算法；
   `Deduplicator` 是原 `EventDeduplicationService` 的判定链，**逐条对齐**。

# 原 `EventEnvelope.identity` 的 40 行字段这里怎么处理

只保留**判定真需要**的：`event_id`、`source_id`、`event_type`、`report_num`、
`is_final`、`aliases`。删掉 `provider_family` / `source_enum` / `attributes`
这些「给日志和融合策略看的」——它们可以从 `SourceEntry` 现查，不必每个事件带一份。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping

from dw_sources import SourceEntry, SourceType, get_source_entry

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 灾种标签。与原 `identity.event_type` 的取值一致。
TYPE_EARTHQUAKE = "earthquake"
TYPE_EARTHQUAKE_WARNING = "earthquake_warning"
TYPE_TSUNAMI = "tsunami"
TYPE_WEATHER = "weather_alarm"

#: 无法判定时报的类型
TYPE_UNKNOWN = "unknown"


# ---------------------------------------------------------------------------
# 时间工具
# ---------------------------------------------------------------------------

#: 时区名 → 固定偏移（秒）。`zoneinfo` 不可用时的兜底，也是测试可预期的路径。
FIXED_OFFSETS: dict[str, int] = {
    "UTC": 0,
    "UTC+0": 0,
    "Asia/Shanghai": 8 * 3600,
    "Asia/Taipei": 8 * 3600,
    "Asia/Tokyo": 9 * 3600,
    "JST": 9 * 3600,
    "CST": 8 * 3600,
}


def timezone_of(name: str) -> timezone:
    """时区名 → `datetime.timezone`。

    先查预定义偏移，再试 `zoneinfo`（IANA 名），最后退 UTC+8。
    原 `TimeConverter._get_timezone` 同顺序。
    """
    key = (name or "UTC+8").strip()
    offset = FIXED_OFFSETS.get(key)
    if offset is not None:
        return timezone(timedelta(seconds=offset))
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(key)  # type: ignore[return-value]
    except Exception:  # noqa: BLE001 - 时区名不认识就退默认
        return timezone(timedelta(hours=8))


def parse_time(value: Any) -> datetime | None:
    """把各种时间形态解析成 datetime。原 `TimeConverter.parse_datetime`。

    支持的形态（顺序即原实现顺序）：

    1. 已是 `datetime` → 原样
    2. 数字 → 时间戳（> 300 亿按毫秒）
    3. 带 `T` 或 `Z` 的 ISO 串
    4. 九种常见的日期格式
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        # > 300 亿当作毫秒（约公元 2920 年的秒级时间戳）
        if number > 30_000_000_000:
            number /= 1000.0
        try:
            return datetime.fromtimestamp(number, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None

    if "T" in text or "Z" in text:
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            pass

    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y/%m/%d %H:%M:%S",
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y/%m/%d %H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S",
        "%Y/%m/%d %H:%M",
        "%Y-%m-%d %H:%M",
        "%Y%m%d%H%M%S",
        "%Y%m%d%H%M",
    ):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def ensure_utc(value: Any, default_tz: str = "Asia/Shanghai") -> datetime | None:
    """解析并转 UTC。**naive 时间按 `default_tz` 解释**（原 `ensure_utc_datetime`）。

    这个「补时区」的步骤很关键：FanStudio 的 `shockTime` 是北京时间的无时区
    字符串，当成 UTC 会偏 8 小时 —— 去重的时间窗口判定（默认 1 分钟）直接失效。
    """
    parsed = parse_time(value)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone_of(default_tz))
    return parsed.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# 数值工具
# ---------------------------------------------------------------------------


def safe_float(value: Any) -> float | None:
    """安全转 float。原 `utils.converters.safe_float_convert`。"""
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def safe_int(value: Any) -> int | None:
    number = safe_float(value)
    if number is None:
        return None
    try:
        return int(number)
    except (ValueError, OverflowError):
        return None


#: 罗马数字 → 数值。原 `ScaleConverter.ROMAN_TO_INT` 逐字照抄。
ROMAN_TO_INT: dict[str, int] = {
    "I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6,
    "VII": 7, "VIII": 8, "IX": 9, "X": 10, "XI": 11, "XII": 12,
}

#: P2P 震度业务值 → 标准震度。原 `ScaleConverter.convert_p2p_scale` 逐字照抄。
P2P_SCALE_MAP: dict[int, float | None] = {
    -1: None,
    0: 0.0,
    10: 1.0,
    20: 2.0,
    30: 3.0,
    40: 4.0,
    45: 4.5,   # 5弱
    46: 4.6,   # 5弱以上推定
    50: 5.0,   # 5強
    55: 5.5,   # 6弱
    60: 6.0,   # 6強
    70: 7.0,   # 7
}


def parse_jma_cwa_scale(value: Any) -> float | None:
    """解析日台震度：``5-``/``5+``/``5弱``/``5強``/``6.5``。

    原 `ScaleConverter.parse_jma_cwa_scale`：``X弱``/``X-`` → ``X-0.5``，
    ``X強``/``X+`` → ``X+0.5``，``X`` → ``X.0``。
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    import re

    match = re.search(r"(\d+)(弱|強|\+|\-)?", text)
    if match is None:
        return None
    base = int(match.group(1))
    suffix = match.group(2)
    if suffix in ("弱", "-"):
        return base - 0.5
    if suffix in ("強", "+"):
        return base + 0.5
    return float(base)


def format_jma_cwa_scale(value: Any) -> str:
    """震度 → 展示文本（``4.5`` → ``5弱``）。原 `format_jma_cwa_scale_display`。"""
    if value is None:
        return ""
    if isinstance(value, str):
        text = value.strip().replace("強", "强").replace("＋", "+").replace("－", "-")
        mapping = {
            "5-": "5弱", "5+": "5强", "6-": "6弱", "6+": "6强",
            "5弱": "5弱", "5强": "5强", "5強": "5强",
            "6弱": "6弱", "6强": "6强", "6強": "6强",
        }
        if text in mapping:
            return mapping[text]
        parsed = parse_jma_cwa_scale(text)
        if parsed is None:
            return value
        value = parsed
    if isinstance(value, int) and value in P2P_SCALE_MAP:
        if value in (45, 46):
            return "5弱"
        if value == 50:
            return "5强"
        if value == 55:
            return "6弱"
        if value == 60:
            return "6强"
        if value == 70:
            return "7"
        return str(value // 10)
    if isinstance(value, (int, float)):
        number = float(value)
        for target, label in ((4.5, "5弱"), (5.0, "5强"), (5.5, "6弱"), (6.0, "6强")):
            if abs(number - target) < 0.01:
                return label
        if abs(number - round(number)) < 0.01:
            return str(int(round(number)))
        return f"{number:.1f}".rstrip("0").rstrip(".")
    return str(value)


def convert_roman_intensity(value: Any) -> float | None:
    """罗马数字烈度 → 数值。原 `ScaleConverter.convert_roman_intensity`。"""
    if not value or not isinstance(value, str):
        return None
    key = value.strip().upper()
    if key in ROMAN_TO_INT:
        return float(ROMAN_TO_INT[key])
    return None


# ---------------------------------------------------------------------------
# 事件模型
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class AlarmEvent:
    """一条统一预警事件。

    三种灾种共用一个类：**用不到的字段留默认值**，`event_type` 说明它是什么。
    这样 `formatting` 只需按 `event_type` 分支，不用三层 `isinstance`。
    """

    source_id: str
    event_type: str
    #: 稳定事件 id（各源自己的主键；缺失时由 `fingerprint` 兜底）
    event_id: str = ""

    # -- 时间 -----------------------------------------------------------
    #: 事件发生时间（发震时刻 / 生效时刻），**带时区**
    occurred_at: datetime | None = None
    #: 发布/更新时刻
    published_at: datetime | None = None
    #: 报次（地震有，海啸/气象不用）
    report_num: int | None = None
    #: 是否最终报
    is_final: bool = False
    #: 是否取消报
    is_cancelled: bool = False

    # -- 通用描述 -------------------------------------------------------
    title: str = ""
    #: 地点 / 震中 / 影响区域
    place_name: str = ""
    #: 正文摘要（气象用 `headline`，海啸用 `detail`）
    headline: str = ""
    #: 省份 / 行政区（中国源有）
    province: str = ""

    # -- 地震 -----------------------------------------------------------
    latitude: float | None = None
    longitude: float | None = None
    magnitude: float | None = None
    depth: float | None = None
    #: 中国烈度（MII 十二级）
    intensity: float | None = None
    #: 日台震度（shindo）
    scale: float | None = None
    #: 深度单位（km），原插件固定 km
    depth_unit: str = "km"

    # -- 海啸 / 气象 -----------------------------------------------------
    level: str = ""

    # -- 元数据 ---------------------------------------------------------
    #: 情报类型（`info_type` / `issue_type`），USGS 的 automatic/reviewed 走这里
    info_type: str = ""
    #: 别名 id（同一事件的其它编号）
    aliases: tuple[str, ...] = ()
    #: 原始载荷（诊断用，**不进对外结构**）
    raw: dict[str, Any] = field(default_factory=dict)
    #: 解析时的降级说明
    notes: list[str] = field(default_factory=list)

    # -- 派生 -----------------------------------------------------------

    @property
    def source(self) -> SourceEntry | None:
        return get_source_entry(self.source_id)

    @property
    def unique_key(self) -> str:
        """原 `EventIdentity.unique_key`：``source|type|id|report``。"""
        suffix = f"|{self.report_num}" if self.report_num is not None else ""
        return f"{self.source_id}|{self.event_type}|{self.event_id}{suffix}"

    @property
    def display_time(self) -> str:
        """发生时间 → 该源本地时区的可读串。"""
        if self.occurred_at is None:
            return ""
        entry = self.source
        tz_name = entry.default_timezone if entry else "Asia/Shanghai"
        try:
            local = self.occurred_at.astimezone(timezone_of(tz_name))
        except (ValueError, OSError):
            local = self.occurred_at
        return local.strftime("%Y-%m-%d %H:%M:%S")

    def to_dict(self) -> dict[str, Any]:
        """**纯 JSON 可序列化**的对外结构。"""
        payload: dict[str, Any] = {
            "source_id": self.source_id,
            "event_type": self.event_type,
            "event_id": self.event_id,
            "unique_key": self.unique_key,
        }
        entry = self.source
        if entry is not None:
            payload["source_name"] = entry.display_name
            payload["institution"] = entry.institution_active_name or entry.display_name
        if self.occurred_at is not None:
            payload["occurred_at"] = self.occurred_at.isoformat()
            payload["occurred_at_local"] = self.display_time
        if self.published_at is not None:
            payload["published_at"] = self.published_at.isoformat()
        if self.report_num is not None:
            payload["report_num"] = self.report_num
        if self.is_final:
            payload["is_final"] = True
        if self.is_cancelled:
            payload["is_cancelled"] = True
        for key in ("title", "place_name", "headline", "province", "level", "info_type"):
            value = getattr(self, key)
            if value:
                payload[key] = value
        for key in ("latitude", "longitude", "magnitude", "depth", "intensity", "scale"):
            value = getattr(self, key)
            if value is not None:
                payload[key] = round(float(value), 4) if isinstance(value, float) else value
        if self.aliases:
            payload["aliases"] = list(self.aliases)
        if self.notes:
            payload["notes"] = list(self.notes)
        return payload


# ---------------------------------------------------------------------------
# 指纹与去重
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class DedupConfig:
    """去重参数。原 `EventDeduplicationService.__init__` 的默认值。"""

    #: 同一指纹的时间窗口（分钟）
    time_window_minutes: float = 1.0
    #: 位置网格容差（km）—— 用于「没有稳定事件 id」时的模糊聚类
    location_tolerance_km: float = 20.0
    #: 震级容差
    magnitude_tolerance: float = 0.5


def fingerprint(event: AlarmEvent, config: DedupConfig | None = None) -> str:
    """生成去重指纹。原 `generate_event_fingerprint` **逐行对齐**。

    两条路径：

    1. **有稳定事件 id** → ``"<前缀>_<event_id>"``（前缀来自 `SourceEntry`）；
    2. **没有 id** → 经纬度网格 + 震级网格 + 分钟级时间戳，形如
       ``"31.230,121.470,4.5,202601011200"``；经纬度任一为空时返回
       ``"unknown_location"``（原实现同）。

    网格化公式也照抄：``round(v * (111/tol)) / (111/tol)`` —— 用「每度 111 km」
    把公里容差折算成度，再四舍五入到网格。
    """
    cfg = config or DedupConfig()
    stable = (event.event_id or "").strip()
    entry = event.source
    if entry is not None and stable:
        prefix = entry.identity_prefix
        if prefix:
            return f"{prefix}_{stable}"
    if event.latitude is None or event.longitude is None:
        return "unknown_location"

    step = 111.0 / cfg.location_tolerance_km
    lat_grid = round(event.latitude * step) / step
    lon_grid = round(event.longitude * step) / step
    mag_value = event.magnitude if event.magnitude is not None else 0.0
    mag_grid = round(mag_value / cfg.magnitude_tolerance) * cfg.magnitude_tolerance

    tz_name = entry.default_timezone if entry else "Asia/Shanghai"
    moment = event.occurred_at
    if moment is None:
        minute_key = "unknown_time"
    else:
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone_of(tz_name))
        utc = moment.astimezone(timezone.utc).replace(second=0, microsecond=0)
        minute_key = utc.strftime("%Y%m%d%H%M")
    return f"{lat_grid:.3f},{lon_grid:.3f},{mag_grid:.1f},{minute_key}"


@dataclass(slots=True)
class _Slot:
    """某个指纹下、某个源的「上次推送状态」。"""

    timestamp: datetime
    latitude: float = 0.0
    longitude: float = 0.0
    magnitude: float = 0.0
    info_type: str = ""
    is_final: bool = False
    processed_reports: set[int] = field(default_factory=set)


class Deduplicator:
    """运行时去重。原 `EventDeduplicationService.should_push_event` 的判定链。

    判定顺序（**逐条对齐**，任何一步的差别都会导致「该推的没推」或「重复推」）：

    1. **非地震** → 直接放行（海啸/气象不走位置聚类）
    2. 算指纹；指纹命中且**同源**、且在时间窗口内：
       a. `_should_allow_update` 为真 → 记下新报次，放行
       b. 否则 → **拦下**（同源重复）
    3. 指纹命中但**不同源** → 放行（留给融合策略）
    4. 指纹没命中 → 记录，放行

    `_should_allow_update` 的三条（原实现）：

    - 新报次未处理过 → 放行
    - 当前是最终报、历史不是 → 放行
    - ``usgs_fanstudio`` 的 ``automatic`` → ``reviewed`` 状态升级 → 放行
    """

    def __init__(self, config: DedupConfig | None = None) -> None:
        self.config = config or DedupConfig()
        #: ``{fingerprint: {source_id: _Slot}}``
        self.recent: dict[str, dict[str, _Slot]] = {}
        #: 统计（`disaster_stats` 用）
        self.passed = 0
        self.blocked = 0
        self.updated = 0

    def should_push(self, event: AlarmEvent) -> tuple[bool, str]:
        """返回 ``(是否推送, 原因)``。原因串给日志与测试用。"""
        if not event.source_id or not event.event_type:
            return False, "事件缺少 source_id 或 event_type"
        entry = event.source
        if entry is not None and not entry.is_earthquake:
            self.passed += 1
            return True, "非地震事件直接放行"

        key = fingerprint(event, self.config)
        current = _event_utc(event)

        bucket = self.recent.get(key)
        if bucket is not None and event.source_id in bucket:
            slot = bucket[event.source_id]
            delta = abs((current - slot.timestamp).total_seconds()) / 60.0
            if delta <= self.config.time_window_minutes:
                if self._should_allow_update(event, slot):
                    report = _report_of(event)
                    slot.processed_reports.add(report)
                    slot.timestamp = current
                    slot.is_final = slot.is_final or event.is_final
                    slot.info_type = event.info_type or slot.info_type
                    self.updated += 1
                    return True, f"同源更新：第 {report} 报"
                self.blocked += 1
                return False, "同源重复事件，已过滤"
            # 超出窗口 → 当作新事件重新记录
            self._record(key, event, current)
            self.passed += 1
            return True, "超出时间窗口，按新事件放行"

        if bucket is not None and event.source_id not in bucket:
            self._record(key, event, current)
            self.passed += 1
            return True, "同指纹不同源，放行（留给融合策略）"

        self._record(key, event, current)
        self.passed += 1
        return True, "首次出现，放行"

    def _record(self, key: str, event: AlarmEvent, current: datetime) -> None:
        slot = _Slot(
            timestamp=current,
            latitude=event.latitude or 0.0,
            longitude=event.longitude or 0.0,
            magnitude=event.magnitude or 0.0,
            info_type=event.info_type,
            is_final=event.is_final,
            processed_reports={_report_of(event)},
        )
        self.recent.setdefault(key, {})[event.source_id] = slot

    def _should_allow_update(self, event: AlarmEvent, slot: _Slot) -> bool:
        """原 `_should_allow_update` 的三条，逐条对齐。"""
        report = _report_of(event)
        if report not in slot.processed_reports:
            return True
        if event.is_final and not slot.is_final:
            return True
        if event.source_id == "usgs_fanstudio":
            if slot.info_type.lower() == "automatic" and (event.info_type or "").lower() == "reviewed":
                return True
        return False

    # -- 维护 ------------------------------------------------------------

    def purge(self, *, older_than_minutes: float = 60.0, now: datetime | None = None) -> int:
        """清掉太旧的记录，避免长跑内存涨。返回清掉的槽位数。"""
        moment = now or datetime.now(timezone.utc)
        removed = 0
        for key in list(self.recent):
            bucket = self.recent[key]
            for source_id in list(bucket):
                slot = bucket[source_id]
                delta = abs((moment - slot.timestamp).total_seconds()) / 60.0
                if delta > older_than_minutes:
                    bucket.pop(source_id, None)
                    removed += 1
            if not bucket:
                self.recent.pop(key, None)
        return removed

    def reset(self) -> None:
        """清空状态。**连统计一起清** —— `reset` 的语义是「当没发生过」，
        只清 `recent` 而留计数器会让 `disaster_dedup_reset` 的返回值对不上。
        """
        self.recent.clear()
        self.passed = 0
        self.blocked = 0
        self.updated = 0

    def stats(self) -> dict[str, Any]:
        return {
            "fingerprints": len(self.recent),
            "slots": sum(len(bucket) for bucket in self.recent.values()),
            "passed": self.passed,
            "blocked": self.blocked,
            "updated": self.updated,
            "config": {
                "time_window_minutes": self.config.time_window_minutes,
                "location_tolerance_km": self.config.location_tolerance_km,
                "magnitude_tolerance": self.config.magnitude_tolerance,
            },
        }


def _report_of(event: AlarmEvent) -> int:
    """报次，缺失或非正数回退 1（原 `_resolve_report_num`）。"""
    value = event.report_num
    if isinstance(value, int) and value > 0:
        return value
    return 1


def _event_utc(event: AlarmEvent) -> datetime:
    """事件发生时间（UTC）。缺失时用「现在」—— 原实现直接拿 `occurred_at`
    参与减法，naive/None 都会炸；这里给一个确定值。

    用「现在」而不是「1970」是刻意的：缺失时间的消息多半是心跳/垃圾，让它落在
    当前窗口里，去重逻辑会把它当作「同源重复」拦掉，而不是每次都当新事件推送。
    """
    moment = event.occurred_at
    if moment is None:
        return datetime.now(timezone.utc)
    entry = event.source
    tz_name = entry.default_timezone if entry else "Asia/Shanghai"
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone_of(tz_name))
    return moment.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# 融合：同一地震多源合并
# ---------------------------------------------------------------------------


def merge_same_quake(events: Iterable[AlarmEvent], *, config: DedupConfig | None = None) -> list[AlarmEvent]:
    """把「同一地震的多个源」合成一条。

    **原插件没有这个函数** —— 它的融合是 `cenc_fusion_service`（11KB）在推送
    链上做的，逻辑是「主源的字段优先，次源补空」。

    这里做**最小可用版本**：按指纹分组，每组取 `fusion_role=PRIORITY` 的那条
    为主，其它源只补**主源缺失**的字段（震级/深度/烈度/地点），并把其它源的
    `source_id` 记进 `aliases`。

    为什么需要它：一次中国地震会同时出现在 `cea_fanstudio`、`cea_wolfx`、
    `cenc_fanstudio`、`cenc_wolfx` 四条通道上。不去重就是四条消息。
    """
    cfg = config or DedupConfig()
    buckets: dict[str, list[AlarmEvent]] = {}
    for event in events:
        buckets.setdefault(fingerprint(event, cfg), []).append(event)

    merged: list[AlarmEvent] = []
    for _key, group in buckets.items():
        if len(group) == 1:
            merged.append(group[0])
            continue
        # 主源：fusion_role 是 PRIMARY 的优先，其次看目录里的 priority
        def rank(item: AlarmEvent) -> tuple[int, int, str]:
            entry = item.source
            role = 1 if (entry and entry.fusion_role and entry.fusion_role.value == "primary") else 0
            priority = entry.priority if entry else 0
            return (-role, -priority, item.source_id)

        ordered = sorted(group, key=rank)
        primary = ordered[0]
        fillers = ordered[1:]
        for other in fillers:
            if primary.magnitude is None and other.magnitude is not None:
                primary.magnitude = other.magnitude
            if primary.depth is None and other.depth is not None:
                primary.depth = other.depth
            if primary.intensity is None and other.intensity is not None:
                primary.intensity = other.intensity
            if primary.scale is None and other.scale is not None:
                primary.scale = other.scale
            if not primary.place_name and other.place_name:
                primary.place_name = other.place_name
            if other.source_id not in primary.aliases:
                primary.aliases = primary.aliases + (other.source_id,)
        if fillers:
            primary.notes.append(f"已融合 {len(fillers)} 个同源：{', '.join(sorted(e.source_id for e in fillers))}")
        merged.append(primary)
    return merged


__all__ = [
    "FIXED_OFFSETS",
    "P2P_SCALE_MAP",
    "ROMAN_TO_INT",
    "TYPE_EARTHQUAKE",
    "TYPE_EARTHQUAKE_WARNING",
    "TYPE_TSUNAMI",
    "TYPE_WEATHER",
    "AlarmEvent",
    "DedupConfig",
    "Deduplicator",
    "convert_roman_intensity",
    "ensure_utc",
    "fingerprint",
    "format_jma_cwa_scale",
    "merge_same_quake",
    "parse_jma_cwa_scale",
    "parse_time",
    "safe_float",
    "safe_int",
    "timezone_of",
]
