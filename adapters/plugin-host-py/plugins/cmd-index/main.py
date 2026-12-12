"""指令索引层（由 `astrbot_plugin_cmd_index` v1.0.0 移植）。

# 原插件解决什么问题

一条命令执行完，用户还会收到一段莫名其妙的 AI 回复。根因在 AstrBot 内核
`pipeline/process_stage/stage.py:56-66`：它用 `event._has_send_oper` 判断
「命令有没有输出」，而这个标志**只在 `event.send()` 被调用时**置位。用
`bot.api.call_action("send_group_msg", ...)` 直发消息的命令（典型场景：需要拿
`message_id` 做后续关联，比如给消息贴表情、点赞）不会置位 → 内核认为「这条命令
什么都没输出」→ 把命令文本再走一遍默认 LLM。

既有的两套兜底各有盲区（原文列得很清楚）：

| 机制 | 盲区 |
|---|---|
| `wakepro.block_prefix_llm` | ① 只覆盖「以唤醒前缀开头」的消息；② 命令集合只取 `command_name`，**漏掉 alias 与父组前缀** |
| `cmd_llm_guard` | 依赖 `event.extra["activated_handlers"]`，而带 `CommandGroupFilter` 的 handler **不进该列表** |

`cmd_index` 的解法是**用注册表索引**：数据源是
`CommandFilter/CommandGroupFilter.get_complete_command_names()`（自带别名与父组
前缀），匹配语义与内核 `CommandFilter.filter()` 严格对齐。

# 与 `plugins/cmd-guard` 的区别（DECISIONS 规则 2 要求核实过）

两者都「拦命令消息」，但判定依据完全不同：

| | `cmd-guard` | `cmd-index` |
|---|---|---|
| 依据 | **文本形态**：首字符是前缀（`/ ! #`），或首词在配置的指令名清单里 | **注册表索引**：命令全名（含别名与父组前缀）的精确匹配 |
| 覆盖 | 任意前缀形态，不需要知道有哪些命令 | 只有**已注册**的命令；`/未知` 不算命中 |
| 盲区 | 无前缀的裸命令必须靠配置列举 | 前缀形态不在索引里的命令识别不到 |
| 原文 | `astrbot_plugin_cmd_llm_guard`（122 行） | `astrbot_plugin_cmd_index`（581 行） |

`DECISIONS.md` 第四节的反例 1 正是这一对：**不同问题，都要做**。所以本插件
不重复实现前缀判定 —— 它做「索引精确匹配」，且 `mode=either` 时也**不**去猜前缀。

# AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 |
|---|---|
| `star_handlers_registry`（全局 handler 表） | 遍历它、按 `EventType.AdapterMessageEvent` 过滤、再认 `CommandFilter` |
| `flt.get_complete_command_names()` | 别名与父组前缀的唯一来源 |
| `on_plugin_loaded` / `on_plugin_unloaded` | 只**置脏**（`_sig_len = -1`），重建推迟到首次使用 —— 否则启动期每个插件加载都全量遍历一次 |
| `on_astrbot_loaded` | 全量重建一次 |
| WebUI 改命令名不改变注册表长度 | 只能靠**时间兜底**（`rebuild_interval_sec`，默认 60 秒）+ 手动 `/索引 重建` |
| `HOOK_PRIORITY = 940_000` | 晚于全部 R1 拦截段、早于提示注入段（`call_event_hook` 遇 `is_stopped()` 就中断后续 handler，抢在前面会静默漏掉别人的副作用） |
| `event.is_at_or_wake_command` | 只对「唤醒/被 @ 的消息」判命令；普通群聊消息不拦 |

# Jarvis 里换成什么

| 原实现 | 这里 | 说明 |
|---|---|---|
| `star_handlers_registry` 遍历 | **没有等价物**。Jarvis 没有全局 handler 表 | 索引来源改三条，见下 |
| `CommandFilter.get_complete_command_names()` | 同上 | 别名与父组前缀要由**宿主**报上来 |
| `event.stop_event()` | `Blocked(reason=...)` | 内核的 Blocked 语义 |
| `event.is_at_or_wake_command` | **payload 里没有这个字段** | 见「缺口」 |
| `@filter.on_waiting_llm_request` + `on_llm_request` 双钩子 | `on_turn_begin` + `on_llm_request` | 前者省整轮，后者兜底 |
| `/索引 [重建]` 命令 | `cmd_index_status` / `cmd_index_rebuild` 工具 | |
| 唤醒前缀容错（默认关） | 同名开关 `strip_wake_prefix` | 默认关，理由与原文相同 |

## 索引的三个来源（都能测）

1. **配置**：`plugin.toml` 的 `commands = ["抽卡", "点歌", ...]`（无别名/父组信息，
   但至少可用）；
2. **平台动作** `host.list_commands`：`platform_api.CATALOG` 里**真的有**这个动作，
   描述是「列出宿主当前注册的全部命令及其元数据（name / description / aliases /
   admin_only / parent / enabled / plugin_active）」。有客户端注入时，本插件
   会真的调它并**把 `aliases` 展开成多词命令**（`"点歌 随机"`），把 `parent`
   拼成父组前缀（`"群管 禁言"`）—— 这正是原文 `get_complete_command_names()`
   想要的那份数据；
3. **工具入参**：`cmd_index_match` / `cmd_index_rebuild` 允许调用方临时给一份
   命令表（用于「宿主还没报上来」时的手工灌入，以及测试）。

## 平台缺口（partial 的原因）

**`is_at_or_wake_command` 在 Jarvis 里不存在。** 原文只在「这条消息确实触发了
唤醒」时判命令 —— 否则群聊里每句话都会被当命令拦掉。

Jarvis 的 `on_turn_begin` 只给 `user_text` + `ident`。这个钩子**本身**就是
「已经决定要走一轮」时才会被调（`orchestrator.rs` 里 `on_turn_begin` 在收到消息、
判定要响应之后），所以「钩子被调到」已经隐含了「这一轮要跑」；但它**没有**告诉
插件「是不是因为 @ 或唤醒词」。两种策略：

- `require_wake_signal`（默认 **false**）：完全相信钩子的调用时机；
- 打开它时：只有 payload 里出现 `ident.awakened` / `ident.is_at_or_wake`（宿主
  将来若能报）才判命令。当前宿主都不报，所以打开它会**导致索引永不生效** ——
  这个开关存在是为了「等宿主补字段」，不是为了现在用。

这就是 partial 的那一条：**唤醒信号缺失**，不是判定逻辑缺失。

# 状态

partial —— 索引构建（三个来源）、精确匹配（单词 O(1) / 多词长优先）、脏标记
重建、时间兜底重建、白名单、唤醒前缀容错、统计与最近判定全部可用且可测；
缺「`is_at_or_wake_command` 这个唤醒信号」（需宿主扩 payload，本插件不猜）。
"""

