"""胡桃面板（移植自 `astrbot_plugin_hutao_panel` v1.3.0）。

# 原插件解决什么问题

`/胡桃` 输出一张「机器人能干什么」的功能总览卡片。内容**完全由配置手工维护**
（分组 → 条目），有三种视图：

- **分类目录**（默认）：只列分组名与条数；
- **分类详情**：`/胡桃 <分组名>`，列出该组条目；
- **完整清单**：`/胡桃 全部`，展开全部。

条目有两种写法：一行一条带说明（``/池子  查看当前投稿池``）、或间隔号分隔的
纯命令串（``/a · /b · /c``）。有说明时按显示宽度对齐成两列；没说明时按
`wrap_width` 折行。

# AstrBot 的什么机制迫使它那样实现

1. **`qq_official` 通道三条硬约束**，逼出整套降级渲染：
   - 被动回复窗口极窄（同一 `msg_id` 5 条 / 5 分钟），**只允许输出一条消息**，
     所以不能分页；
   - 出站 `Reply/At/Node` 被适配器丢弃，只能纯 `Plain`；
   - 平台开了 `use_markdown` 时连续空格会被折叠，**靠空格对齐的列会散架**。
   于是官方通道用 `命令 —— 说明` 分隔，并显式 `use_markdown(False)`。
2. **`astrbot_plugin_wakepro` 只收集 `CommandFilter.command_name`**，用
   `alias={...}` 注册的命令会被它的 `block_prefix_llm` 拦死。所以每个别名
   都是独立 `@filter.command`。
3. **`star_handlers_registry` 只有 append 没有注销**，热重载时动态注册会累积
   重复 handler（一次输入回两条）。所以「裸分组名快捷指令」必须在导入期
   静态注册。

# Jarvis 里换成什么

- **面板是纯数据 + 纯渲染，完整实现**：`PanelSection`（解析条目）、
  `parse_entries` / `render_entries` / `wrap_tokens` / `display_width` /
  `match_sections` / 三种视图的渲染函数 / `clip` / `hard_clip`。
- **配置读取**：`[config]` 里有 `sections`（TOML 的 array-of-tables），
  代码侧还有 `DEFAULT_SECTIONS` 兜底。
- **平台差异变成「渲染模式」参数**，不是 `event.get_platform_name()` 分支：
  `render_*` 系列都有 `mode="default" | "official"`。
  官方模式的输出**不依赖空格对齐**，把连续空格折叠成单个后信息零损失。
- **`_display_width` 保留**：全角记 2、半角记 1，默认视图的列对齐靠它。

# 状态

**complete** —— 面板内容解析、三种视图、分类名模糊匹配、超长裁剪、官方通道
降级渲染全部可用，不需要任何平台动作。

`requires_actions = []`：本插件只产出**文本**，谁把它发出去是调用方的事。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "hutao-panel"
VERSION = "1.3.0"

#: 零平台动作：只产出文本。
REQUIRED_ACTIONS: tuple[str, ...] = ()

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 等价于「查看面板目录」的参数。
HELP_ARGS: frozenset[str] = frozenset(
    {
        "",
        "help",
        "?",
        "？",
        "-h",
        "--help",
        "帮助",
        "面板",
        "菜单",
        "menu",
        "分类",
        "目录",
        "index",
    }
)

#: 「输出完整清单」的参数。
FULL_ARGS: frozenset[str] = frozenset({"全部", "完整", "清单", "all", "full"})

DEFAULT_TITLE = "胡桃面板"
DEFAULT_INTRO = "你好呀，这里是胡桃的功能面板。带 `/` 的命令直接发送即可使用。"
DEFAULT_FOOTER = "面板内容由管理员手工维护；输入 /胡桃 可随时再次查看。"

#: 条目分隔符（inline 布局用）。
TOKEN_SEP = "·"
CATEGORY_SEP = "·"
#: 分类名模糊匹配时最多列几个候选。
MAX_CANDIDATES = 6

# ---- 官方通道 ----

OFFICIAL_PLATFORM = "qq_official"
#: 官方通道单条消息的字符硬上限缺省值。
DEFAULT_OFFICIAL_LIMIT = 500
#: 官方通道没有对应能力、必须隐藏的命令（列首 token，不含 `/`）。
OFFICIAL_HIDDEN_TOKENS: frozenset[str] = frozenset(
    {
        # 群与内容：官方通道没有群相册 / 群文件 / 聊天记录转发的 API 面
        "解析转发",
        "解析聊天记录",
        "转发解析",
        "群相册",
        "相册",
        "相册列表",
        "上传相册",
        # 娱乐互动里的死命令：官方 bot 无 send_poke / 点赞查询
        "戳",
        "戳我",
        "贴表情",
        "谁赞了你",
        "订阅点赞",
        # 搜索查询：官方通道无消息历史检索
        "搜消息",
        "谁at我",
        "群上下文",
        "查群友记录",
    }
)
#: 官方通道总览的软目标长度。
OFFICIAL_OVERVIEW_TARGET = 420
#: 总览里每类展示几条样例命令，逐级降级。
OFFICIAL_OVERVIEW_CAPS: tuple[int, ...] = (6, 4, 3, 2, 1, 0)
#: 官方通道条目分隔符。比例字体下空格对齐必然散架。
OFFICIAL_ENTRY_SEP = " —— "

#: 默认面板内容（原插件 `_conf_schema.json` 的默认 `sections` 意图）。
DEFAULT_SECTIONS: tuple[dict[str, Any], ...] = (
    {
        "name": "娱乐互动",
        "entries": "/贴表情  给引用的消息贴表情\n/赞我  给自己或 @ 的人点赞",
    },
    {
        "name": "搜索查询",
        "entries": "/搜消息  在群历史里搜关键词\n/群上下文  看最近群聊摘要",
    },
    {
        "name": "群与内容",
        "entries": "/群相册  浏览群相册",
    },
    {
        "name": "定时转发",
        "entries": "/定时  引用消息并设定转发时间\n/定时列表  查看我的定时任务",
    },
    {
        "name": "知识库入库",
        "entries": "/入库  把一条内容投稿进知识库",
    },
)


# ---------------------------------------------------------------------------
# 显示宽度（原插件 `_display_width`）
# ---------------------------------------------------------------------------


def display_width(text: str) -> int:
    """近似屏幕宽度：全角/宽字符记 2，半角记 1。

    没用 `len()` 是因为中文一个字符占两格，用它对齐两列会错位。
    """
    width = 0
    for char in str(text or ""):
        width += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
    return width


def command_token(cmd: str) -> str:
    """取命令列的「首 token」并去掉前导 ``/``，用于隐藏判定与匹配。"""
    token = str(cmd or "").strip()
    if token.startswith("/"):
        token = token[1:]
    return token.strip()


# ---------------------------------------------------------------------------
# 分组与条目
# ---------------------------------------------------------------------------


@dataclass
class PanelSection:
    """一个面板分组。"""

    name: str
    entries: str = ""
    enabled: bool = True

    def parsed(self) -> list[tuple[str, str]]:
        return parse_entries(self.entries)

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "entries": self.entries, "enabled": self.enabled}

    @classmethod
    def from_raw(cls, raw: Any) -> "PanelSection | None":
        """从一个配置项构造。名字或条目为空、或明确禁用时返回 ``None``。"""
        if not isinstance(raw, Mapping):
            return None
        name = str(raw.get("name") or "").strip()
        entries = raw.get("entries")
        if isinstance(entries, (list, tuple)):
            entries = TOKEN_SEP.join(str(item) for item in entries)
        entries = str(entries or "").strip()
        if not name or not entries:
            return None
        if not bool(raw.get("enabled", True)):
            return None
        return cls(name=name, entries=entries, enabled=True)


def parse_sections(raw: Any) -> list[PanelSection]:
    """把配置里的 ``sections`` 解析成对象列表。坏项静默跳过（面板永不因配置崩）。"""
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[PanelSection] = []
    for item in raw:
        section = PanelSection.from_raw(item)
        if section is not None:
            out.append(section)
    return out


def parse_entries(entries: str) -> list[tuple[str, str]]:
    """把条目文本解析成 ``[(命令, 说明)]``。

    两种写法：

    - 一行一条（可带说明）：``/池子  查看当前投稿池``
    - 间隔号分隔（无说明）：``/a · /b · /c``

    判定依据是「有没有换行」—— 有换行就按行切，没有就按 ``·`` 切。
    """
    body = str(entries or "")
    raw_items = body.splitlines() if "\n" in body else body.split(TOKEN_SEP)
    out: list[tuple[str, str]] = []
    for raw in raw_items:
        line = raw.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        out.append((parts[0], parts[1].strip() if len(parts) > 1 else ""))
    return out


def wrap_tokens(
    tokens: Sequence[str], width: int, indent: str = "", sep: str = TOKEN_SEP
) -> list[str]:
    """把 token 拼成每行不超过 ``width`` 显示宽度的若干行。"""
    lines: list[str] = []
    current = ""
    for token in tokens:
        candidate = token if not current else f"{current} {sep} {token}"
        if current and display_width(indent + candidate) > width:
            lines.append(indent + current)
            current = token
        else:
            current = candidate
    if current:
        lines.append(indent + current)
    return lines


def render_entries(
    parsed: Sequence[tuple[str, str]], layout: str = "inline", width: int = 46, indent: str = "  "
) -> str:
    """渲染条目列表。

    只要有**任何**一条带说明，就强制「一行一条 + 说明列对齐」—— 说明挤在
    一行里没法读。全都没说明时才按 ``layout``（``inline`` 折行 / ``lines`` 逐条）。
    """
    if not parsed:
        return ""
    if any(desc for _, desc in parsed):
        column = max(display_width(cmd) for cmd, _ in parsed) + 2
        lines: list[str] = []
        for cmd, desc in parsed:
            pad = " " * (column - display_width(cmd))
            lines.append(f"{indent}{cmd}{pad}{desc}" if desc else f"{indent}{cmd}")
        return "\n".join(lines)
    tokens = [cmd for cmd, _ in parsed]
    if str(layout or "").lower() == "lines":
        return "\n".join(indent + token for token in tokens)
    return "\n".join(wrap_tokens(tokens, width, indent))


# ---------------------------------------------------------------------------
# 匹配与裁剪
# ---------------------------------------------------------------------------


def match_sections(
    key: str, sections: Sequence[PanelSection]
) -> tuple[list[PanelSection], str]:
    """按名字匹配分组。

    Returns:
        ``(匹配到的分组, 状态)``；状态取值 ``ok`` / ``ambiguous`` / ``none``。

    匹配顺序：精确 → 前缀（唯一才算）→ 包含（唯一才算）。多个候选算
    ``ambiguous`` 并交给调用方列出来 —— 猜一个然后答错比让用户补全更糟。
    """
    low = str(key or "").strip().lower()
    if not low:
        return [], "none"
    exact = [s for s in sections if s.name.lower() == low]
    if exact:
        return exact, "ok"
    for pool in (
        [s for s in sections if s.name.lower().startswith(low)],
        [s for s in sections if low in s.name.lower()],
    ):
        if len(pool) == 1:
            return pool, "ok"
        if len(pool) > 1:
            return pool, "ambiguous"
    return [], "none"


def rule_for(title: str, wrap_width: int) -> str:
    """标题下方的分隔线长度。"""
    return "─" * max(6, min(int(wrap_width), display_width(title) + 6))


def head_block(title: str, rule: str, intro: str, subtitle: str = "") -> str:
    """面板头部：分隔线 + 标题 + 副标题 + 分隔线 + 简介。"""
    parts = [rule, f"✦ {title} ✦"]
    if subtitle:
        parts.append(subtitle)
    parts.append(rule)
    if intro:
        parts.append(intro)
    return "\n".join(parts)


def clip(blocks: Sequence[str], footer: str, max_chars: int, note: str = "") -> str:
    """按 ``max_chars`` 裁剪：保留头部，超出部分整体丢弃，尾部提示不丢。

    ``note`` 非空表示「已截断」提示已存在，裁剪后用它替代 footer，
    避免提示本身被裁掉。
    """
    if max_chars <= 0 or len("\n\n".join(list(blocks) + [footer])) <= max_chars:
        return "\n\n".join(list(blocks) + ([footer] if footer else []))

    out: list[str] = []
    for block in blocks:
        if out and len("\n\n".join(out + [block])) > max_chars - len(note):
            break
        out.append(block)

    tail = note or footer
    if tail and (not out or out[-1] != tail):
        out.append(tail)
    return "\n\n".join(out)


def hard_clip(text: str, limit: int) -> str:
    """最后一道保险：无论如何不超过 ``limit`` 字符，且尽量不在句中砍断。"""
    body = str(text or "")
    if limit <= 0 or len(body) <= limit:
        return body
    cut = body[: max(1, limit - 1)]
    position = cut.rfind("\n")
    if position > limit // 2:
        cut = cut[:position]
    return cut.rstrip() + "…"


# ---------------------------------------------------------------------------
# 三种视图（默认通道）
# ---------------------------------------------------------------------------


@dataclass
class PanelOptions:
    """面板的渲染选项。原插件这些都在配置里。"""

    title: str = DEFAULT_TITLE
    intro: str = DEFAULT_INTRO
    footer: str = DEFAULT_FOOTER
    wrap_width: int = 46
    max_chars: int = 2500
    layout: str = "inline"
    show_counts: bool = True
    default_view: str = "category"
    #: 官方通道单条字符上限。
    official_limit: int = DEFAULT_OFFICIAL_LIMIT

    @classmethod
    def from_config(cls, config: Mapping[str, Any] | None) -> "PanelOptions":
        raw = config if isinstance(config, Mapping) else {}
        return cls(
            title=str(raw.get("panel_title") or DEFAULT_TITLE).strip() or DEFAULT_TITLE,
            intro=str(raw.get("panel_intro") or DEFAULT_INTRO).strip(),
            footer=str(raw.get("panel_footer") or DEFAULT_FOOTER).strip(),
            wrap_width=max(20, int(raw.get("wrap_width") or 46)),
            max_chars=int(raw.get("max_chars") or 2500),
            layout=str(raw.get("layout") or "inline").strip().lower(),
            show_counts=bool(raw.get("show_counts", True)),
            default_view=str(raw.get("default_view") or "category").strip().lower(),
            official_limit=max(
                200,
                min(1200, int(raw.get("qq_official_max_chars") or DEFAULT_OFFICIAL_LIMIT)),
            ),
        )


def render_category(sections: Sequence[PanelSection], options: PanelOptions) -> str:
    """分类目录（默认视图）：只列分组名与条数。"""
    labels: list[str] = []
    total = 0
    for section in sections:
        count = len(section.parsed())
        total += count
        labels.append(f"{section.name}({count})" if options.show_counts else section.name)

    head = head_block(
        options.title,
        rule_for(options.title, options.wrap_width),
        options.intro,
        f"共 {len(sections)} 个分类 · {total} 条命令",
    )
    blocks = [head, "\n".join(wrap_tokens(labels, options.wrap_width, "", CATEGORY_SEP))]
    if len(labels) > 1:
        blocks.append(
            f"输入 /胡桃 <分类名> 查看详情，例如 /胡桃 {sections[0].name}\n"
            "输入 /胡桃 全部 查看完整清单"
        )
    return clip(blocks, options.footer, options.max_chars)


def render_detail(section: PanelSection, options: PanelOptions) -> str:
    """单个分组的详情。"""
    parsed = section.parsed()
    body = render_entries(parsed, options.layout, options.wrap_width)
    head = head_block(
        options.title,
        rule_for(options.title, options.wrap_width),
        "",
        f"{section.name} · {len(parsed)} 条",
    )
    return clip([head, body], options.footer, options.max_chars)


def render_full(sections: Sequence[PanelSection], options: PanelOptions) -> str:
    """完整清单：展开所有分组。"""
    blocks = [
        head_block(
            options.title,
            rule_for(options.title, options.wrap_width),
            options.intro,
            f"完整清单 · 共 {len(sections)} 个分类",
        )
    ]

    omitted = 0
    note = ""
    for index, section in enumerate(sections):
        parsed = section.parsed()
        body = render_entries(parsed, options.layout, options.wrap_width)
        block = f"【{section.name}】\n{body}"
        if options.max_chars > 0:
            candidate = "\n\n".join(blocks + [block] + ([options.footer] if options.footer else []))
            if len(candidate) > options.max_chars:
                omitted = len(sections) - index
                break
        blocks.append(block)

    if omitted > 0:
        note = (
            f"… 已省略后 {omitted} 个分类（共 {len(sections)} 个）。"
            "可改用 /胡桃 <分类名> 逐类查看，或在配置里精简清单。"
        )
        blocks.append(note)
    return clip(blocks, options.footer, options.max_chars, note)


# ---------------------------------------------------------------------------
# 官方通道（qq_official）渲染
# ---------------------------------------------------------------------------


def _visible_official(sections: Sequence[PanelSection]) -> list[tuple[str, list[tuple[str, str]]]]:
    """官方通道可见的分组：剔掉死命令后重算条数，空组整组消失。"""
    out: list[tuple[str, list[tuple[str, str]]]] = []
    for section in sections:
        parsed = [
            (cmd, desc)
            for cmd, desc in section.parsed()
            if command_token(cmd).lower() not in OFFICIAL_HIDDEN_TOKENS
        ]
        if parsed:
            out.append((section.name, parsed))
    return out


def official_section_line(name: str, parsed: Sequence[tuple[str, str]], cap: int) -> str:
    """官方通道一行一个分类：``分类名（条数） /命令 /命令 …``。只用单空格。"""
    head = f"{name}（{len(parsed)}）"
    if cap <= 0:
        return head
    sample = [cmd for cmd, _ in parsed[:cap]]
    line = head + " " + " ".join(sample)
    if len(parsed) > cap:
        line += " …"
    return line


def render_official_overview(
    sections: Sequence[PanelSection], options: PanelOptions, *, budget: int | None = None
) -> str:
    """官方通道的分类总览：一行一分类 + 样例命令，超预算就逐级减少样例。"""
    visible = _visible_official(sections)
    if not visible:
        # 空面板与「有分组但全被隐藏」是两件事，说法必须不同 ——
        # 后者是配置问题，用户需要知道去改配置而不是「面板是空的」。
        return official_all_hidden_text() if sections else official_empty_text(options)

    total = sum(len(parsed) for _, parsed in visible)
    limit = options.official_limit
    if budget is None:
        budget = OFFICIAL_OVERVIEW_TARGET if limit <= 0 else min(limit, OFFICIAL_OVERVIEW_TARGET)
    else:
        budget = max(40, budget)

    first = visible[0][0]
    head = f"【{options.title}】{len(visible)} 个分类 · {total} 条命令"
    hints = (
        f"输入 /胡桃 <分类> 看该类详情，如 /胡桃 {first}\n"
        f"也可直接发分组名，如 /{first}"
    )
    text = head
    for cap in OFFICIAL_OVERVIEW_CAPS:
        body = "\n".join(official_section_line(name, parsed, cap) for name, parsed in visible)
        text = f"{head}\n\n{body}\n\n{hints}"
        if len(text) <= budget:
            break
    return hard_clip(text, limit)


def render_official_detail(
    name: str, sections: Sequence[PanelSection], options: PanelOptions
) -> str:
    """官方通道的单分类详情：一条一行，``命令 —— 说明``。"""
    visible = dict(_visible_official(sections))
    parsed = visible.get(name)
    if parsed is None:
        return official_dead_section_text(name)

    lines = [f"{cmd}{OFFICIAL_ENTRY_SEP}{desc}" if desc else cmd for cmd, desc in parsed]
    head = f"【{options.title} · {name}】{len(parsed)} 条命令"
    tail = "输入 /胡桃 看分类总览"
    limit = options.official_limit
    text = "\n".join([head, ""] + lines + ["", tail])
    if limit <= 0 or len(text) <= limit:
        return text

    # 塞不进一条消息时按**整行**取舍，并明说还剩多少条 —— 不分页，也不让
    # 用户以为这就是全部。
    for keep in range(len(lines) - 1, -1, -1):
        drop = f"…另有 {len(lines) - keep} 条未显示（单条上限 {limit} 字符）"
        text = "\n".join([head, ""] + lines[:keep] + ["", drop, tail])
        if len(text) <= limit:
            return text
    return hard_clip(
        f"{head}\n\n…共 {len(lines)} 条命令，超出单条上限（{limit} 字符）\n\n{tail}", limit
    )


def render_official_full(sections: Sequence[PanelSection], options: PanelOptions) -> str:
    """官方通道的完整清单。塞不进一条消息时**降级为分类总览**，绝不分页。"""
    visible = _visible_official(sections)
    if not visible:
        return official_empty_text(options)
    limit = options.official_limit
    total = sum(len(parsed) for _, parsed in visible)
    blocks: list[str] = []
    for name, parsed in visible:
        body = "\n".join(
            f"{cmd}{OFFICIAL_ENTRY_SEP}{desc}" if desc else cmd for cmd, desc in parsed
        )
        blocks.append(f"【{name}】{len(parsed)} 条\n{body}")
    text = (
        f"【{options.title} · 完整清单】{len(visible)} 个分类 · {total} 条命令\n\n"
        + "\n\n".join(blocks)
    )
    if limit <= 0 or len(text) <= limit:
        return hard_clip(text, limit)
    notice = f"完整清单 {total} 条命令超出单条上限（{limit} 字符），已改为分类总览。"
    return hard_clip(
        notice + "\n\n" + render_official_overview(sections, options, budget=limit - len(notice) - 2),
        limit,
    )


def official_empty_text(options: PanelOptions) -> str:
    return "面板还没有任何内容。请在配置里添加分组与条目。"


def official_all_hidden_text() -> str:
    return (
        "面板里的命令在 QQ 官方通道都无法使用。\n"
        "官方 bot 缺少群相册 / 消息检索 / 戳一戳等能力，请按官方通道重配面板内容。"
    )


def official_dead_section_text(name: str) -> str:
    return (
        f"「{name}」在 QQ 官方通道没有可用命令。\n"
        "该分组的命令只支持群聊平台。\n"
        "输入 /胡桃 查看当前通道可用的分类。"
    )


def official_not_found_text(arg: str) -> str:
    return f"没有找到分类「{arg}」。\n输入 /胡桃 查看当前通道可用的分类。"


# ---------------------------------------------------------------------------
# 统一入口
# ---------------------------------------------------------------------------


def render_panel(
    arg: str,
    sections: Sequence[PanelSection],
    options: PanelOptions,
    *,
    official: bool = False,
) -> str:
    """把 ``/胡桃 <参数>`` 映射成一段文本。所有分支收敛在这里。

    ``official=True`` 时走官方通道渲染（单条、无空格对齐、隐藏死命令）。
    """
    low = str(arg or "").strip().lower()

    if official:
        visible = _visible_official(sections)
        if not visible:
            return official_all_hidden_text() if sections else official_empty_text(options)
        if low in HELP_ARGS:
            if options.default_view == "full":
                return render_official_full(sections, options)
            return render_official_overview(sections, options)
        if low in FULL_ARGS:
            return render_official_full(sections, options)
        matched, status = match_sections(arg, [s for s in sections])
        visible_names = {name for name, _ in visible}
        if status == "ok" and matched[0].name in visible_names:
            return render_official_detail(matched[0].name, sections, options)
        if status == "ok" and matched:
            # 命中了一个「整组被隐藏」的分组 —— 给出明确原因，别说「没找到」。
            return official_dead_section_text(matched[0].name)
        return official_not_found_text(str(arg or "").strip())

    if not sections:
        return official_empty_text(options)
    if low in HELP_ARGS:
        return (
            render_full(sections, options)
            if options.default_view == "full"
            else render_category(sections, options)
        )
    if low in FULL_ARGS:
        return render_full(sections, options)
    matched, status = match_sections(arg, sections)
    if status == "ok":
        return render_detail(matched[0], options)
    if status == "ambiguous":
        names = "、".join(section.name for section in matched[:MAX_CANDIDATES])
        more = "…" if len(matched) > MAX_CANDIDATES else ""
        return (
            f"「{arg}」匹配到 {len(matched)} 个分类：{names}{more}\n"
            "请输入更完整的分类名。"
        )
    return f"没有找到分类「{arg}」。\n输入 /胡桃 查看全部分类。"


def strip_alignment(text: str) -> str:
    """把连续空格折叠成单个 —— 用来验证「官方通道输出不依赖空格对齐」。

    测试拿它跑一遍默认通道的输出，比较「折叠前后信息是否一致」；
    官方通道的输出折叠前后应当完全相同。
    """
    return re.sub(r"[ \t]+", " ", str(text or ""))


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


def _load_config() -> dict[str, Any]:
    import tomllib

    path = Path(__file__).resolve().parent / "plugin.toml"
    try:
        raw = path.read_bytes()
    except OSError:
        return {}
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    table = data.get("config")
    return table if isinstance(table, dict) else {}


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="胡桃面板：配置驱动的功能总览，三种视图 + 官方通道降级渲染（纯数据+渲染）",
    capabilities=[plugin_api.CAP_TOOLS],
)
class HutaoPanelPlugin:
    """胡桃面板。"""

    def __init__(self) -> None:
        config = _load_config()
        self.options = PanelOptions.from_config(config)
        sections = parse_sections(config.get("sections"))
        self.sections = sections or parse_sections(list(DEFAULT_SECTIONS))

    #: 官方通道单条字符上限（便捷属性，工具里多处要用）。
    @property
    def official_limit(self) -> int:
        return self.options.official_limit

    # -- 内部 -----------------------------------------------------------

    def _sections_from(self, args: Mapping[str, Any]) -> list[PanelSection]:
        """工具参数里给了 ``sections`` 就用它，否则用配置的。"""
        raw = args.get("sections")
        if raw is None:
            return list(self.sections)
        return parse_sections(raw)

    # -- 工具 -----------------------------------------------------------

    @tool(
        "panel_render",
        "渲染功能总览面板。参数留空或写 help 出分类目录，写分类名出该类详情，"
        "写「全部」出完整清单。用户说「你能干什么 / 有什么功能 / 看面板 / 菜单」时用。",
        {
            "type": "object",
            "properties": {
                "arg": {"type": "string", "description": "参数：留空 / 分类名 / 全部"},
                "sections": {
                    "type": "array",
                    "items": {},
                    "description": "可选：覆盖配置里的分组（[{name, entries, enabled}]）",
                },
                "platform": {"type": "string", "description": "可选：平台名，qq_official 时走降级渲染"},
            },
        },
    )
    async def panel_render(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        sections = self._sections_from(args)
        official = str(args.get("platform") or "").strip().lower() == OFFICIAL_PLATFORM
        text = render_panel(
            str(args.get("arg") or ""), sections, self.options, official=official
        )
        if official:
            text = hard_clip(text, self.official_limit)
        return {
            "ok": True,
            "text": text,
            "official": official,
            "sections": len(sections),
            "commands": sum(len(section.parsed()) for section in sections),
        }

    @tool(
        "panel_sections",
        "列出面板的分组与每组条数（结构化，不渲染成卡片）。用户问「面板分了哪几类」时用。",
        {
            "type": "object",
            "properties": {"sections": {"type": "array", "items": {}}},
        },
    )
    async def panel_sections(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        sections = self._sections_from(args)
        return {
            "ok": True,
            "count": len(sections),
            "sections": [
                {
                    "name": section.name,
                    "commands": len(section.parsed()),
                    "official_visible": len(
                        [
                            cmd
                            for cmd, _ in section.parsed()
                            if command_token(cmd).lower() not in OFFICIAL_HIDDEN_TOKENS
                        ]
                    ),
                }
                for section in sections
            ],
        }

    @tool(
        "panel_find",
        "在面板里按命令或说明找条目（模糊匹配）。用户问「怎么签到 / 有没有搜消息的命令」时用。",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "关键词"},
                "sections": {"type": "array", "items": {}},
            },
            "required": ["query"],
        },
    )
    async def panel_find(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        needle = str(args.get("query") or "").strip().lower()
        if not needle:
            return {"ok": False, "error": "query 不能为空"}
        sections = self._sections_from(args)
        hits: list[dict[str, Any]] = []
        for section in sections:
            for cmd, desc in section.parsed():
                haystack = f"{cmd} {desc}".lower()
                if needle in haystack:
                    hits.append(
                        {
                            "section": section.name,
                            "command": cmd,
                            "description": desc,
                            "official_visible": command_token(cmd).lower()
                            not in OFFICIAL_HIDDEN_TOKENS,
                        }
                    )
        return {"ok": True, "count": len(hits), "hits": hits, "query": args.get("query")}

    @tool(
        "panel_official_check",
        "检查面板在 QQ 官方通道下的可用性：哪些命令会被隐藏、总览长度是否超限。"
        "用户问「官方通道能看到哪些」时用。",
        {
            "type": "object",
            "properties": {"sections": {"type": "array", "items": {}}},
        },
    )
    async def panel_official_check(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        sections = self._sections_from(args)
        visible = _visible_official(sections)
        hidden: list[dict[str, str]] = []
        for section in sections:
            for cmd, _desc in section.parsed():
                if command_token(cmd).lower() in OFFICIAL_HIDDEN_TOKENS:
                    hidden.append({"section": section.name, "command": cmd})
        overview = render_official_overview(sections, self.options)
        return {
            "ok": True,
            "limit": self.official_limit,
            "overview_length": len(overview),
            "overview_within_limit": len(overview) <= self.official_limit,
            "visible_sections": [name for name, _ in visible],
            "hidden_commands": hidden,
            "overview": overview,
            "note": (
                "官方通道只发一条消息（被动回复窗口窄），不分页；"
                "排版用「命令 —— 说明」，不依赖空格对齐。"
            ),
        }

    @tool(
        "panel_capabilities",
        "查面板插件的能力边界（它不需要任何平台动作）。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def panel_capabilities(self, args: Mapping[str, Any] | None = None):
        return {
            "ok": True,
            "required_actions": list(REQUIRED_ACTIONS),
            "sections": len(self.sections),
            "commands": sum(len(section.parsed()) for section in self.sections),
            "official_hidden_tokens": sorted(OFFICIAL_HIDDEN_TOKENS),
            "note": (
                "纯数据 + 渲染：不调用任何平台动作，只产出文本。"
                "谁来发出去是调用方（宿主/适配器）的事。"
            ),
        }
