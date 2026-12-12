"""更新公告（移植自 `astrbot_plugin_update_notice` v1.1.0）。

# 原插件解决什么问题

管理员把一条更新公告发到**一批已绑定**的群里。流程被设计成「先预览、再确认」：

```
/发公告                       → 列可发群
/发公告 <群> <标题> [#版本] | 项1 | 项2
                             → 出预览（发往哪些群 + 正文），不发送
/发公告项 <内容>              → 给待发公告追加更新项
/发公告选 1,3,5               → 先勾选群
/发公告确认 / /发公告取消
/发公告历史 [条数]
/发公告绑定 / /发公告解绑
```

# AstrBot 的什么机制迫使它那样实现

1. **`\\s+` 会被内核压成单个空格**（`core/star/filter/command.py` 里
   `re.sub(r"\\s+", " ", ...)`），所以**换行进不来**，更新项只能用行内分隔符
   `|` / `｜` / `;` / `；` 分隔。这条约束直接决定了 `_parse_notice` 的形状。
2. **群选择要在一行里表达**，「群号」「列表序号」「全选」「当前」混用，
   多个用逗号分隔 —— 于是 `_match_group` 有个四级优先顺序。
3. **权限走 `builtin_commands_extension.tier_api` 的四级超管**，缺该插件时
   降级成 `is_admin()`。
4. **配置里的预置群不写进 `groups.json`** —— 这样从配置删掉预置群能真正移除，
   不会被历史文件「钉住」。这是很细的一条，但删不掉群会很难受。

# Jarvis 里换成什么

- **公告解析、渲染、群选择、预览、历史全部是纯逻辑，完整实现**：
  `parse_notice` / `render_notice` / `parse_selector` / `match_group` /
  `resolve_targets` / `Group` / `NoticeHistory` / `render_preview` /
  `render_group_list` / `render_history`。
- **待发状态是对象**：`PendingNotice`（TTL、草稿、追加更新项、重渲染）。
- **发布走 `message.send_text`**：逐群发送、逐群容错、间隔可配。
- **权限判定收敛成 `resolve_tier()`**：宿主若有分级能力就走分级，否则退回
  `is_admin`。

# 状态

**partial** —— 解析、渲染、选群、预览、历史、去重全部可用；**真正发布需要
平台动作** `message.send_text`。宿主默认客户端不支持它，所以发不出去时如实
抛 `PlatformCapabilityMissing`，不假装发过。

`host.list_personas` 之类都不需要；只需一个发文本的能力。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

import platform_api
import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "update-notice"
VERSION = "1.1.0"

REQUIRED_ACTIONS: tuple[str, ...] = ("message.send_text",)

MISSING_ACTIONS: tuple[str, ...] = (
    "qq.get_group_info",   # 绑定群时取群名（拿不到就退化成群号）
)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 权限等级名。
TIER_NAMES = {0: "普通成员", 1: "普通超管", 2: "中级超管", 3: "最高超管"}

#: 群选择里的分隔符。
_SEP_RE = re.compile(r"[,，;；\s]+")
#: 标题里的版本号标记：``#v1.2`` / ``＃1.2.0``。
_VERSION_RE = re.compile(r"[#＃]\s*([0-9A-Za-z][0-9A-Za-z.\-+]*)")
#: 更新项前缀（``- `` / ``1. `` / ``(1)`` 等）。
_ITEM_PREFIX_RE = re.compile(r"^\s*(?:[-*•·]|\d+[.、)]|[（(]\d+[)）])\s*")
#: 更新项分隔符。**不能用换行** —— 内核会把换行压成空格。
_ITEM_SPLIT_RE = re.compile(r"[|｜;；]")
#: 「全选」的说法。
_ALL_WORDS = frozenset({"全选", "全部", "all", "*"})
#: 「当前群」的说法。
_CURRENT_WORDS = frozenset({"当前", "本群", "here", "this"})

USAGE = (
    "用法：\n"
    "  /发公告                        查看可发公告的群列表\n"
    "  /发公告 <群> <标题> [#版本]      发布公告（先出预览，再确认发出）\n"
    "  /发公告项 <更新项>[ | <更新项>]  给待发公告追加更新项\n"
    "  /发公告选 <序号/群号>            先勾选群，再发 /发公告 <标题>\n"
    "  /发公告确认 / /发公告取消        确认或放弃待发公告\n"
    "  /发公告历史 [条数]              查看发布历史\n"
    "  /发公告绑定（群内执行）          把当前群加入可发范围\n"
    "  /发公告解绑 <序号/群号>         从可发范围移除\n"
    "⚠️ 更新项请用 `|` 分隔（同一行），例如：/发公告 114514 面板改版 #v1.2 | 新增目录 | 补说明"
)

DEFAULT_NOTICE_RULE = "━━━━━━━━━━"
DEFAULT_ITEM_PREFIX = "  · "


# ---------------------------------------------------------------------------
# 群
# ---------------------------------------------------------------------------


@dataclass
class Group:
    """一个可发公告的群。"""

    umo: str
    name: str = ""
    group_id: str = ""
    platform: str = ""
    enabled: bool = True
    note: str = ""
    added_at: str = ""

    @property
    def label(self) -> str:
        return self.name or self.group_id or self.umo

    def to_dict(self) -> dict[str, Any]:
        return {
            "umo": self.umo,
            "name": self.name,
            "group_id": self.group_id,
            "platform": self.platform,
            "enabled": self.enabled,
            "note": self.note,
            "added_at": self.added_at,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "Group | None":
        if not isinstance(raw, Mapping):
            return None
        umo = str(raw.get("umo") or "").strip()
        if not umo:
            return None
        return cls(
            umo=umo,
            name=str(raw.get("name") or "").strip(),
            group_id=str(raw.get("group_id") or "").strip(),
            platform=str(raw.get("platform") or "").strip(),
            enabled=bool(raw.get("enabled", True)),
            note=str(raw.get("note") or "").strip(),
            added_at=str(raw.get("added_at") or "").strip(),
        )


def match_group(token: str, groups: Sequence[Group], *, current_umo: str = "", current_group_id: str = "") -> Group | None:
    """群选择解析。优先顺序：**群号 → 列表序号 → 群名 → 「当前」**。

    「当前」放最后是有意的：如果有个群的群号恰好是数字，它比「当前」更精确。
    （`_CURRENT_WORDS` 里都是非数字词，所以实际不会冲突，但顺序仍然按原实现保留。）
    """
    value = str(token or "").strip()
    low = value.lower()

    if low in _CURRENT_WORDS:
        for group in groups:
            if current_umo and group.umo == current_umo:
                return group
        for group in groups:
            if current_group_id and group.group_id == current_group_id:
                return group
        return None

    for group in groups:
        if group.group_id and group.group_id == value:
            return group

    if value.isdigit():
        index = int(value)
        if 1 <= index <= len(groups):
            return groups[index - 1]

    return next((g for g in groups if g.label == value or g.name == value), None)


def resolve_targets(
    selector: str,
    groups: Sequence[Group],
    *,
    limit: int = 20,
    current_umo: str = "",
    current_group_id: str = "",
) -> tuple[list[Group], str]:
    """把选择串解析成目标群列表。

    Returns:
        ``(目标群, 错误文案)``。错误文案非空时目标群为空。

    一个 token 不认识就整体失败 —— 原实现如此，理由充分：静默跳过会让用户
    以为发到了全部，其实漏了几个。
    """
    live = [group for group in groups if group.enabled]
    if not live:
        return [], "还没有任何可发公告的群，请先在目标群执行绑定。"

    text = str(selector or "").strip()
    if text.lower() in _ALL_WORDS:
        targets = list(live)
    else:
        tokens = [token for token in _SEP_RE.split(text) if token]
        if not tokens:
            return [], "请指定目标群（群号 / 序号 / 全选 / 当前）。"
        targets = []
        for token in tokens:
            group = match_group(
                token, live, current_umo=current_umo, current_group_id=current_group_id
            )
            if group is None:
                return [], (
                    f"未识别的目标「{token}」。\n可用序号 1-{len(live)}，或直接写群号。\n"
                    + render_group_list(live)
                )
            if not any(item.umo == group.umo for item in targets):
                targets.append(group)

    if len(targets) > max(1, int(limit)):
        return [], f"一次最多发 {max(1, int(limit))} 个群，当前选了 {len(targets)} 个。"
    return targets, ""


# ---------------------------------------------------------------------------
# 公告解析与渲染
# ---------------------------------------------------------------------------


def strip_item_prefix(text: str) -> str:
    """去掉更新项的行内前缀（``- `` / ``1. `` / ``(1)`` 等）。"""
    return _ITEM_PREFIX_RE.sub("", str(text or "")).strip()


def split_items(raw: str) -> list[str]:
    """按 ``|`` / ``｜`` / ``;`` / ``；`` 切更新项，去前缀、去空。"""
    return [item for item in (strip_item_prefix(part) for part in _ITEM_SPLIT_RE.split(str(raw or ""))) if item]


def parse_notice(raw: str) -> dict[str, Any] | str:
    """把 `/发公告` 的参数解析成公告体。

    成功返回 ``{"selector", "title", "version", "items"}``；失败返回错误文案。

    语法（换行会被内核压掉，只能单行）::

        <群> <标题> [#版本] | 更新项1 | 更新项2
    """
    text = str(raw or "").replace("\r\n", "\n").strip()
    if not text:
        return "缺少标题。用法见 /发公告"

    head, *rest_lines = text.split("\n")
    segments = [segment.strip() for segment in _ITEM_SPLIT_RE.split(head) if segment.strip()]
    if not segments:
        return "缺少标题。用法见 /发公告"

    head_parts = segments[0].split(None, 1)
    body: dict[str, Any] = {
        "selector": head_parts[0],
        "title": "",
        "version": "",
        "items": [strip_item_prefix(segment) for segment in segments[1:]],
    }

    if len(head_parts) > 1 and head_parts[1].strip():
        title_part = head_parts[1].strip()
        matched = _VERSION_RE.search(title_part)
        if matched:
            body["version"] = matched.group(1).lstrip("vV")
            title_part = (title_part[: matched.start()] + title_part[matched.end():]).strip(
                " 　-—·"
            )
        body["title"] = title_part

    for line in rest_lines:
        if line.strip():
            body["items"].append(strip_item_prefix(line))

    body["items"] = [item for item in body["items"] if item]
    if not body["title"] and not body["items"]:
        return "缺少标题。用法见 /发公告"
    return body


def render_notice(
    *,
    title: str = "",
    version: str = "",
    items: Sequence[str] = (),
    author: str = "",
    rule: str = DEFAULT_NOTICE_RULE,
    numbered: bool = True,
    item_prefix: str = DEFAULT_ITEM_PREFIX,
    footer: str = "",
    now: float | None = None,
) -> str:
    """把公告体渲染成统一排版。"""
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(now if now is not None else time.time()))
    rule_text = str(rule or DEFAULT_NOTICE_RULE).strip() or DEFAULT_NOTICE_RULE
    ver = f"  v{version}" if version else ""

    out = [rule_text, f"📢 更新公告{ver}", rule_text]
    if title:
        out.append(title)
        out.append("")
    if items:
        out.append("更新内容：")
        if numbered:
            out.extend(f"  {index}. {item}" for index, item in enumerate(items, 1))
        else:
            prefix = str(item_prefix if item_prefix else DEFAULT_ITEM_PREFIX)
            out.extend(f"{prefix}{item}" for item in items)
        out.append("")
    out.append(f"—— {author or '管理员'} · {stamp}")
    if footer:
        out.append(str(footer))
    return "\n".join(out)


def render_group_list(groups: Sequence[Group]) -> str:
    """`/发公告` 不带参数的输出。"""
    live = [group for group in groups if group.enabled]
    if not live:
        return (
            "还没有任何可发公告的群。\n"
            "请在目标群里执行 /发公告绑定，把该群加入可发范围。"
        )
    lines = [f"可发公告的群（{len(live)} 个）："]
    for index, group in enumerate(live, 1):
        note = f"  〔{group.note}〕" if group.note else ""
        lines.append(f"  {index}. {group.label}（{group.group_id or '未知'}）{note}")
    lines.append("")
    lines.append("发布：/发公告 <群> <标题> [#版本]，更新项用 | 分隔")
    lines.append("勾选：/发公告选 1,3,5 之后 /发公告 <标题> 即可")
    return "\n".join(lines)


def render_preview(
    *,
    target_count: int,
    names: str,
    text: str,
    ttl_seconds: int,
) -> str:
    """待发布预览。**这是二次确认的核心**：用户看到发往哪些群才敢确认。"""
    return (
        f"📋 待发布公告（{target_count} 个群）\n"
        f"发往：{names}\n"
        f"有效期：{max(1, int(ttl_seconds)) // 60} 分钟\n"
        f"────────────\n{text}\n"
        f"────────────\n"
        f"确认发送：/发公告确认　　追加更新项：/发公告项 <内容>　　放弃：/发公告取消"
    )


def render_history(records: Sequence[Mapping[str, Any]], *, count: int = 5) -> str:
    """发布历史。"""
    if not records:
        return "还没有发布过公告。"
    items = list(records)[-max(1, int(count)):]
    lines = [f"最近 {len(items)} 条公告："]
    for item in reversed(items):
        ver = f" v{item.get('version')}" if item.get("version") else ""
        failed = item.get("failed") or []
        tail = f"，失败 {len(failed)}" if failed else ""
        lines.append(
            f"  {item.get('ts')}｜{item.get('title') or '(无标题)'}{ver}"
            f" → {item.get('targets')}({item.get('ok')} 成功{tail})"
        )
    return "\n".join(lines)


def resolve_tier(*, is_admin: bool = False, tier: Any = None) -> int:
    """权限等级。

    宿主若给了分级（``tier``）就照用；否则降级成「管理员=3，其他=0」——
    与原插件缺 `tier_api` 时的降级分支一致。
    """
    if tier is not None:
        try:
            return max(0, min(3, int(tier)))
        except (TypeError, ValueError):
            pass
    return 3 if is_admin else 0


def check_tier(tier: int, *, need: int = 1, enabled: bool = True) -> str:
    """前置检查。返回拒绝原因（空串 = 放行）。"""
    if not enabled:
        return "公告插件已关闭。"
    required = max(0, min(3, int(need)))
    if int(tier) < required:
        return (
            f"❌ 权限不足：发布公告需要{TIER_NAMES.get(required, '超管')}及以上。\n"
            f"当前：{TIER_NAMES.get(int(tier), '未知')}"
        )
    return ""


# ---------------------------------------------------------------------------
# 待发公告
# ---------------------------------------------------------------------------


@dataclass
class PendingNotice:
    """一条待确认的公告。TTL 到期自动失效。"""

    targets: list[str]
    names: str
    title: str = ""
    version: str = ""
    items: list[str] = field(default_factory=list)
    author: str = ""
    created_at: float = 0.0
    expires_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "targets": list(self.targets),
            "names": self.names,
            "title": self.title,
            "version": self.version,
            "items": list(self.items),
            "author": self.author,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "PendingNotice | None":
        if not isinstance(raw, Mapping):
            return None
        targets = raw.get("targets")
        if not isinstance(targets, list):
            return None
        return cls(
            targets=[str(item) for item in targets],
            names=str(raw.get("names") or ""),
            title=str(raw.get("title") or ""),
            version=str(raw.get("version") or ""),
            items=[str(item) for item in (raw.get("items") or [])],
            author=str(raw.get("author") or ""),
            created_at=float(raw.get("created_at") or 0),
            expires_at=float(raw.get("expires_at") or 0),
        )

    def expired(self, now: float) -> bool:
        return float(self.expires_at) <= float(now)


class PendingStore:
    """`user_key -> PendingNotice` 的容器，带 TTL 与「勾选群」。"""

    def __init__(self, *, clock: Callable[[], float] | None = None, ttl: int = 900) -> None:
        self.clock = clock if clock is not None else time.time
        self.ttl = max(30, int(ttl))
        self.pending: dict[str, PendingNotice] = {}
        self.selection: dict[str, dict[str, Any]] = {}

    def get(self, key: str) -> PendingNotice | None:
        """取待发公告。过期就地清掉。"""
        item = self.pending.get(str(key))
        if item is None:
            return None
        if item.expired(self.clock()):
            self.pending.pop(str(key), None)
            return None
        return item

    def put(self, key: str, notice: PendingNotice) -> PendingNotice:
        now = self.clock()
        notice.created_at = now
        notice.expires_at = now + self.ttl
        self.pending[str(key)] = notice
        return notice

    def drop(self, key: str) -> bool:
        return self.pending.pop(str(key), None) is not None

    def select(self, key: str, umos: Iterable[str]) -> dict[str, Any]:
        record = {"umos": [str(item) for item in umos], "expires_at": self.clock() + self.ttl}
        self.selection[str(key)] = record
        return record

    def selected(self, key: str) -> list[str]:
        item = self.selection.get(str(key))
        if not item:
            return []
        if float(item.get("expires_at") or 0) <= self.clock():
            self.selection.pop(str(key), None)
            return []
        return list(item.get("umos") or [])

    def clear_selection(self, key: str) -> bool:
        return self.selection.pop(str(key), None) is not None


# ---------------------------------------------------------------------------
# 历史
# ---------------------------------------------------------------------------


@dataclass
class NoticeHistory:
    """发布历史。只保留最近 ``limit`` 条。"""

    limit: int = 20
    records: list[dict[str, Any]] = field(default_factory=list)

    def add(self, record: Mapping[str, Any]) -> None:
        self.records.append(dict(record))
        self.records = self.records[-max(1, int(self.limit)):]

    def to_dict(self) -> dict[str, Any]:
        return {"history": list(self.records)}

    @classmethod
    def from_dict(cls, data: Any, *, limit: int = 20) -> "NoticeHistory":
        history = cls(limit=limit)
        if isinstance(data, Mapping):
            raw = data.get("history")
            if isinstance(raw, list):
                history.records = [dict(item) for item in raw if isinstance(item, Mapping)]
        elif isinstance(data, list):
            history.records = [dict(item) for item in data if isinstance(item, Mapping)]
        history.records = history.records[-max(1, int(limit)):]
        return history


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
    description="更新公告：结构化模板 + 群选择 + 二次确认 + 历史（发布需平台能力）",
    capabilities=[plugin_api.CAP_TOOLS],
)
class UpdateNoticePlugin:
    """更新公告。"""

    def __init__(self) -> None:
        config = _load_config()
        self.enabled = bool(config.get("enabled", True))
        self.min_tier = int(config.get("min_tier", 1) or 0)
        self.require_confirm = bool(config.get("confirm_required", True))
        self.send_interval = float(config.get("send_interval", 0.6) or 0.0)
        self.max_targets = int(config.get("max_targets", 20) or 20)
        self.history_limit = int(config.get("history_limit", 20) or 20)
        self.pending_ttl = int(config.get("pending_ttl", 900) or 900)
        self.rule = str(config.get("notice_rule") or DEFAULT_NOTICE_RULE)
        self.item_numbered = bool(config.get("item_numbered", True))
        self.item_prefix = str(config.get("item_prefix") or DEFAULT_ITEM_PREFIX)
        self.footer = str(config.get("notice_footer") or "")

        self.groups: list[Group] = []
        self._seed_umos: set[str] = set()
        for seed in config.get("seed_groups") or []:
            group = Group.from_dict(seed)
            if group is not None and not any(g.umo == group.umo for g in self.groups):
                self.groups.append(group)
                self._seed_umos.add(group.umo)

        data_dir = str(config.get("data_dir") or "").strip()
        self.data_dir = Path(data_dir).expanduser() if data_dir else None
        if self.data_dir is not None:
            self._load_groups()

        self.pending_store = PendingStore(ttl=self.pending_ttl)
        self.history = NoticeHistory(limit=self.history_limit)
        if self.data_dir is not None:
            self._load_history()

    # -- 持久化 ---------------------------------------------------------

    @property
    def groups_file(self) -> Path | None:
        return self.data_dir / "groups.json" if self.data_dir else None

    @property
    def history_file(self) -> Path | None:
        return self.data_dir / "history.json" if self.data_dir else None

    def _load_groups(self) -> None:
        path = self.groups_file
        if path is None:
            return
        try:
            data = json.loads(path.read_bytes().decode("utf-8-sig"))
        except (OSError, ValueError, UnicodeDecodeError):
            return
        if not isinstance(data, Mapping):
            return
        for item in data.get("groups") or []:
            group = Group.from_dict(item)
            if group is not None and not any(g.umo == group.umo for g in self.groups):
                self.groups.append(group)

    def _save_groups(self) -> bool:
        path = self.groups_file
        if path is None:
            return False
        # 预置群不写盘：从配置删掉就能真正移除，不会被历史文件钉住。
        persisted = [group for group in self.groups if group.umo not in self._seed_umos]
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(
                json.dumps(
                    {"groups": [group.to_dict() for group in persisted]},
                    ensure_ascii=False,
                    indent=2,
                ).encode("utf-8")
            )
            return True
        except OSError:
            return False

    def _load_history(self) -> None:
        path = self.history_file
        if path is None:
            return
        try:
            data = json.loads(path.read_bytes().decode("utf-8-sig"))
        except (OSError, ValueError, UnicodeDecodeError):
            return
        self.history = NoticeHistory.from_dict(data, limit=self.history_limit)

    def _save_history(self) -> bool:
        path = self.history_file
        if path is None:
            return False
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(
                json.dumps(self.history.to_dict(), ensure_ascii=False, indent=2).encode("utf-8")
            )
            return True
        except OSError:
            return False

    # -- 内部 -----------------------------------------------------------

    def live_groups(self) -> list[Group]:
        return [group for group in self.groups if group.enabled]

    async def _authorize(self, args: Mapping[str, Any]) -> int:
        """取调用者权限等级。优先用参数里的 tier / is_admin，省一次平台调用。"""
        if "tier" in args:
            return resolve_tier(tier=args.get("tier"), is_admin=bool(args.get("is_admin")))
        if "is_admin" in args:
            return resolve_tier(is_admin=bool(args.get("is_admin")))
        try:
            context = await platform_api.call("session.context", plugin_id=PLUGIN_ID)
        except platform_api.PlatformCapabilityMissing:
            context = {}
        ctx = context if isinstance(context, Mapping) else {}
        return resolve_tier(
            is_admin=bool(ctx.get("is_admin")),
            tier=ctx.get("tier"),
        )

    def _notice_text(self, notice: PendingNotice) -> str:
        return render_notice(
            title=notice.title,
            version=notice.version,
            items=notice.items,
            author=notice.author,
            rule=self.rule,
            numbered=self.item_numbered,
            item_prefix=self.item_prefix,
            footer=self.footer,
        )

    async def _deliver(self, targets: Sequence[Group], text: str) -> dict[str, Any]:
        """逐群发送。缺能力直接抛，单个失败不影响其他。"""
        sent: list[str] = []
        failed: list[dict[str, str]] = []
        for index, group in enumerate(targets):
            if index and self.send_interval > 0:
                # 只是给一点间隔，避免瞬发被平台限流。测试里 interval=0。
                import asyncio

                await asyncio.sleep(self.send_interval)
            try:
                await platform_api.call(
                    "message.send_text",
                    plugin_id=PLUGIN_ID,
                    chat_id=group.umo,
                    text=text,
                )
            except platform_api.PlatformCapabilityMissing:
                raise
            except Exception as exc:  # noqa: BLE001 - 单群失败不影响其他群
                failed.append({"group": group.label, "error": f"{type(exc).__name__}: {exc}"})
                continue
            sent.append(group.label)
        return {"ok": not failed, "sent": sent, "failed": failed}

    # -- 工具 -----------------------------------------------------------

    @tool(
        "notice_groups",
        "列出可发公告的群。用户问「能发到哪些群 / 公告发哪」时用。",
        {
            "type": "object",
            "properties": {},
        },
    )
    async def notice_groups(self, args: Mapping[str, Any] | None = None):
        return {
            "ok": True,
            "count": len(self.live_groups()),
            "text": render_group_list(self.groups),
            "groups": [group.to_dict() for group in self.live_groups()],
        }

    @tool(
        "notice_bind_group",
        "把当前群加入可发公告的范围。用户在某群里说「把这个群加入公告范围」时用。",
        {
            "type": "object",
            "properties": {
                "umo": {"type": "string", "description": "群的统一会话 id"},
                "group_id": {"type": "string", "description": "群号"},
                "name": {"type": "string", "description": "群名（拿不到就留空，用群号代替）"},
                "platform": {"type": "string"},
                "tier": {"type": "integer", "description": "调用者权限等级 0-3"},
                "is_admin": {"type": "boolean"},
            },
            "required": ["umo"],
        },
    )
    async def notice_bind_group(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        tier = await self._authorize(args)
        deny = check_tier(tier, need=self.min_tier, enabled=self.enabled)
        if deny:
            return {"ok": False, "error": deny}

        umo = str(args.get("umo") or "").strip()
        if not umo:
            return {"ok": False, "error": "umo 不能为空"}
        group_id = str(args.get("group_id") or "").strip()
        if not group_id:
            return {"ok": False, "error": "请在目标群里执行绑定（缺少 group_id）"}
        name = str(args.get("name") or "").strip()

        existing = next((group for group in self.groups if group.umo == umo), None)
        if existing is not None:
            existing.group_id = group_id or existing.group_id
            if name:
                existing.name = name
            existing.enabled = True
            self._save_groups()
            return {
                "ok": True,
                "updated": True,
                "text": f"已更新绑定：{existing.label}。当前可发公告的群共 {len(self.live_groups())} 个。",
                "count": len(self.live_groups()),
            }

        self.groups.append(
            Group(
                umo=umo,
                name=name,
                group_id=group_id,
                platform=str(args.get("platform") or ""),
                enabled=True,
                added_at=time.strftime("%Y-%m-%d %H:%M:%S"),
            )
        )
        self._save_groups()
        return {
            "ok": True,
            "updated": False,
            "text": (
                f"✅ 已绑定 {name or group_id}，现在可以往这个群发公告。\n"
                f"当前可发公告的群共 {len(self.live_groups())} 个。"
            ),
            "count": len(self.live_groups()),
            "missing": [] if name else ["qq.get_group_info"],
        }

    @tool(
        "notice_unbind_group",
        "从可发范围移除一个群。参数可以是序号、群号或群名。",
        {
            "type": "object",
            "properties": {
                "token": {"type": "string", "description": "序号 / 群号 / 群名"},
                "tier": {"type": "integer"},
                "is_admin": {"type": "boolean"},
            },
            "required": ["token"],
        },
    )
    async def notice_unbind_group(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        tier = await self._authorize(args)
        deny = check_tier(tier, need=self.min_tier, enabled=self.enabled)
        if deny:
            return {"ok": False, "error": deny}
        token = str(args.get("token") or "").strip()
        if not token:
            return {"ok": False, "error": "用法：需要序号或群号"}
        live = self.live_groups()
        target = match_group(token, live)
        if target is None:
            return {"ok": False, "error": f"未找到目标「{token}」。"}
        self.groups = [group for group in self.groups if group.umo != target.umo]
        self._save_groups()
        return {
            "ok": True,
            "removed": target.label,
            "text": f"已移除 {target.label}。剩余 {len(self.live_groups())} 个。",
        }

    @tool(
        "notice_draft",
        "起草一条更新公告并出预览（**不发送**）。"
        "用户说「发个更新公告」时先用它出预览，等他确认后再调 notice_confirm。"
        "更新项用 | 分隔（同一行），也可以之后再调 notice_append_item 追加。",
        {
            "type": "object",
            "properties": {
                "targets": {"type": "string", "description": "群选择：群号 / 序号 / 全选 / 当前，多个用逗号"},
                "title": {"type": "string", "description": "公告标题"},
                "version": {"type": "string", "description": "版本号，如 v1.2.0"},
                "items": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "更新项列表",
                },
                "author": {"type": "string", "description": "发布者显示名"},
                "user_key": {"type": "string", "description": "待发状态归属键（一般用 平台:uid）"},
                "current_umo": {"type": "string", "description": "当前群 umo，用于「当前」选择"},
                "current_group_id": {"type": "string"},
                "tier": {"type": "integer"},
                "is_admin": {"type": "boolean"},
            },
            "required": ["targets"],
        },
    )
    async def notice_draft(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        tier = await self._authorize(args)
        deny = check_tier(tier, need=self.min_tier, enabled=self.enabled)
        if deny:
            return {"ok": False, "error": deny}

        title = str(args.get("title") or "").strip()
        items = split_items(" | ".join(str(x) for x in (args.get("items") or []))) if args.get("items") else []
        if not title and not items:
            return {"ok": False, "error": "缺少标题与更新项：公告不能为空"}

        targets, error = resolve_targets(
            str(args.get("targets") or ""),
            self.groups,
            limit=self.max_targets,
            current_umo=str(args.get("current_umo") or ""),
            current_group_id=str(args.get("current_group_id") or ""),
        )
        if error:
            return {"ok": False, "error": error}

        key = str(args.get("user_key") or "").strip() or "default"
        notice = PendingNotice(
            targets=[group.umo for group in targets],
            names="、".join(group.label for group in targets),
            title=title,
            version=str(args.get("version") or "").lstrip("vV"),
            items=items,
            author=str(args.get("author") or ""),
        )
        self.pending_store.put(key, notice)
        text = self._notice_text(notice)

        if not self.require_confirm:
            result = await self._deliver(targets, text)
            self.history.add(
                {
                    "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "title": notice.title,
                    "version": notice.version,
                    "targets": notice.names,
                    "ok": len(result["sent"]),
                    "failed": [item["group"] for item in result["failed"]],
                }
            )
            self._save_history()
            self.pending_store.drop(key)
            return {
                "ok": result["ok"],
                "sent": True,
                "preview": False,
                "summary": f"✅ 已发送 {len(result['sent'])} 个群"
                + (f"，失败 {len(result['failed'])}" if result["failed"] else ""),
                "fails": result["failed"],
            }

        return {
            "ok": True,
            "sent": False,
            "preview": True,
            "text": text,
            "preview_text": render_preview(
                target_count=len(targets),
                names=notice.names,
                text=text,
                ttl_seconds=self.pending_store.ttl,
            ),
            "targets": [group.to_dict() for group in targets],
            "expires_in_minutes": self.pending_store.ttl // 60,
            "note": "预览已出，**尚未发送**。用户确认后再调 notice_confirm。",
        }

    @tool(
        "notice_append_item",
        "给待发公告追加更新项（可一次多条，用 | 分隔），返回新的预览。",
        {
            "type": "object",
            "properties": {
                "items": {"type": "string", "description": "更新项，多个用 | 分隔"},
                "user_key": {"type": "string"},
            },
            "required": ["items"],
        },
    )
    async def notice_append_item(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        key = str(args.get("user_key") or "").strip() or "default"
        notice = self.pending_store.get(key)
        if notice is None:
            return {
                "ok": False,
                "error": "没有待发公告。先用 notice_draft 起草，再追加更新项。",
            }
        new_items = split_items(str(args.get("items") or ""))
        if not new_items:
            return {"ok": False, "error": "要追加什么？"}
        notice.items.extend(new_items)
        text = self._notice_text(notice)
        return {
            "ok": True,
            "items": list(notice.items),
            "text": text,
            "preview_text": render_preview(
                target_count=len(notice.targets),
                names=notice.names,
                text=text,
                ttl_seconds=self.pending_store.ttl,
            ),
        }

    @tool(
        "notice_confirm",
        "确认发送待发公告。仅当用户明确说「发出去 / 确认发布」时才调。",
        {
            "type": "object",
            "properties": {"user_key": {"type": "string"}},
        },
    )
    async def notice_confirm(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        key = str(args.get("user_key") or "").strip() or "default"
        notice = self.pending_store.get(key)
        if notice is None:
            return {
                "ok": False,
                "error": "没有待确认的公告（可能已过期）。请重新起草。",
            }

        allowed = {group.umo for group in self.live_groups()}
        targets = [group for group in self.live_groups() if group.umo in set(notice.targets)]
        self.pending_store.drop(key)
        if not targets:
            return {"ok": False, "error": "目标群都已从可发范围移除，无法发送。"}
        if set(notice.targets) - allowed:
            # 部分群被移除了：如实说明，别装作全发到了。
            missing = set(notice.targets) - allowed
            note = f"（{len(missing)} 个群已从可发范围移除，未发送）"
        else:
            note = ""

        text = self._notice_text(notice)
        result = await self._deliver(targets, text)
        self.history.add(
            {
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "title": notice.title,
                "version": notice.version,
                "targets": notice.names,
                "ok": len(result["sent"]),
                "failed": [item["group"] for item in result["failed"]],
            }
        )
        self._save_history()
        tail = f"，失败 {len(result['failed'])}：{'、'.join(i['group'] for i in result['failed'])}" if result["failed"] else ""
        return {
            "ok": result["ok"],
            "sent": result["sent"],
            "failed": result["failed"],
            "summary": f"✅ 已发送 {len(result['sent'])} 个群{tail}{note}",
        }

    @tool(
        "notice_cancel",
        "取消待发公告与已勾选的群。",
        {"type": "object", "properties": {"user_key": {"type": "string"}}},
    )
    async def notice_cancel(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        key = str(args.get("user_key") or "").strip() or "default"
        had_pending = self.pending_store.drop(key)
        had_selection = self.pending_store.clear_selection(key)
        if not had_pending and not had_selection:
            return {"ok": False, "error": "当前没有待发公告，也没有勾选的群。"}
        parts: list[str] = []
        if had_pending:
            parts.append("待发公告已取消")
        if had_selection:
            parts.append("群勾选已清空")
        return {"ok": True, "text": "，".join(parts) + "。", "cancelled": True}

    @tool(
        "notice_select_groups",
        "先勾选目标群，之后再起草时不必再写群选择。",
        {
            "type": "object",
            "properties": {
                "selector": {"type": "string", "description": "群选择：序号/群号/全选/当前"},
                "user_key": {"type": "string"},
                "current_umo": {"type": "string"},
                "current_group_id": {"type": "string"},
                "tier": {"type": "integer"},
                "is_admin": {"type": "boolean"},
            },
            "required": ["selector"],
        },
    )
    async def notice_select_groups(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        tier = await self._authorize(args)
        deny = check_tier(tier, need=self.min_tier, enabled=self.enabled)
        if deny:
            return {"ok": False, "error": deny}
        targets, error = resolve_targets(
            str(args.get("selector") or ""),
            self.groups,
            limit=self.max_targets,
            current_umo=str(args.get("current_umo") or ""),
            current_group_id=str(args.get("current_group_id") or ""),
        )
        if error:
            return {"ok": False, "error": error}
        key = str(args.get("user_key") or "").strip() or "default"
        self.pending_store.select(key, [group.umo for group in targets])
        return {
            "ok": True,
            "count": len(targets),
            "text": (
                f"已勾选 {len(targets)} 个群：{'、'.join(group.label for group in targets)}\n"
                "下一步：起草公告（更新项用 | 分隔）"
            ),
        }

    @tool(
        "notice_history",
        "查看最近的公告发布记录。",
        {
            "type": "object",
            "properties": {
                "count": {"type": "integer", "description": "看几条，缺省 5"},
            },
        },
    )
    async def notice_history(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        try:
            count = int(args.get("count") or 5)
        except (TypeError, ValueError):
            count = 5
        count = max(1, min(self.history_limit, count))
        records = self.history.records[-count:]
        return {
            "ok": True,
            "count": len(records),
            "text": render_history(self.history.records, count=count),
            "records": records,
        }

    @tool(
        "notice_parse",
        "只解析一条 `/发公告` 风格的参数串，返回结构化公告体与渲染结果。不建草稿、不发送。",
        {
            "type": "object",
            "properties": {"raw": {"type": "string", "description": "如 `114514 面板改版 #v1.2 | 新增目录`"}},
            "required": ["raw"],
        },
    )
    async def notice_parse(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        parsed = parse_notice(str(args.get("raw") or ""))
        if isinstance(parsed, str):
            return {"ok": False, "error": parsed}
        return {
            "ok": True,
            "notice": parsed,
            "text": render_notice(
                title=parsed["title"],
                version=parsed["version"],
                items=parsed["items"],
                rule=self.rule,
                numbered=self.item_numbered,
                item_prefix=self.item_prefix,
                footer=self.footer,
            ),
        }

    @tool(
        "notice_capabilities",
        "查公告插件需要哪些平台能力、当前缺哪些。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def notice_capabilities(self, args: Mapping[str, Any] | None = None):
        available = [action for action in REQUIRED_ACTIONS if platform_api.supports(action)]
        return {
            "ok": True,
            "required": list(REQUIRED_ACTIONS),
            "available": available,
            "missing": [action for action in REQUIRED_ACTIONS if action not in available],
            "unimplemented_actions": list(MISSING_ACTIONS),
            "groups": len(self.live_groups()),
            "history": len(self.history.records),
            "note": (
                "解析、渲染、选群、预览、历史全是真的；只有「发出去」需要 "
                "message.send_text。缺它时 notice_confirm 会抛 PlatformCapabilityMissing，"
                "不会假装发过。"
            ),
        }