from __future__ import annotations

import re
import sys
import time
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import plugin_api
import platform_api
from plugin_api import Blocked, Continue, hook, plugin, tool

PLUGIN_ID = "cmd-index"
VERSION = "0.1.0"
PLUGIN_DIR = Path(__file__).resolve().parent

#: 原文的钩子优先级：晚于全部 R1 拦截段，早于提示注入段。
#: Jarvis 的钩子用「小的先跑」，原文是「大的先跑」的相反数，所以这里取负：
#: `-940_000` 让本插件**最先**跑（判定最便宜，该排在人格注入等重活之前）。
HOOK_PRIORITY = -940_000

#: `platform_api.CATALOG` 里真实存在的动作（原文 `star_handlers_registry` 的替代）。
COMMAND_LIST_ACTION = "host.list_commands"

#: 判定所需但宿主**不提供**的信号（partial 的根因）。
MISSING_SIGNAL = "ident.is_at_or_wake"

#: 空格归一化（原文 `_WS_RE`）。
_WS_RE = re.compile(r"\s+")

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "log_blocked": True,
    "mode": "index",
    "whitelist_commands": "",
    "commands": "",
    "rebuild_interval_sec": 60,
    "strip_wake_prefix": False,
    "wake_prefixes": "",
    "blocked_reply": "这条看起来是命令，我不插话。",
    "require_wake_signal": False,
    "use_host_command_list": True,
    "log_enabled": False,
}


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


