"""输出格式化：把所有数据变成聊天里能读的文本。

# 原实现怎么做的

原插件全部走**图片渲染**（`renderer.py` 21KB + `design_system.py` 66KB +
`phi_style_renderer.py` 87KB + `svg_converter.py` 46KB，合计 220KB），
文本只是「渲染失败时的兜底」，散在 `query_commands.py` 的 6 个 `except` 分支里。

零依赖做不了图片渲染，所以这里的文本**不是兜底，是唯一输出** —— 必须写得比
原来的兜底更完整。每一段都对齐原图里展示的字段：

| 原图里有什么 | 这里给什么 |
| --- | --- |
| 头像 + 昵称 + RKS + 段位徽章 | `format_player_header` |
| 30 条成绩卡（曲绘/曲名/难度/score/acc/rating/FC） | `format_b30`（每行一条，含定数） |
| 排行榜（名次/昵称/RKS） | `format_leaderboard` |
| 单曲详情（曲师/画师/各难度定数与谱师） | `format_song` |
| 新曲速递（版本号/日期/更新内容） | `format_updates` |
| RKS 历史趋势折线 | `format_rks_history`（折线画不了，给逐条变化 + 火花线） |
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

from phi_player import ChartRecord, PlayerView
from phi_songdata import DIFFICULTIES, song_payload

#: 分隔线。比原图的描边轻，但能让人一眼看出边界。
RULE = "─" * 28
#: 单条成绩的最大宽度（避免一行爆屏）
MAX_LINE = 60


def format_score(score: Any) -> str:
    """分数千分位。原 `utils.format_score`。"""
    try:
        return f"{int(score):,}"
    except (TypeError, ValueError):
        return "0"


def format_acc(acc: Any) -> str:
    """准确率两位小数。原 `utils.format_acc`。"""
    try:
        return f"{float(acc):.2f}%"
    except (TypeError, ValueError):
        return "0.00%"


def format_rks(rks: Any) -> str:
    """RKS 四位小数。原 `utils.format_rks`。"""
    try:
        return f"{float(rks):.4f}"
    except (TypeError, ValueError):
        return "0.0000"


def format_constant(value: Any) -> str:
    """定数一位小数（Phigros 的定数是一位小数的）。"""
    try:
        return f"{float(value):.1f}"
    except (TypeError, ValueError):
        return "0.0"


def format_player_header(view: PlayerView) -> str:
    """玩家头部：昵称 / RKS / 段位 / 记录数。"""
    lines = ["🎵 Phigros 存档"]
    name = view.nickname or "(未取到昵称)"
    lines.append(f"👤 {name}")
    if view.player_id:
        lines.append(f"🆔 {view.player_id}")
    lines.append(f"📊 RKS：{format_rks(view.rks)}")
    color = view.challenge_color
    if color:
        lines.append(f"🏅 课题模式：{int(view.challenge_mode_rank)} 点（{color}）")
    elif view.challenge_mode_rank:
        lines.append(f"🏅 课题模式：{int(view.challenge_mode_rank)} 点")
    if view.records:
        lines.append(f"🎼 记录数：{len(view.records)}（b30 平均 {format_rks(view.b30_average)}）")
    if view.notes:
        lines.append("⚠️ " + "；".join(view.notes))
    return "\n".join(lines)


def format_chart(record: ChartRecord, *, index: int | None = None) -> str:
    """一条成绩。原图里的字段顺序：名次 → 曲名 → 难度 → score → acc → rating → FC。"""
    parts: list[str] = []
    if index is not None:
        parts.append(f"#{index}")
    parts.append(record.song_name)
    parts.append(f"[{record.difficulty}]")
    if record.constant:
        parts.append(format_constant(record.constant))
    if record.score:
        parts.append(format_score(record.score))
        parts.append(format_acc(record.accuracy))
    parts.append(record.rating)
    if record.full_combo:
        parts.append("FC")
    parts.append(f"rks {format_rks(record.rks)}")
    return _clip(" ".join(parts))


def format_b30(view: PlayerView, *, limit: int = 30) -> str:
    """Best N 列表。``limit`` 可小于 30（``/phi_bn 10``）。"""
    records = view.b30[: max(1, limit)]
    lines = [f"🎵 Best{limit} — {view.nickname or '玩家'}", RULE]
    if not records:
        lines.append("没有成绩记录（存档里 b30Charts 为空，或换用 /phi_save 看原始数据）")
        return "\n".join(lines)
    for index, record in enumerate(records, 1):
        lines.append(format_chart(record, index=index))
    lines.append(RULE)
    lines.append(
        f"共 {len(records)} 条 | b30 平均 {format_rks(view.b30_average)} | 玩家 RKS {format_rks(view.rks)}"
    )
    return "\n".join(lines)


def format_song(song_id: str, record: ChartRecord | None = None) -> str:
    """单曲详情。含四个难度的定数与谱师名。"""
    payload = song_payload(song_id)
    lines = [f"🎵 {payload['song']}"]
    if payload["composer"]:
        lines.append(f"🎼 曲师：{payload['composer']}")
    if payload["illustrator"]:
        lines.append(f"🎨 画师：{payload['illustrator']}")
    lines.append(f"🆔 {payload['id']}")
    constants = payload["constants"]
    charters = payload["charters"]
    if constants:
        lines.append(RULE)
        for level in DIFFICULTIES:
            if level not in constants:
                continue
            row = f"  {level}  {format_constant(constants[level])}"
            charter = charters.get(level)
            if charter:
                row += f"  谱师：{charter}"
            lines.append(_clip(row))
    else:
        lines.append("（本地定数表里没有这首曲子）")
    if record is not None:
        lines.append(RULE)
        lines.append("你的成绩：" + format_chart(record))
    return "\n".join(lines)


def format_search_results(keyword: str, rows: Sequence[Mapping[str, Any]]) -> str:
    """搜歌结果。每首两行：曲名 + 定数行。"""
    if not rows:
        return f"🔍 没有找到与 {keyword!r} 相关的曲目"
    lines = [f"🔍 搜索 {keyword!r}（{len(rows)} 条）", RULE]
    for row in rows:
        lines.append(f"📀 {row.get('song') or row.get('id')}")
        composer = row.get("composer") or ""
        if composer:
            lines.append(f"   曲师：{composer}")
        constants = row.get("constants") or {}
        if constants:
            pieces = [f"{level}:{format_constant(constants[level])}" for level in DIFFICULTIES if level in constants]
            lines.append("   定数：" + " ".join(pieces))
        lines.append(f"   ID：{row.get('id')}")
    return "\n".join(lines)


def format_rks_history(data: Mapping[str, Any], *, limit: int = 10) -> str:
    """RKS 历史。原图是折线图，这里给「逐条变化 + 火花线」。"""
    items = data.get("items") or []
    total = data.get("total") or 0
    current = data.get("currentRks") or 0
    peak = data.get("peakRks") or 0

    lines = ["📈 RKS 历史", RULE]
    lines.append(f"📊 当前：{format_rks(current)}")
    lines.append(f"🏆 最高：{format_rks(peak)}")
    lines.append(f"📝 总记录：{total}")
    if not items:
        lines.append("暂无历史记录")
        return "\n".join(lines)

    picks = list(items)[: max(1, limit)]
    spark = sparkline([_as_float(item.get("rks")) for item in picks])
    if spark:
        lines.append("")
        lines.append(f"趋势（最近 {len(picks)} 条，左旧右新）：")
        lines.append(f"  {spark}")

    lines.append("")
    lines.append("最近变化：")
    for item in picks:
        rks = _as_float(item.get("rks")) or 0.0
        jump = _as_float(item.get("rksJump")) or 0.0
        created = str(item.get("createdAt") or "")[:10]
        if jump > 0:
            delta = f"(+{jump:.4f})"
        elif jump < 0:
            delta = f"({jump:.4f})"
        else:
            delta = ""
        lines.append(_clip(f"  • {created}  {format_rks(rks)} {delta}"))
    return "\n".join(lines)


def format_leaderboard(data: Mapping[str, Any], *, limit: int = 15) -> str:
    """排行榜。原 `_render_and_send` 的文本兜底就是这段，字段名照抄。"""
    items = data.get("items") or []
    lines = ["📊 Phigros RKS 排行榜", RULE]
    if not items:
        lines.append("排行榜为空")
        return "\n".join(lines)
    for entry in list(items)[: max(1, limit)]:
        if not isinstance(entry, Mapping):
            continue
        rank = entry.get("rank") or 0
        alias = entry.get("alias") or entry.get("nickname") or "未知"
        score = _as_float(entry.get("score")) or 0.0
        lines.append(_clip(f"{rank}. {alias} — RKS {format_rks(score)}"))
    return "\n".join(lines)


def format_rank_range(data: Mapping[str, Any]) -> str:
    """名次区间查询（`/phi_rank`）。在排行榜基础上补区间信息。"""
    start = data.get("start")
    end = data.get("end")
    body = format_leaderboard(data, limit=100)
    header = f"📊 名次 {start}–{end}" if start and end else "📊 名次查询"
    return header + "\n" + body


def format_updates(rows: Iterable[Any], *, count: int = 3) -> str:
    """新曲速递。原 `_get_updates_text` 的清洗规则逐条照抄（`---`/`#`/`**` 处理）。"""
    entries = [entry for entry in rows if isinstance(entry, Mapping)]
    if not entries:
        return "🆕 没有新曲数据（接口返回空数组）"
    lines = ["🆕 Phigros 新曲速递", RULE]
    for update in entries[: max(1, count)]:
        version = update.get("version") or "未知版本"
        date = str(update.get("updateDate") or "")[:10]
        content = str(update.get("content") or "")
        lines.append(f"📦 版本 {version}（{date}）")
        shown = 0
        for raw_line in content.split("\n"):
            line = raw_line.strip()
            if not line or line.startswith("---"):
                continue
            line = line.replace("# ", "• ").replace("## ", "  ")
            line = line.replace("**", "").replace("*", "")
            if not line:
                continue
            lines.append(_clip("  " + line))
            shown += 1
            if shown >= 20:
                lines.append("  …")
                break
        lines.append("")
    return "\n".join(lines).rstrip()


def format_candidates(candidates: Sequence[Mapping[str, Any]]) -> str:
    """`/image/song` 返回候选列表时（曲名有歧义）的提示。"""
    if not candidates:
        return "❌ 没找到匹配的曲子"
    lines = ["🎵 有多个同名/近似曲目，请用准确 ID 再查：", RULE]
    for index, candidate in enumerate(list(candidates)[:10], 1):
        name = candidate.get("name") or "未知"
        cid = candidate.get("id") or ""
        lines.append(f"{index}. {name}")
        lines.append(f"   ID：{cid}")
    return "\n".join(lines)


def format_metrics(stats: Mapping[str, Any], *, extra: Mapping[str, Any] | None = None) -> str:
    """`/phi_metrics`。原插件有 16KB 的监控模块做这件事，这里给关键几项。"""
    lines = ["📈 Phigros 插件指标", RULE]
    calls = stats.get("calls") or 0
    failures = stats.get("failures") or 0
    lines.append(f"API 调用：{calls}（失败 {failures}，重试 {stats.get('retries') or 0}）")
    lines.append(f"平均耗时：{stats.get('avg_ms') or 0} ms")
    by_endpoint = stats.get("by_endpoint") or {}
    if by_endpoint:
        lines.append("按端点：")
        for name, count in by_endpoint.items():
            lines.append(f"  {name}: {count}")
    if extra:
        for key, value in extra.items():
            lines.append(f"{key}：{value}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def sparkline(values: Sequence[float | None]) -> str:
    """把数值序列画成一条火花线。全 ``None`` / 空 时返回空串。

    用 8 档方块（▁▂▃▄▅▆▇█）。所有值相同时全用中间档，而不是全用最低档 ——
    「一条水平的 RKS 曲线」应该看起来是平的，不是贴底。
    """
    numbers = [float(value) for value in values if value is not None]
    if not numbers:
        return ""
    blocks = "▁▂▃▄▅▆▇█"
    low, high = min(numbers), max(numbers)
    if high - low < 1e-9:
        return blocks[3] * len(numbers)
    out: list[str] = []
    span = high - low
    for number in numbers:
        index = int((number - low) / span * (len(blocks) - 1))
        out.append(blocks[max(0, min(len(blocks) - 1, index))])
    return "".join(out)


def _as_float(value: Any) -> float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _clip(text: str, limit: int = MAX_LINE) -> str:
    """单行截断。按**显示宽度**粗算（CJK 算 2）—— 原图的排版也按宽度算。"""
    if _display_width(text) <= limit:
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


def _is_wide(char: str) -> bool:
    """CJK / 全角字符判定（与 PIL 里 `cjk_width` 的思路一致）。"""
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


def _display_width(text: str) -> int:
    return sum(2 if _is_wide(char) else 1 for char in text)


__all__ = [
    "MAX_LINE",
    "RULE",
    "format_acc",
    "format_b30",
    "format_candidates",
    "format_chart",
    "format_constant",
    "format_leaderboard",
    "format_metrics",
    "format_player_header",
    "format_rank_range",
    "format_rks",
    "format_rks_history",
    "format_score",
    "format_search_results",
    "format_song",
    "format_updates",
    "sparkline",
]
