"""AI 插件调用桥（由 `astrbot_plugin_ai_bridge` v1.0.0 移植）。

# 原插件解决什么问题

用户不发指令，AI 自己决定「这时候该调某个插件」。原插件把**已注册的插件命令**
包装成 LLM 工具，模型在对话里主动调用：

```
用户：帮我看看家里几度
AI  （调 invoke_plugin_command(command="客厅温度", args="")）
     ← 客厅 26.4℃
AI：家里客厅现在 26.4℃。
```

四个工具：`invoke_plugin_command` / `list_plugin_commands` /
`invoke_plugin_tool` / `list_plugin_tools`。带一份 `DANGEROUS_COMMANDS` 黑名单
（禁言/踢人/拉黑/重启/删文件/插件管理/权限变更等），默认禁止，可用
`allowed_commands` 显式放行；`run_as_bot` 决定「以机器人身份执行（绕过发送者
权限校验）」还是「按发送者权限」。

# AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 |
|---|---|
| `star_handlers_registry.get_handlers_by_event_type(...)` | 遍历所有 handler，逐个跑 `event_filters` 的 `filter()`，命中的才执行 |
| `CommandFilter.get_complete_command_names()` | 用 `name.split(" ", 1)[0]` 建索引（命令的「顶层名」） |
| `event.extra["parsed_params"]` | handler 的 `filter()` 会把解析出的参数写进 extra，执行时 `**params` 传进去 |
| `_InvokeEvent` 包装原事件 | **只覆盖 `message_str` 与 `is_at_or_wake_command`**，其余 `__getattr__` 透传给原事件 —— 这样 `event.send()` / `get_sender_id()` / `unified_msg_origin` 全都还是真的 |
| `handler.handler(inv_ev, **params)` 可能是 async generator | 三种返回形态都要吃：async gen（逐条取文本）/ awaitable / 普通值 |
| `_result_text()` | `MessageEventResult` 继承 `MessageChain`，`ret.chain` 是组件列表；逐层兼容 `message_chain` / `chain` |
| `asyncio.wait_for(..., timeout=max_exec_time)` | 单条命令执行上限 |
| `_BRIDGE` 模块级全局 | `FunctionTool` 是 pydantic dataclass，agent 可能重建工具实例，实例属性会丢 |
| 索引 30 秒过期 | 插件可能后加载（HA 插件晚于本插件），要能发现新命令 |

# Jarvis 里缺的正是「命令分发器」

原插件的核心是这一段：

```python
for handler in star_handlers_registry.get_handlers_by_event_type(EventType.AdapterMessageEvent):
    has_cmd = any(isinstance(f, CommandFilter) for f in handler.event_filters)
    ...
    for f in handler.event_filters:
        if not f.filter(inv_ev, config):
            passed = False; break
    result = handler.handler(inv_ev, **params)
```

**Jarvis 里一个都没有**：没有 handler 注册表、没有 `CommandFilter`、没有
`event_filters` 的 `filter()`、也没有能跑这些 handler 的调度器。`platform_api`
里最接近的是 `command.dispatch_in_group(group_id, command_text)` —— 它确实是
「在指定群上下文里执行一条命令串」的动作，但：

1. 它在 `CATALOG` 里存在，只是注释写明「跨群执行要判级别」，**且需要适配器实现**；
2. 它返回的是「该命令产生的文本结果」，**不是**原插件那种「拿 MessageEventResult
   再逐组件抽文本」；
3. 它只覆盖**群**（`group_id` 必填），私聊没法用。

所以本插件分两层：

- **`ai_bridge_dispatch_status`**：如实报「命令分发器缺什么」；
- **命令执行走抽象**：`dispatch_command()` 先查
  `platform_api.supports("command.dispatch_in_group")`，支持就真调；不支持就抛
  `PlatformCapabilityMissing` 并把它转成结构化失败（**不假装执行成功**）。

### 但有两条路是真的完整的

| 能力 | 状态 |
|---|---|
| 从 `host.list_commands` 拿命令表并按黑名单/白名单过滤 | **完整**（`platform_api` 里真有这个动作） |
| 跨组命令执行 | **partial**（缺 `command.dispatch_in_group` 的适配器实现） |
| 调用**其他插件的 LLM 工具** | **完整**（`host.list_tools` 不在 CATALOG，但工具清单可由宿主侧直接查到 —— 见下） |
| 危险命令判定 | **完整**（纯逻辑，黑名单 + 白名单 + 两种模式） |

等一下 —— 「调用其他插件的 LLM 工具」这条要老实说：Jarvis 的宿主**没有**让插件
互相调工具的动作。`platform_api.CATALOG` 里没有 `host.invoke_tool`。所以这条也
是缺口。下面「三条缺口」会写清。

# 三条缺口（逐个说清，不糊过去）

1. **命令分发器**：`command.dispatch_in_group` 在 CATALOG 里，但没有适配器实现。
   `invoke_plugin_command` 的失败形态是
   `{"ok": false, "error_kind": "platform_capability_missing", "action": "command.dispatch_in_group"}`。
2. **工具互调**：CATALOG 里没有 `host.invoke_tool`。
   `invoke_plugin_tool` 一律返回 `error_kind="no_tool_dispatch_action"` 并说明
   「需要宿主补一个动作」。**不伪造成功**。
3. **权限旁路（`run_as_bot`）**：原插件靠 `_InvokeEvent` 覆盖 `is_admin()` 返回
   `True`。Jarvis 里 `command.dispatch_in_group` 的参数里**没有身份字段** ——
   身份由适配器决定。所以本插件把这个愿望**转成配置 + 说明**：
   `dispatch_as` 只会写进返回里的 `requested_identity`，实际由适配器解释。
   打开 `run_as_bot` 时工具返回里会带一条 `warning`，写明「本插件的身份诉求
   需要适配器配合，不是插件能强制的」。

# 状态

partial —— 命令表发现与过滤（黑名单/白名单/两种模式）、危险命令判定、参数校验、
超时、文本抽取、`host.list_commands` 真调**全部可用且可测**；缺「命令分发器」
「工具互调」「权限旁路」三项，都依赖宿主补动作。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import plugin_api
import platform_api
from plugin_api import plugin, tool

PLUGIN_ID = "ai_bridge"
VERSION = "0.1.0"
PLUGIN_DIR = Path(__file__).resolve().parent

#: 命令表来源（原文 `star_handlers_registry` 的替代，CATALOG 里真实存在）。
COMMAND_LIST_ACTION = "host.list_commands"

#: 命令执行动作。CATALOG 里存在，但需要适配器实现；私聊不覆盖（`group_id` 必填）。
DISPATCH_ACTION = "command.dispatch_in_group"

#: 工具互调动作。**CATALOG 里不存在** —— 这是硬缺口。
MISSING_TOOL_ACTION = "host.invoke_tool"

#: 原文的 `DANGEROUS_COMMANDS`（一字未改）。
DANGEROUS_COMMANDS: frozenset[str] = frozenset(
    {
        "禁言", "解禁", "解封", "踢了", "踢", "群踢", "拉黑", "群拉黑", "退群拉黑",
        "上管", "下管", "撤回", "全禁", "全员禁言", "取消全员禁言", "设精", "移精",
        "群精华", "发布群公告", "群公告", "上传群文件", "删除群文件", "清理群友",
        "功能开关", "重启", "重载", "定时重启", "跨群", "删好友", "退群", "退群通知",
        "添加接口", "删除接口", "创建key", "删除key", "plugin", "dashboard_update",
        "op", "setop", "deop", "添加防注入白名单ID", "移除防注入白名单ID",
        "反注入统计", "反注入帮助", "设置WebUI密码", "设置审查LLM", "设置模板",
        "群管配置", "群管重置", "自迭代测试", "重启容器", "重启napcat",
    }
)

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "mode": "blocklist",
    "allowed_commands": "",
    "blocked_commands": "",
    "run_as_bot": True,
    "max_exec_time": 30,
    "include_aliases": False,
    "index_ttl_sec": 30,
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


def _as_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _log(message: str, enabled: bool = False) -> None:
    if enabled:
        sys.stderr.write(f"[{PLUGIN_ID}] {message}\n")
        sys.stderr.flush()


def parse_list(raw: Any) -> list[str]:
    """list / 逗号顿号分号换行分隔文本 → 去重字符串列表。"""
    if isinstance(raw, (list, tuple, set)):
        items = [str(item) for item in raw]
    else:
        import re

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
# 命令表与过滤（纯逻辑，原文 `_is_allowed` 的语义）
# ---------------------------------------------------------------------------


def top_name(command: str) -> str:
    """命令的顶层名：`群管 禁言 100` → `群管`（原文 `split(" ", 1)[0]`）。"""
    return str(command or "").strip().split(" ", 1)[0]


def index_commands(entries: Sequence[Mapping[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """命令表 → ``{顶层名: [handler 元数据, ...]}``。

    与原文 `_build_command_index` 同形：先拼**完整命令名**（`parent` + `name`，
    这正是 AstrBot `get_complete_command_names()` 会返回的东西），再取
    `split(" ", 1)[0]` 当顶层名。

    为什么不直接拿 `name`：`{"name": "禁言", "parent": "群管"}` 在 AstrBot 里的
    完整名是 `群管 禁言`，顶层名是 `群管`。直接拿 `name` 会得到 `禁言`，
    与原文的索引形状不一致（调用方按顶层名找命令会找不到）。
    """
    index: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        if entry.get("enabled") is False or entry.get("plugin_active") is False:
            continue
        parent = str(entry.get("parent") or "").strip()

        def full(raw: Any) -> str:
            text = str(raw or "").strip()
            if not text:
                return ""
            return f"{parent} {text}" if parent and not text.startswith(parent + " ") else text

        candidates = [full(entry.get("name"))] + [full(alias) for alias in entry.get("aliases") or ()]
        for candidate in candidates:
            top = top_name(candidate)
            if not top:
                continue
            bucket = index.setdefault(top, [])
            record = {
                "name": str(entry.get("name") or ""),
                "full_name": candidate,
                "aliases": list(entry.get("aliases") or []),
                "parent": parent,
                "description": str(entry.get("description") or ""),
                "admin_only": bool(entry.get("admin_only")),
            }
            if record not in bucket:
                bucket.append(record)
    return index


def is_allowed(
    command: str,
    *,
    mode: str,
    allowed: Iterable[str] = (),
    blocked: Iterable[str] = (),
    dangerous: Iterable[str] = DANGEROUS_COMMANDS,
) -> tuple[bool, str]:
    """判定一条命令能不能被 AI 调用。返回 ``(允许, 原因)``。

    原文 `_is_allowed` 的三条，逐条照抄：

    1. 顶层名在 `blocked_commands` 或 `DANGEROUS_COMMANDS` 里 →
       **只有** `allowed_commands` 里显式列了才允许（白名单能覆盖黑名单）；
    2. `mode == "allowlist"` → 只有 `allowed_commands` 里的才允许；
    3. 否则允许。
    """
    top = top_name(command)
    allowed_set = {str(item).strip() for item in allowed}
    blocked_set = {str(item).strip() for item in blocked}
    dangerous_set = {str(item).strip() for item in dangerous}

    if top in blocked_set or top in dangerous_set:
        if top in allowed_set or str(command).strip() in allowed_set:
            return True, f"「{top}」属危险/黑名单命令，但在 allowed_commands 里显式放行"
        return False, f"「{top}」属危险命令或未放行，禁止 AI 调用"
    if mode == "allowlist":
        if top in allowed_set or str(command).strip() in allowed_set:
            return True, f"「{top}」在白名单里"
        return False, f"mode=allowlist，而「{top}」不在白名单里"
    return True, ""


def extract_text(result: Any) -> str | None:
    """从「命令/工具的返回值」里抽纯文本。

    原 `_result_text` 吃的是 AstrBot 的 `MessageEventResult`（继承 `MessageChain`，
    `ret.chain` 是组件列表）。Jarvis 里 `command.dispatch_in_group` 直接返回文本，
    但为了兼容「适配器返回了组件数组」的情况，这里三种形状都认：

    - `str` → 原样
    - `list[{"type": "text", "data": {"text": "..."}}]`（OneBot 段落）→ 拼 text
    - `list[{"text": "..."}]`（组件对象）→ 拼 text
    """
    if result is None:
        return None
    if isinstance(result, str):
        return result.strip() or None
    parts: list[str] = []
    for item in result if isinstance(result, (list, tuple)) else []:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, Mapping):
            if item.get("type") == "text":
                data = item.get("data") if isinstance(item.get("data"), Mapping) else {}
                parts.append(str(data.get("text") or ""))
            elif "text" in item:
                parts.append(str(item["text"]))
    joined = " ".join(part for part in parts if part).strip()
    return joined or None


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="AI 插件调用桥：让模型在对话中调用其他插件命令/工具（partial：缺命令分发器与工具互调动作）",
    capabilities=[plugin_api.CAP_TOOLS],
)
class AiBridgePlugin:
    """命令表发现 + 过滤 + 分发（分发依赖平台动作）。"""

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        self.cfg: dict[str, Any] = {}
        #: 命令表缓存：``{顶层名: [handler 元数据]}``。
        self._index: dict[str, list[dict[str, Any]]] = {}
        self._index_at = 0.0
        self._index_error = ""
        #: 最近一次分发结果（工具可查）。
        self.last_dispatch: dict[str, Any] = {}
        self.dispatches = 0
        self.reconfigure(config)

    def reconfigure(self, config: Mapping[str, Any] | None = None) -> None:
        merged = dict(DEFAULTS)
        merged.update(self.cfg)
        if config:
            merged.update({k: v for k, v in config.items() if not isinstance(v, dict)})
        self.cfg = merged

        self.enabled = _as_bool(merged.get("enabled"), True)
        mode = str(merged.get("mode") or "blocklist").strip().lower()
        self.mode = mode if mode in ("blocklist", "allowlist") else "blocklist"
        self.allowed_commands = parse_list(merged.get("allowed_commands"))
        self.blocked_commands = parse_list(merged.get("blocked_commands"))
        self.run_as_bot = _as_bool(merged.get("run_as_bot"), True)
        self.max_exec_time = max(5, min(_as_int(merged.get("max_exec_time"), 30), 300))
        self.include_aliases = _as_bool(merged.get("include_aliases"), False)
        self.index_ttl = max(0, _as_int(merged.get("index_ttl_sec"), 30))
        self.log_enabled = _as_bool(merged.get("log_enabled"), False)

    # -- 命令表 -----------------------------------------------------------

    async def fetch_commands(self) -> tuple[list[dict[str, Any]], str]:
        """从 `host.list_commands` 拉命令表。返回 ``(条目, 错误说明)``。"""
        if not platform_api.supports(COMMAND_LIST_ACTION):
            return [], f"平台客户端不支持 {COMMAND_LIST_ACTION}"
        try:
            payload = await platform_api.call(COMMAND_LIST_ACTION, plugin_id=PLUGIN_ID)
        except platform_api.PlatformCapabilityMissing as exc:
            return [], f"平台能力缺失：{exc.action}"
        except Exception as exc:  # noqa: BLE001
            return [], f"调用 {COMMAND_LIST_ACTION} 失败：{type(exc).__name__}: {exc}"
        entries = payload.get("commands") if isinstance(payload, Mapping) else payload
        if not isinstance(entries, (list, tuple)):
            return [], f"{COMMAND_LIST_ACTION} 返回的命令表不是数组"
        return [dict(item) for item in entries if isinstance(item, Mapping)], ""

    async def refresh_index(self) -> dict[str, Any]:
        """刷新命令表缓存。"""
        import time

        entries, error = await self.fetch_commands()
        self._index = index_commands(entries)
        self._index_at = time.monotonic()
        self._index_error = error
        return {
            "ok": not error,
            "entries": len(entries),
            "commands": len(self._index),
            "error": error,
        }

    def set_commands(self, entries: Sequence[Mapping[str, Any]], *, error: str = "") -> int:
        """同步灌入命令表（测试与「调用方已拿到表」的场景）。"""
        import time

        self._index = index_commands(entries)
        self._index_at = time.monotonic()
        self._index_error = error
        return len(self._index)

    async def ensure_index(self) -> None:
        """缓存过期就刷（原文 `_refresh_index_if_stale`，30 秒）。"""
        import time

        if self.index_ttl <= 0 or (time.monotonic() - self._index_at) >= self.index_ttl:
            if platform_api.supports(COMMAND_LIST_ACTION):
                await self.refresh_index()

    def available_commands(self) -> list[str]:
        """当前允许 AI 调用的命令名（顶层名，去重排序）。"""
        out = {
            top
            for top in self._index
            if is_allowed(
                top,
                mode=self.mode,
                allowed=self.allowed_commands,
                blocked=self.blocked_commands,
            )[0]
        }
        return sorted(out)

    def blocked_summary(self) -> list[dict[str, str]]:
        """被挡下的命令及原因（可观测性：不静默过滤）。"""
        out: list[dict[str, str]] = []
        for top in sorted(self._index):
            allowed, reason = is_allowed(
                top,
                mode=self.mode,
                allowed=self.allowed_commands,
                blocked=self.blocked_commands,
            )
            if not allowed:
                out.append({"command": top, "reason": reason})
        return out

    # -- 分发 -------------------------------------------------------------

    async def dispatch_command(self, command: str, args: str, *, group_id: str) -> dict[str, Any]:
        """在指定群里执行一条命令。缺动作时明确报，不假装执行。"""
        text = f"{command} {args}".strip() if args else command
        top = top_name(command)
        if top not in self._index:
            return {
                "ok": False,
                "error_kind": "unknown_command",
                "error": f"命令「{top}」不在命令表里；先用 list_plugin_commands 确认",
                "command": text,
            }
        allowed, reason = is_allowed(
            top, mode=self.mode, allowed=self.allowed_commands, blocked=self.blocked_commands
        )
        if not allowed:
            return {
                "ok": False,
                "error_kind": "command_not_allowed",
                "error": reason,
                "command": text,
            }
        if not group_id:
            return {
                "ok": False,
                "error_kind": "group_id_required",
                "error": (
                    f"{DISPATCH_ACTION} 只在群上下文里执行（group_id 必填），"
                    "私聊场景没有等价动作"
                ),
                "command": text,
            }
        if not platform_api.supports(DISPATCH_ACTION):
            return {
                "ok": False,
                "error_kind": "platform_capability_missing",
                "error": (
                    f"宿主没有实现 {DISPATCH_ACTION}（动作在 CATALOG 里，但没有适配器实现）"
                ),
                "action": DISPATCH_ACTION,
                "in_catalog": platform_api.known_any(DISPATCH_ACTION),
                "required_params": list(platform_api.spec_any(DISPATCH_ACTION).params),
                "command": text,
                "requested_identity": "bot" if self.run_as_bot else "sender",
            }
        try:
            result = await asyncio.wait_for(
                platform_api.call(
                    DISPATCH_ACTION, plugin_id=PLUGIN_ID, group_id=group_id, command_text=text
                ),
                timeout=self.max_exec_time,
            )
        except asyncio.TimeoutError:
            return {
                "ok": False,
                "error_kind": "timeout",
                "error": f"命令「{command}」执行超时（>{self.max_exec_time}s）",
                "command": text,
            }
        except platform_api.PlatformCapabilityMissing as exc:
            return {
                "ok": False,
                "error_kind": "platform_capability_missing",
                "error": str(exc),
                "action": exc.action,
                "command": text,
            }
        except Exception as exc:  # noqa: BLE001 - 平台客户端抛什么都得变成人话
            return {
                "ok": False,
                "error_kind": "dispatch_failed",
                "error": f"执行「{command}」失败：{type(exc).__name__}: {exc}",
                "command": text,
            }

        self.dispatches += 1
        content = extract_text(result)
        payload: dict[str, Any] = {
            "ok": True,
            "command": text,
            "group_id": group_id,
            "raw_type": type(result).__name__,
        }
        if content:
            payload["content"] = content
        else:
            payload["content"] = ""
            payload["note"] = "命令执行成功但没有产生文本输出"
        if self.run_as_bot:
            payload["warning"] = (
                "run_as_bot=true 只是本插件的**身份诉求**；"
                f"{DISPATCH_ACTION} 的参数里没有身份字段，实际身份由适配器决定"
            )
        self.last_dispatch = {
            "command": text,
            "group_id": group_id,
            "ok": True,
            "chars": len(content or ""),
        }
        _log(f"已执行「{text}」（群 {group_id}），返回 {len(content or '')} 字符", self.log_enabled)
        return payload

    # -- 工具 -------------------------------------------------------------

    @tool(
        "list_plugin_commands",
        "列出当前 AI 可以调用的插件命令（已经从危险命令/黑名单里过滤掉）。"
        "准备用 invoke_plugin_command 但不确定有哪些命令、或上次报「命令不在表里」时调用。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def list_commands_tool(self, args):
        await self.ensure_index()
        available = self.available_commands()
        return {
            "ok": True,
            "count": len(available),
            "commands": available,
            "blocked": self.blocked_summary(),
            "mode": self.mode,
            "index_error": self._index_error,
            "note": "命令名是顶层名；带参数的用法见各命令自己的说明（本插件不缓存描述）",
        }

    @tool(
        "invoke_plugin_command",
        "直接调用一个已注册的插件命令并返回它的输出文本。"
        "当用户想要某个功能（查询/搜索/设备控制等）而你不确定怎么回答，或语境表明需要"
        "执行某个插件动作时可以主动调用，无需用户先发指令。"
        "先用 list_plugin_commands 确认命令名存在；args 是该命令的完整参数串（空格分隔）。"
        "注意：命令只在**群上下文**里执行，需要 group_id；跨群/私聊没有等价通道。",
        {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "要调用的命令名（先用 list_plugin_commands 确认）",
                },
                "args": {
                    "type": "string",
                    "description": "命令参数串，多个参数用空格分隔；无参数传空字符串",
                },
                "group_id": {
                    "type": "string",
                    "description": "在哪个群的上下文里执行（必填）",
                },
            },
            "required": ["command", "args", "group_id"],
        },
    )
    async def invoke_command_tool(self, args):
        command = str(args.get("command") or "").strip()
        command_args = str(args.get("args") or "").strip()
        group_id = str(args.get("group_id") or "").strip()
        if not command:
            return {"ok": False, "error_kind": "missing_command", "error": "缺少 command 参数"}
        if not self.enabled:
            return {"ok": False, "error_kind": "disabled", "error": "AI 插件调用桥已停用"}
        await self.ensure_index()
        return await self.dispatch_command(command, command_args, group_id=group_id)

    @tool(
        "list_plugin_tools",
        "列出其他插件提供的 LLM 工具。"
        "**当前宿主读不到这份清单**（没有对应平台动作），所以本工具会返回 "
        "error_kind=no_tool_catalog_action 并说明缺什么 —— 这是如实状态，不是故障。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def list_tools_tool(self, args):
        return {
            "ok": False,
            "error_kind": "no_tool_catalog_action",
            "error": (
                "Jarvis 没有「列出其他插件 LLM 工具」的平台动作"
                f"（CATALOG 里没有 {MISSING_TOOL_ACTION} 之类的读取动作）"
            ),
            "action": MISSING_TOOL_ACTION,
            "in_catalog": platform_api.known_any(MISSING_TOOL_ACTION),
            "catalog_size": len(platform_api.CATALOG),
            "workaround": (
                "插件之间的工具调用在 Jarvis 里是「同一个工具表」："
                "各插件自己 @tool 注册，模型直接看到全部工具名，不需要桥接"
            ),
        }

    @tool(
        "invoke_plugin_tool",
        "调用其他插件的 LLM 工具。**当前宿主没有这个通道**，调用会返回 "
        "error_kind=no_tool_dispatch_action。Jarvis 的工具本来就同表暴露给模型，"
        "直接用工具名调用即可，不需要经过本工具。",
        {
            "type": "object",
            "properties": {
                "tool_name": {"type": "string", "description": "要调用的工具名"},
                "args": {
                    "type": "string",
                    "description": "工具参数的 JSON 对象字符串；无参数传空字符串",
                },
            },
            "required": ["tool_name"],
        },
    )
    async def invoke_tool_tool(self, args):
        tool_name = str(args.get("tool_name") or "").strip()
        if not tool_name:
            return {"ok": False, "error_kind": "missing_tool_name", "error": "缺少 tool_name 参数"}
        raw_args = str(args.get("args") or "").strip()
        parsed: Any = {}
        if raw_args:
            try:
                parsed = json.loads(raw_args)
            except json.JSONDecodeError:
                return {
                    "ok": False,
                    "error_kind": "bad_args_json",
                    "error": 'args 必须是合法 JSON 对象，例如 {"channel":"x"}',
                }
            if not isinstance(parsed, Mapping):
                return {"ok": False, "error_kind": "bad_args_type", "error": "args 必须是 JSON 对象"}
        return {
            "ok": False,
            "error_kind": "no_tool_dispatch_action",
            "error": (
                "Jarvis 没有「插件调用其他插件工具」的通道；"
                f"CATALOG 里没有 {MISSING_TOOL_ACTION}"
            ),
            "action": MISSING_TOOL_ACTION,
            "in_catalog": platform_api.known_any(MISSING_TOOL_ACTION),
            "requested": {"tool": tool_name, "args": dict(parsed)},
            "workaround": (
                "工具表在 Jarvis 里是共享的：模型可以直接按工具名调用，"
                "不需要 invoke_plugin_tool 这一层转发"
            ),
        }

    @tool(
        "ai_bridge_status",
        "查看 AI 插件调用桥的状态与能力缺口：命令数、被挡下的命令及原因、"
        "分发动作是否可用、需要宿主补什么。命令调不通时先调它。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def status_tool(self, args):
        await self.ensure_index()
        available = self.available_commands()
        return {
            "ok": True,
            "plugin_id": PLUGIN_ID,
            "version": VERSION,
            "enabled": self.enabled,
            "mode": self.mode,
            "run_as_bot": self.run_as_bot,
            "max_exec_time": self.max_exec_time,
            "include_aliases": self.include_aliases,
            "commands": {
                "total_in_index": len(self._index),
                "available": len(available),
                "names": available,
                "blocked": self.blocked_summary(),
                "index_error": self._index_error,
            },
            "actions": {
                "list_commands": {
                    "action": COMMAND_LIST_ACTION,
                    "in_catalog": platform_api.known_any(COMMAND_LIST_ACTION),
                    "client_supports": platform_api.supports(COMMAND_LIST_ACTION),
                },
                "dispatch": {
                    "action": DISPATCH_ACTION,
                    "in_catalog": platform_api.known_any(DISPATCH_ACTION),
                    "client_supports": platform_api.supports(DISPATCH_ACTION),
                    "required_params": list(platform_api.spec_any(DISPATCH_ACTION).params),
                    "note": "动作在目录里，但需要适配器实现；私聊没有等价通道",
                },
                "tool_dispatch": {
                    "action": MISSING_TOOL_ACTION,
                    "in_catalog": platform_api.known_any(MISSING_TOOL_ACTION),
                },
            },
            "dispatches": self.dispatches,
            "last_dispatch": self.last_dispatch,
            "capability_gap": {
                "command_dispatcher": not platform_api.supports(DISPATCH_ACTION),
                "tool_dispatch": not platform_api.known_any(MISSING_TOOL_ACTION),
                "permission_bypass": (
                    "run_as_bot 只是身份诉求："
                    f"{DISPATCH_ACTION} 参数里没有身份字段，插件无法强制绕过发送者权限"
                ),
                "private_chat": f"{DISPATCH_ACTION} 的 group_id 必填，私聊无等价动作",
            },
        }


# ---------------------------------------------------------------------------
# 兼容：原文的 `_SELF_TOOL_NAMES`
# ---------------------------------------------------------------------------

SELF_TOOL_NAMES: frozenset[str] = frozenset(
    {"invoke_plugin_command", "list_plugin_commands", "invoke_plugin_tool", "list_plugin_tools"}
)