def _load_config() -> dict[str, Any]:
    try:
        raw = (PLUGIN_DIR / "plugin.toml").read_bytes()
    except OSError:
        return {}
    try:
        import tomllib

        data = tomllib.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    section = data.get("config")
    if not isinstance(section, dict):
        return {}
    return {k: v for k, v in section.items() if not isinstance(v, dict)}


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "on", "yes", "开", "启用"):
            return True
        if lowered in ("0", "false", "off", "no", "关", "禁用"):
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _as_float(value: Any, default: float) -> float:
    if isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _log(message: str, enabled: bool = False) -> None:
    if enabled:
        sys.stderr.write(f"[{PLUGIN_ID}] {message}\n")
        sys.stderr.flush()


def parse_list(raw: Any) -> list[str]:
    """list / 逗号顿号分号换行分隔文本 → 去重字符串列表（原文 `_parse_list`）。"""
    if isinstance(raw, (list, tuple, set)):
        items = [str(item) for item in raw]
    else:
        items = re.split(r"[\n,，、;；]+", str(raw or ""))
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = item.strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


# ---------------------------------------------------------------------------
# 命令表 → 索引
# ---------------------------------------------------------------------------


def normalize_command(name: Any) -> str:
    """命令名归一化：折空白、去首尾。"""
    return _WS_RE.sub(" ", str(name or "").strip())


def expand_host_commands(commands: Sequence[Mapping[str, Any]]) -> list[str]:
    """把 `host.list_commands` 报的命令条目展开成「完整命令名」列表。

    原 `get_complete_command_names()` 的三类名字，在这里逐类还原：

    - `name`：「点歌」
    - `aliases`：「点播」→ 与 name 同层
    - `parent`：「群管」+ name → 「群管 禁言」（父组前缀，**多词命令**）

    `enabled=false` / `plugin_active=false` 的条目**跳过** —— 原文遍历注册表时也
    只看 `handler.enabled`，禁用插件的命令不该命中。
    """
    names: list[str] = []
    for entry in commands:
        if not isinstance(entry, Mapping):
            continue
        if entry.get("enabled") is False or entry.get("plugin_active") is False:
            continue
        base = normalize_command(entry.get("name"))
        if not base:
            continue
        parent = normalize_command(entry.get("parent"))
        full = f"{parent} {base}" if parent else base
        names.append(full)
        for alias in entry.get("aliases") or ():
            alias_text = normalize_command(alias)
            if not alias_text:
                continue
            names.append(f"{parent} {alias_text}" if parent else alias_text)
    # 去重但保序
    seen: set[str] = set()
    out: list[str] = []
    for name in names:
        if name not in seen:
            seen.add(name)
            out.append(name)
    return out


