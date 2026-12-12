"""消息格式化：把 `AlarmEvent` 变成聊天里能读的文本。

# 原实现怎么做的

`core/message/presenters/` 下 6 个展示器（`earthquake_presenter` 37KB、
`tsunami_presenter` 11KB、`weather_presenter`、`base_presenter`、…），按
`text_presenter_key` 分派。每个展示器一个 `format_message()`，里面逐行 `append`。

`earthquake_presenter.py` 里的**三块常量逻辑**是这套东西最值钱的部分，逐条照抄：

1. **`_get_intensity_emoji`** —— 烈度/震度 → 颜色图标。**中国 MII 与日台 shindo
   用两套刻度**（10 级 vs 7 级），而且预警用圆圈、测定用方块。这套映射有 100 行。
2. **`_format_depth`** —— 深度 0 → 「极浅」，否则「N km」。
3. **`_format_coordinates`** —— 带半球标识（``31.23°N, 121.47°E``）。

# 这里的做法

一个 `format_event()` 按 `event_type` 分支（不是 `isinstance` 三层），内部复用
上面三块常量的照抄版。**每个源的特殊行**（CENC 的「第 N 报」、JMA 的震度、
USGS 的 `automatic/reviewed`）在分支里逐条对齐，不是统一模板硬套。
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, Sequence

from dw_events import (
    TYPE_EARTHQUAKE,
    TYPE_EARTHQUAKE_WARNING,
    TYPE_TSUNAMI,
    TYPE_WEATHER,
    AlarmEvent,
    format_jma_cwa_scale,
)
from dw_sources import SourceType, get_source_entry

#: 分隔线
RULE = "─" * 26
#: 单行最大显示宽度（CJK 算 2）
MAX_LINE = 56

#: 烈度颜色图标 —— **预警用圆圈**。原 `_get_intensity_emoji(is_eew=True)`。
CIRCLES = ("⚪", "🔵", "🟢", "🟡", "🟠", "🔴", "🟣")
#: 烈度颜色图标 —— **测定用方块**。原 `_get_intensity_emoji(is_eew=False)`。
SQUARES = ("⬜", "🟦", "🟩", "🟨", "🟧", "🟥", "🟪")

#: 中国 MII 烈度分档（下界 → 档位索引）。原 `_get_intensity_emoji` 的 else 分支。
CHINA_INTENSITY_STEPS: tuple[tuple[float, int], ...] = (
    (2.5, 0),
    (4.5, 1),
    (5.5, 2),
    (6.5, 3),
    (8.5, 4),
    (10.5, 5),
)
#: 日台震度分档（浮点）。原实现的 `is_shindo` 数值分支。
SHINDO_STEPS: tuple[tuple[float, int], ...] = (
    (1.5, 0),
    (2.5, 1),
    (3.5, 2),
    (4.5, 3),
    (5.5, 4),
    (6.5, 5),
)
#: 日台震度分档（P2P 的 10 倍整数）。原实现的 `>= 9` 分支。
SHINDO_P2P_STEPS: tuple[tuple[float, int], ...] = (
    (20, 0),
    (30, 1),
    (40, 2),
    (45, 3),
    (55, 4),
    (65, 5),
)

#: 机构前缀。原各展示器的 `source_name` 默认值。
INSTITUTION_DEFAULTS: dict[str, str] = {
    "china": "中国地震预警网",
    "taiwan": "台湾中央气象署",
    "japan": "日本气象厅",
    "usgs": "美国地质调查局",
    "global": "Global Quake",
}


def intensity_emoji(value: Any, *, is_eew: bool = True, is_shindo: bool = False) -> str:
    """烈度/震度 → 颜色图标。原 `_get_intensity_emoji` 的完整逻辑。

    - ``is_shindo`` 时走日台七档（兼容 P2P 的 10 倍整数与带符号字符串）；
    - 否则走中国 MII 十二级；
    - 值取不到数字时返回空串（原实现可能抛异常被 `except` 吞成空串）。
    """
    if value is None:
        return ""
    emojis = CIRCLES if is_eew else SQUARES
    text = str(value)

    number: float | None = None
    match = re.search(r"(\d+(?:\.\d+)?)", text)
    if match:
        try:
            number = float(match.group(1))
        except ValueError:
            number = None

    index = 0
    if is_shindo:
        if number is not None:
            steps = SHINDO_P2P_STEPS if number >= 9 else SHINDO_STEPS
            index = 6
            for threshold, slot in steps:
                if number < threshold:
                    index = slot
                    break
        else:
            # 字符串兜底：找 7/6/5/4/3/2，都没有就 0（原实现同）
            for digit, slot in (("7", 6), ("6", 5), ("5", 4), ("4", 3), ("3", 2), ("2", 1)):
                if digit in text:
                    index = slot
                    break
            else:
                index = 0
    else:
        if number is None:
            return ""
        index = 6
        for threshold, slot in CHINA_INTENSITY_STEPS:
            if number < threshold:
                index = slot
                break

    return emojis[max(0, min(len(emojis) - 1, index))]


def format_depth(depth: Any) -> str:
    """深度 → 文本。原 `_format_depth`：0 给「极浅」，否则「N km」。"""
    if depth is None:
        return ""
    try:
        number = float(depth)
    except (TypeError, ValueError):
        return ""
    if number == 0.0:
        return "极浅"
    # 整数深度不带小数点（10 而不是 10.0），与原展示器一致
    if number == int(number):
        return f"{int(number)} km"
    return f"{number} km"


def format_coordinates(latitude: Any, longitude: Any) -> str:
    """经纬度 → ``31.23°N, 121.47°E``。原 `_format_coordinates`。"""
    try:
        lat = float(latitude)
        lon = float(longitude)
    except (TypeError, ValueError):
        return ""
    lat_dir = "N" if lat >= 0 else "S"
    lon_dir = "E" if lon >= 0 else "W"
    return f"{abs(lat):.2f}°{lat_dir}, {abs(lon):.2f}°{lon_dir}"


def institution_of(event: AlarmEvent) -> str:
    """机构显示名。优先目录里的 `institution_active_name`，再退 `display_name`。"""
    entry = event.source
    if entry is None:
        return event.source_id
    return entry.institution_active_name or entry.display_name


def format_event(event: AlarmEvent, *, options: Mapping[str, Any] | None = None) -> str:
    """主入口：一条事件 → 一段文本。按 `event_type` 分支。"""
    opts = dict(options or {})
    if event.event_type == TYPE_WEATHER:
        return format_weather(event, options=opts)
    if event.event_type == TYPE_TSUNAMI:
        return format_tsunami(event, options=opts)
    if event.event_type == TYPE_EARTHQUAKE_WARNING:
        return format_earthquake(event, options=opts, is_warning=True)
    return format_earthquake(event, options=opts, is_warning=False)


def format_earthquake(
    event: AlarmEvent,
    *,
    options: Mapping[str, Any] | None = None,
    is_warning: bool = True,
) -> str:
    """地震（预警或测定）。

    原 `CeaEewPresenter.format_message` 的行序：

    ``🚨[地震预警] 机构`` → ``📋第 N 报(最终报)`` → ``⏰发震时间`` →
    ``📍震中 (坐标)`` → ``📊震级`` → ``🏔️深度`` → ``💥预估最大烈度 <emoji>``
    """
    opts = dict(options or {})
    entry = event.source
    intensity_mode = entry.intensity_mode if entry else "intensity"

    header = "🚨[地震预警]" if is_warning else "📊[地震测定]"
    lines = [f"{header} {institution_of(event)}"]

    # 报次（只有 warning 且报次存在时才显示，与原实现一致）
    if is_warning and event.report_num is not None:
        label = f"第 {event.report_num} 报"
        if event.is_final:
            label += "(最终报)"
        lines.append(f"📋{label}")

    if event.is_cancelled:
        lines.append("⚠️ 本条为取消报")
        return "\n".join(lines)

    if event.display_time:
        lines.append(f"⏰发震时间：{event.display_time}")

    # 震中
    if event.place_name:
        coords = format_coordinates(event.latitude, event.longitude)
        if coords:
            lines.append(_clip(f"📍震中：{event.place_name} ({coords})"))
        else:
            lines.append(_clip(f"📍震中：{event.place_name}"))
    elif event.latitude is not None and event.longitude is not None:
        lines.append(f"📍震中：{format_coordinates(event.latitude, event.longitude)}")

    if event.magnitude is not None:
        lines.append(f"📊震级：M {event.magnitude:.1f}")

    depth_text = format_depth(event.depth)
    if depth_text:
        lines.append(f"🏔️深度：{depth_text}")

    # 强度：三种制式分开显示（原展示器按 `intensity_mode` 选分支）
    if intensity_mode == "shindo":
        if event.scale is not None:
            emoji = intensity_emoji(event.scale, is_eew=is_warning, is_shindo=True)
            lines.append(f"💥最大震度：{format_jma_cwa_scale(event.scale)} {emoji}".rstrip())
    elif intensity_mode == "magnitude":
        # USGS / Global Quake：只有震级，没有烈度 —— 不编一个
        if event.intensity is not None:
            lines.append(f"💥烈度：{event.intensity:g}")
    else:
        if event.intensity is not None:
            emoji = intensity_emoji(event.intensity, is_eew=is_warning, is_shindo=False)
            label = "预估最大烈度" if is_warning else "最大烈度"
            lines.append(f"💥{label}：{event.intensity:g} {emoji}".rstrip())

    if event.info_type:
        lines.append(f"🏷️{event.info_type}")

    if event.province:
        lines.append(_clip(f"🗺️{event.province}"))

    if event.notes:
        for note in event.notes:
            lines.append(f"ℹ️ {note}")
    return "\n".join(lines)


def format_tsunami(event: AlarmEvent, *, options: Mapping[str, Any] | None = None) -> str:
    """海啸。原 `tsunami_presenter` 的行序：标题 → 等级 → 时间 → 发布机构 → 影响区域。"""
    lines = [f"🌊[海啸] {event.title or '海啸信息'}"]
    if event.level:
        lines.append(f"📋等级：{event.level}")
    if event.display_time:
        lines.append(f"⏰发布时间：{event.display_time}")
    if event.place_name:
        lines.append(_clip(f"📍{event.place_name}"))
    if event.headline:
        lines.append(_clip(f"🏛️{event.headline}"))
    if event.notes:
        for note in event.notes:
            lines.append(f"ℹ️ {note}")
    return "\n".join(lines)


def format_weather(event: AlarmEvent, *, options: Mapping[str, Any] | None = None) -> str:
    """气象。原 `weather_presenter`：标题 → 灾种码 → 生效时间 → 正文。"""
    lines = [f"⛈️[气象预警] {event.title or event.headline or '气象预警'}"]
    if event.level:
        lines.append(f"🏷️{event.level}")
    if event.display_time:
        lines.append(f"⏰生效时间：{event.display_time}")
    if event.place_name:
        lines.append(_clip(f"📍{event.place_name}"))
    body = event.headline or ""
    if body:
        for line in body.splitlines():
            stripped = line.strip()
            if stripped:
                lines.append(_clip(stripped))
    if event.notes:
        for note in event.notes:
            lines.append(f"ℹ️ {note}")
    return "\n".join(lines)


def format_batch(
    events: Iterable[AlarmEvent],
    *,
    options: Mapping[str, Any] | None = None,
    separator: str = "\n\n",
    header: str = "",
) -> str:
    """一批事件 → 一段文本。`poll_once` 的 `text` 字段用它。"""
    items = list(events)
    if not items:
        return header or "（没有新预警）"
    blocks: list[str] = []
    if header:
        blocks.append(header)
    for event in items:
        blocks.append(format_event(event, options=options))
    return separator.join(blocks)


def format_digest(events: Sequence[AlarmEvent]) -> str:
    """一行一条的紧凑摘要（列表/统计用）。"""
    if not events:
        return "（空）"
    lines: list[str] = []
    for event in events:
        mark = {
            TYPE_EARTHQUAKE_WARNING: "🚨",
            TYPE_EARTHQUAKE: "📊",
            TYPE_TSUNAMI: "🌊",
            TYPE_WEATHER: "⛈️",
        }.get(event.event_type, "•")
        pieces = [mark, institution_of(event)]
        if event.place_name:
            pieces.append(event.place_name)
        if event.magnitude is not None:
            pieces.append(f"M{event.magnitude:.1f}")
        if event.level:
            pieces.append(event.level)
        if event.display_time:
            pieces.append(event.display_time)
        lines.append(_clip(" ".join(pieces), limit=MAX_LINE))
    return "\n".join(lines)


def format_source_list(rows: Iterable[Mapping[str, Any]]) -> str:
    """数据源清单（`disaster_sources` 的文本）。"""
    items = list(rows)
    if not items:
        return "（没有登记的数据源）"
    lines = [f"📡 数据源 {len(items)} 个", RULE]
    for row in items:
        flag = "🌐" if row.get("http_backed") else "🔌"
        state = "开" if row.get("enabled") else "关"
        lines.append(
            _clip(
                f"{flag}[{state}] {row.get('display_name')} "
                f"({row.get('source_type')}) 优先级 {row.get('priority')}"
            )
        )
    lines.append(RULE)
    http_count = sum(1 for row in items if row.get("http_backed"))
    lines.append(f"可 HTTP 轮询 {http_count} 个 / 仅 WebSocket {len(items) - http_count} 个")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _is_wide(char: str) -> bool:
    code = ord(char)
    return (
        0x1100 <= code <= 0x115F
        or 0x2E80 <= code <= 0xA4CF
        or 0xAC00 <= code <= 0xD7A3
        or 0xF900 <= code <= 0xFAFF
        or 0xFE30 <= code <= 0xFE6F
        or 0xFF00 <= code <= 0xFF60
        or 0xFFE0 <= code <= 0xFFE6
    )


def display_width(text: str) -> int:
    return sum(2 if _is_wide(char) else 1 for char in text)


def _clip(text: str, limit: int = MAX_LINE) -> str:
    """按显示宽度截断（CJK 算 2）。"""
    if display_width(text) <= limit:
        return text
    out: list[str] = []
    width = 0
    for char in text:
        step = 2 if _is_wide(char) else 1
        if width + step > limit - 1:
            break
        out.append(char)
        width += step
    return "".join(out) + "…"


__all__ = [
    "CHINA_INTENSITY_STEPS",
    "CIRCLES",
    "INSTITUTION_DEFAULTS",
    "MAX_LINE",
    "RULE",
    "SHINDO_P2P_STEPS",
    "SHINDO_STEPS",
    "SQUARES",
    "display_width",
    "format_batch",
    "format_coordinates",
    "format_depth",
    "format_digest",
    "format_earthquake",
    "format_event",
    "format_source_list",
    "format_tsunami",
    "format_weather",
    "institution_of",
    "intensity_emoji",
]