class CommandIndex:
    """命令索引：单词集合 O(1) + 多词列表（按长度倒序线性扫）。

    两个桶分开的理由（原文）：单词命令是绝大多数，`text.split(" ", 1)[0]` 一次
    比较就够；多词命令（父组前缀）数量很少，按长优先扫可以保证「群管 禁言 x」
    先命中「群管 禁言」而不是「群管」。
    """

    def __init__(self) -> None:
        self.exact: set[str] = set()
        self.multi: list[str] = []
        #: 构建次数与上次构建时间（可观测性）。
        self.builds = 0
        self.built_at = 0.0
        #: 上次构建的来源统计。
        self.sources: dict[str, int] = {}

    # -- 构建 -------------------------------------------------------------

    def rebuild(
        self,
        names: Iterable[str],
        *,
        sources: Mapping[str, int] | None = None,
        now: float | None = None,
    ) -> int:
        exact: set[str] = set()
        multi: set[str] = set()
        for raw in names:
            name = normalize_command(raw)
            if not name:
                continue
            if " " in name:
                multi.add(name)
            else:
                exact.add(name)
        self.exact = exact
        self.multi = sorted(multi, key=len, reverse=True)
        self.builds += 1
        self.built_at = time.monotonic() if now is None else float(now)
        self.sources = dict(sources or {})
        return len(exact) + len(multi)

    # -- 查询 -------------------------------------------------------------

    def total(self) -> int:
        return len(self.exact) + len(self.multi)

    def match(self, text: str) -> str | None:
        """在索引里匹配一段**已归一化**的文本。返回命中的命令名或 None。

        语义与内核 `CommandFilter.filter()` 对齐：

        - 单词命令：`text == cmd` 或 `text.startswith(cmd + " ")`；
        - 多词命令：`text == cmd` 或 `text.startswith(cmd + " ")`。

        顺序**必须先多词、后单词**：`群管 禁言 100` 同时满足「首词是群管」和
        「以 群管 禁言 开头」。原文先查单词桶（O(1)），于是 `群管` 会把
        `群管 禁言` 抢掉 —— 那是原文的一个**真实缺陷**（`get_complete_command_names`
        返回的父组前缀永远轮不到）。这里改成多词优先，并把这条差异写进 README。

        多词桶按长度倒序，所以「群管 禁言」先于「群管」试。
        """
        if not text:
            return None
        for command in self.multi:
            if text == command or text.startswith(command + " "):
                return command
        first = text.split(" ", 1)[0]
        if first in self.exact:
            return first
        return None

    def sample(self, limit: int = 12) -> list[str]:
        return sorted(self.exact)[:limit]


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="指令索引层：用命令索引判定消息是否为命令（partial：缺唤醒信号 is_at_or_wake）",
    capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
)
class CmdIndexPlugin:
    """三级判定：唤醒信号 → 索引匹配 → 白名单放行。"""

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        self.cfg: dict[str, Any] = {}
        self.index = CommandIndex()
        #: 脏标记：置 True 后首次判定会重建。
        self._dirty = True
        #: 宿主报上来的命令名（`host.list_commands` 展开后的结果）。
        self._host_names: list[str] = []
        self._host_refreshed_at = 0.0
        #: 累计拦截与最近一次判定（工具可查）。
        self.hits = 0
        self.last: dict[str, Any] = {}
        #: 平台动作调用失败的原因（工具可查，不静默）。
        self.platform_error = ""
        self.reconfigure(config)
        self.rebuild_index(reason="init")

    def reconfigure(self, config: Mapping[str, Any] | None = None) -> None:
        merged = dict(DEFAULTS)
        merged.update(self.cfg)
        if config:
            merged.update({k: v for k, v in config.items() if not isinstance(v, dict)})
        self.cfg = merged

        self.enabled = _as_bool(merged.get("enabled"), True)
        self.log_blocked = _as_bool(merged.get("log_blocked"), True)
        mode = str(merged.get("mode") or "index").strip().lower()
        self.mode = mode if mode in ("index", "either") else "index"
        self.whitelist = set(parse_list(merged.get("whitelist_commands")))
        self.config_commands = parse_list(merged.get("commands"))
        self.rebuild_interval = max(0.0, _as_float(merged.get("rebuild_interval_sec"), 60.0))
        self.strip_wake_prefix = _as_bool(merged.get("strip_wake_prefix"), False)
        self.wake_prefixes = parse_list(merged.get("wake_prefixes"))
        self.blocked_reply = str(merged.get("blocked_reply") or "").strip()
        self.require_wake = _as_bool(merged.get("require_wake_signal"), False)
        self.use_host_list = _as_bool(merged.get("use_host_command_list"), True)
        self.log_enabled = _as_bool(merged.get("log_enabled"), False)

        # 配置变了索引就必须重建：`commands` 直接影响索引内容。
        # 直接重建而不是置脏 —— 置脏要等下一次判定，`cmd_index_status` 之类的
        # 只读工具会看到过期数字。
        if getattr(self, "index", None) is not None:
            self.rebuild_index(reason="reconfigure")

    # -- 索引构建 ---------------------------------------------------------

    async def host_commands(self) -> tuple[list[str], str]:
        """调平台动作拿命令表。返回 ``(完整命令名列表, 错误说明)``。

        `host.list_commands` 在 `platform_api.CATALOG` 里**是真实存在的**，所以
        这里真调（`platform_api.call` 是 async）。没有客户端注入时它抛
        `PlatformCapabilityMissing` —— 那不算故障，如实记一笔，只用配置里的命令。

        **为什么要 async**：`platform_api.call` 是协程；而「判定」要能在同步
        测试里直跑。所以两者分开：`refresh_host_commands()` 异步刷新缓存，
        `judge()` 只读缓存。
        """
        if not self.use_host_list:
            return [], "use_host_command_list=false"
        if not platform_api.supports(COMMAND_LIST_ACTION):
            return [], f"平台客户端不支持 {COMMAND_LIST_ACTION}"
        try:
            payload = await platform_api.call(COMMAND_LIST_ACTION, plugin_id=PLUGIN_ID)
        except platform_api.PlatformCapabilityMissing as exc:
            return [], f"平台能力缺失：{exc.action}"
        except Exception as exc:  # noqa: BLE001 - 平台客户端坏掉不该让插件挂
            return [], f"调用 {COMMAND_LIST_ACTION} 失败：{type(exc).__name__}: {exc}"
        if isinstance(payload, Mapping):
            entries = payload.get("commands")
        else:
            entries = payload
        if not isinstance(entries, (list, tuple)):
            return [], f"{COMMAND_LIST_ACTION} 返回的命令表不是数组"
        return (
            expand_host_commands([item for item in entries if isinstance(item, Mapping)]),
            "",
        )

    async def refresh_host_commands(self) -> dict[str, Any]:
        """拉一次宿主命令表并重建索引。返回刷新摘要（工具直接用）。"""
        names, error = await self.host_commands()
        self._host_names = list(names)
        self._host_refreshed_at = time.monotonic()
        self.platform_error = error
        total = self.rebuild_index(reason="宿主命令表刷新")
        return {
            "ok": not error,
            "host_names": len(names),
            "total": total,
            "error": error,
            "sources": dict(self.index.sources),
        }

    def set_host_commands(self, names: Iterable[str], *, error: str = "") -> int:
        """同步灌入宿主命令表（测试与「调用方已经拿到了表」的场景）。"""
        self._host_names = [normalize_command(item) for item in names if normalize_command(item)]
        self._host_refreshed_at = time.monotonic()
        self.platform_error = error
        return self.rebuild_index(reason="set_host_commands")

    def collect_names(self, extra: Iterable[str] | None = None) -> tuple[list[str], dict[str, int], str]:
        """汇总三个来源的名字：配置 → 宿主缓存 → 本次覆盖。"""
        names: list[str] = []
        sources = {"config": 0, "host": 0, "override": 0}
        names.extend(self.config_commands)
        sources["config"] = len(self.config_commands)

        names.extend(self._host_names)
        sources["host"] = len(self._host_names)

        if extra:
            override = [normalize_command(item) for item in extra if normalize_command(item)]
            names.extend(override)
            sources["override"] = len(override)
        return names, sources, self.platform_error

    def rebuild_index(self, reason: str = "", extra: Iterable[str] | None = None) -> int:
        names, sources, error = self.collect_names(extra)
        total = self.index.rebuild(names, sources=sources)
        self._dirty = False
        self.platform_error = error
        if reason:
            # 重建日志走 stderr 且受 log_enabled 控制：每次 reconfigure 都重建一次，
            # 无条件打日志会把测试输出刷满。
            _log(
                f"索引已重建（{reason}）：单词 {len(self.index.exact)} + 多词 "
                f"{len(self.index.multi)}，来源 {sources}"
                + (f"，平台错误：{error}" if error else ""),
                self.log_enabled,
            )
        return total

    def mark_dirty(self, reason: str = "") -> None:
        """只置脏，不重建（原文 `on_plugin_loaded` 的做法）。"""
        self._dirty = True
        _log(f"索引置脏（{reason or '未说明'}），下次判定时重建", self.log_enabled)

    def ensure_fresh(self) -> None:
        """廉价校验：脏标记 / 超过重建间隔 → 重建。

        原文靠「注册表长度变化」做廉价校验；Jarvis 没有全局注册表，所以只剩
        时间兜底 + 宿主命令表刷新的时间戳。
        """
        if self._dirty:
            self.rebuild_index(reason="dirty")
            return
        if self.rebuild_interval > 0 and (time.monotonic() - self.index.built_at) >= self.rebuild_interval:
            self.rebuild_index(reason="interval")

    # -- 判定 -------------------------------------------------------------

    def wake_signal(self, payload: Mapping[str, Any]) -> bool | None:
        """从 payload 取唤醒信号。``None`` 表示**宿主没报**。

        三处可能的位置（都还没实现，但先把契约留好）：
        `ident.is_at_or_wake` / `ident.awakened` / 顶层 `is_at_or_wake`。
        """
        ident = payload.get("ident") if isinstance(payload.get("ident"), Mapping) else {}
        for source in (ident, payload):
            for key in ("is_at_or_wake", "awakened", "is_at_or_wake_command"):
                if key in source:
                    return bool(source[key])
        return None

    def normalize_text(self, payload: Mapping[str, Any]) -> tuple[str, str]:
        """从 payload 取用户文本并归一化空白。返回 ``(文本, 来源字段)``。"""
        user_text = payload.get("user_text")
        if isinstance(user_text, str) and user_text.strip():
            return _WS_RE.sub(" ", user_text.strip()), "user_text"
        messages = payload.get("messages")
        if isinstance(messages, list):
            for message in reversed(messages):
                if isinstance(message, Mapping) and message.get("role") == "user":
                    content = message.get("content")
                    if isinstance(content, str) and content.strip():
                        return _WS_RE.sub(" ", content.strip()), "messages"
        return "", ""

    def strip_prefix(self, text: str) -> tuple[str, str]:
        """按配置剥唤醒前缀。返回 ``(文本, 剥掉的前缀)``。"""
        for prefix in self.wake_prefixes:
            if prefix and text.startswith(prefix):
                return text[len(prefix):].strip(), prefix
        return text, ""

    def judge(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """返回判定结果（不抛异常）。字段见 `cmd_index_match` 工具。"""
        verdict: dict[str, Any] = {
            "enabled": self.enabled,
            "matched": None,
            "would_block": False,
            "reason": "",
            "text": "",
            "text_source": "",
            "wake_signal": self.wake_signal(payload),
            "stripped_prefix": "",
            "index_size": self.index.total(),
        }
        if not self.enabled:
            verdict["reason"] = "插件已停用（enabled=false）"
            return verdict

        text, source = self.normalize_text(payload)
        verdict["text"] = text
        verdict["text_source"] = source
        if not text:
            verdict["reason"] = "payload 里没有可用的用户文本"
            return verdict

        if self.require_wake and verdict["wake_signal"] is not True:
            verdict["reason"] = (
                f"require_wake_signal=true 但宿主没报唤醒信号（缺 {MISSING_SIGNAL}）"
            )
            return verdict

        self.ensure_fresh()
        verdict["index_size"] = self.index.total()

        matched = self.index.match(text)
        if matched is None and self.strip_wake_prefix:
            stripped, prefix = self.strip_prefix(text)
            if prefix:
                verdict["stripped_prefix"] = prefix
                matched = self.index.match(stripped)
        verdict["matched"] = matched
        if matched is None:
            verdict["reason"] = "未命中命令索引"
            return verdict
        if matched in self.whitelist:
            verdict["reason"] = f"命令「{matched}」在白名单里，放行"
            return verdict
        verdict["would_block"] = True
        verdict["reason"] = f"命中命令「{matched}」"
        return verdict

    def block(self, verdict: Mapping[str, Any], phase: str) -> Blocked:
        self.hits += 1
        self.last = dict(verdict, phase=phase, at=time.time())
        if self.log_blocked:
            _log(
                f"命中命令「{verdict.get('matched')}」，拦下默认 LLM 请求 [{phase}]，"
                f"累计 {self.hits} 次",
                True,
            )
        reply = self.blocked_reply or "这条看起来是命令，我不插话。"
        return Blocked(reason=reply)

    # -- 钩子 -------------------------------------------------------------

    @hook("on_turn_begin", priority=HOOK_PRIORITY)
    async def index_turn(self, ctx):
        """最早可拦点：一轮刚开始就拦下，内核一次模型都不调。"""
        await self.maybe_refresh()
        payload = ctx.payload if isinstance(ctx.payload, Mapping) else {}
        verdict = self.judge(payload)
        if not verdict["would_block"]:
            _log(f"放行：{verdict['reason']}", self.log_enabled)
            return Continue()
        return self.block(verdict, "turn_begin")

    @hook("on_llm_request", priority=HOOK_PRIORITY)
    async def index_request(self, ctx):
        """兜底点：请求已构造、即将发给 provider 时再判一次。

        存在意义与原文一致：`on_turn_begin` 拿到的是原始文本，但前面的钩子可能
        把它改写成命令形态；另外别的入口（如 OpenAI 兼容层）只经过本钩子。
        """
        payload = ctx.payload if isinstance(ctx.payload, Mapping) else {}
        verdict = self.judge(payload)
        if not verdict["would_block"]:
            return Continue()
        return self.block(verdict, "llm_request")

    async def maybe_refresh(self) -> None:
        """宿主命令表过期就拉一次（只在客户端确实支持时）。

        失败只记进 `platform_error`，不抛 —— 命令索引是「加分项」，拉不到表时
        用配置里的命令继续工作，比整轮报错好。
        """
        if not self.use_host_list or not platform_api.supports(COMMAND_LIST_ACTION):
            return
        interval = self.rebuild_interval if self.rebuild_interval > 0 else 60.0
        if self._host_refreshed_at and (time.monotonic() - self._host_refreshed_at) < interval:
            return
        await self.refresh_host_commands()

    # -- 工具 -------------------------------------------------------------

    @tool(
        "cmd_index_match",
        "判定一段文本会不会被指令索引拦下，返回命中的命令名与原因。"
        "想确认「这句话会不会挡住 AI」「为什么这条命令没被识别」时调用。"
        "可选 commands 参数临时灌一份命令表（宿主还没报上来时用）。",
        {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要判定的文本，例如 /点歌 晴天"},
                "commands": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选。临时追加的命令名（不影响持久索引）",
                },
            },
            "required": ["text"],
        },
    )
    async def match_tool(self, args):
        text = str(args.get("text") or "").strip()
        if not text:
            return {"ok": False, "error": "text 不能为空"}
        extra = args.get("commands")
        extra_list = [str(item) for item in extra] if isinstance(extra, list) else None
        if extra_list:
            # 临时索引：用一份新 CommandIndex，不污染持久索引
            names, sources, error = self.collect_names(extra_list)
            scratch = CommandIndex()
            scratch.rebuild(names, sources=sources)
            matched = scratch.match(_WS_RE.sub(" ", text))
            verdict = {
                "matched": matched,
                "would_block": bool(matched) and matched not in self.whitelist,
                "reason": (
                    f"命中命令「{matched}」"
                    if matched
                    else "未命中命令索引"
                ),
                "index_size": scratch.total(),
                "sources": sources,
                "platform_error": error,
            }
        else:
            self.ensure_fresh()
            verdict = self.judge({"user_text": text})
        verdict["ok"] = True
        verdict["text"] = text
        return verdict

    @tool(
        "cmd_index_rebuild",
        "重建命令索引，返回条目数与来源统计（配置 / 宿主命令表 / 临时覆盖）。"
        "改了 plugin.toml 的 commands、或宿主新注册了命令之后调用。"
        "会顺便向宿主拉一次命令表（若平台客户端支持 host.list_commands）。",
        {
            "type": "object",
            "properties": {
                "commands": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选。临时覆盖命令表（本次重建生效）",
                },
                "refresh_host": {
                    "type": "boolean",
                    "description": "可选。是否向宿主拉一次命令表，默认 true",
                },
            },
            "required": [],
        },
    )
    async def rebuild_tool(self, args):
        extra = args.get("commands")
        extra_list = [str(item) for item in extra] if isinstance(extra, list) else None
        refresh = _as_bool(args.get("refresh_host"), True)
        host_report: dict[str, Any] = {}
        if refresh:
            host_report = await self.refresh_host_commands()
        total = self.rebuild_index(reason="工具调用", extra=extra_list)
        return {
            "ok": True,
            "total": total,
            "exact": len(self.index.exact),
            "multi": len(self.index.multi),
            "sources": dict(self.index.sources),
            "samples": self.index.sample(),
            "multi_samples": self.index.multi[:5],
            "platform_error": self.platform_error,
            "host_refresh": host_report,
        }

    @tool(
        "cmd_index_status",
        "查看指令索引层状态：条目数、来源、模式、白名单、重建间隔、命中统计，"
        "以及「缺唤醒信号」这个能力缺口。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def status_tool(self, args):
        self.ensure_fresh()
        return {
            "ok": True,
            "plugin_id": PLUGIN_ID,
            "version": VERSION,
            "enabled": self.enabled,
            "mode": self.mode,
            "index": {
                "total": self.index.total(),
                "exact": len(self.index.exact),
                "multi": len(self.index.multi),
                "builds": self.index.builds,
                "sources": dict(self.index.sources),
                "samples": self.index.sample(),
                "multi_samples": self.index.multi[:5],
            },
            "config": {
                "whitelist": sorted(self.whitelist),
                "rebuild_interval_sec": self.rebuild_interval,
                "strip_wake_prefix": self.strip_wake_prefix,
                "wake_prefixes": list(self.wake_prefixes),
                "require_wake_signal": self.require_wake,
                "use_host_command_list": self.use_host_list,
                "blocked_reply": self.blocked_reply,
                "hook_priority": HOOK_PRIORITY,
            },
            "host_command_action": {
                "action": COMMAND_LIST_ACTION,
                "in_catalog": platform_api.known_any(COMMAND_LIST_ACTION),
                "client_supports": platform_api.supports(COMMAND_LIST_ACTION),
                "last_error": self.platform_error,
            },
            "hits": self.hits,
            "last": self.last,
            "capability_gap": {
                "wake_signal": False,
                "missing": MISSING_SIGNAL,
                "reason": (
                    "Jarvis 的 payload 没有 is_at_or_wake_command；"
                    "钩子被调本身隐含「这一轮要跑」，但没告诉插件是不是 @ 或唤醒词触发。"
                    "require_wake_signal=true 时会因此永不拦截。"
                ),
                "difference_from_cmd_guard": (
                    "cmd-guard 按文本形态（前缀 / 已知名清单）判定；"
                    "本插件按命令索引精确匹配（含别名与父组前缀），两者互补"
                ),
            },
        }
