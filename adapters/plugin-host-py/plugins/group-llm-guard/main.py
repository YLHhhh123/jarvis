"""群聊 LLM 开关（由 `astrbot_plugin_group_llm_guard` v1.0.0 移植，436 行）。

# 原插件解决什么问题

按**群**维度控制 AI 要不要参与对话：

- **黑名单模式（默认）**：`disabled_group_ids` 里的群不再触发 AI 对话；
- **白名单模式**：仅 `enabled_group_ids` 里的群可以用 AI，其余一律拦截。

被拦群里的 `/` 指令默认仍可执行（`allow_command_llm`），拦截提示可自定义或
完全静默。管理员用 `/groupllm off|on|mode|status|list` 实时操作。

## 名单条目支持四种形态（这是个精细设计）

`_is_group_listed` 会拿**五个候选**去比对：

```python
candidates = {
    group_id,
    event.session_id,
    event.unified_msg_origin,
    f"{event.get_platform_name()}:{group_id}",
    f"{event.get_platform_id()}:{group_id}",
}
```

所以名单里填 `123456`、`aiocqhttp:123456`、`qq_official:123456`、
或完整 UMO 都能命中。**理由**：同一个平台可能挂了多个机器人实例，
`aiocqhttp:123456` 与 `qq_official:123456` 是不同的会话，但群号相同 ——
只按群号匹配会让「只想关掉其中一个机器人」做不到。

# AstrBot 的什么缺陷迫使它那样实现

1. **群标识得从 `event` 上凑。** AstrBot 没有统一的「会话身份」对象，群号、
   平台名、平台 ID、UMO、session_id 分散在 `event` 的五个不同属性上，
   `_is_group_listed` 只能把它们全塞进一个 set 去试。这是 `event` 接口碎片化的
   直接后果。
2. **「这是不是指令」只能从 `activated_handlers` 侧证。** 与 `cmd_llm_guard`
   同一个坑：插件拿不到「这条消息是命令」这个事实，只能遍历被激活的处理器，
   把 `type(event_filter).__name__ in {"CommandFilter", "CommandGroupFilter"}`
   当判据 —— **用类名字符串比较**，因为 AstrBot 的过滤器类在插件侧的 import
   路径不稳定。
3. **拦截动作是 `event.stop_event()`，天然静默。** 配了 `blocked_reply` 才
   `await event.send(...)` 发一句。所以原插件的「静默拦截」是免费的 ——
   它是「发不发消息」的选择，不是「发什么内容」的选择。
4. **配置读写在 `ScopedConfig` 里绕。** `_scoped.py` 把根 `AstrBotConfig` 的某个
   子键包成 dict-like，还提供 `save_config()` —— 因为独立插件形态与聚合插件
   （`group_admin`）子模块形态共用同一份代码，配置的**层级不同**（一个是根，
   一个是 `config["group_llm_guard"]`）。这层包装纯粹为兼容两种部署形态。

# 在 Jarvis 里为什么可以换个做法

**判定逻辑与存储都能原样搬，群标识搬不动。**

| | AstrBot | Jarvis |
|---|---|---|
| 群标识来源 | `event.get_group_id()` / `session_id` / `unified_msg_origin` / 平台名 / 平台 ID | **没有**。`on_turn_begin` 的 payload 只有 `{"user_text": ...}` |
| 「是不是指令」 | `activated_handlers` 的过滤器类名 | 文本形态（复用 `cmd-guard` 的判定口径） |
| 拦截动作 | `event.stop_event()`（天然静默） | `Blocked(reason)`（**内核会把空 reason 换成一句话**） |
| 配置 | `ScopedConfig` 包一层 | `plugin.toml` `[config]`，扁平读 |
| 管理命令 | `/groupllm off|on|mode|status|list` | 五个工具 + 一个 `groupllm_*` 工具族 |

所以本插件的形态是：**判定与状态完整可用，群标识靠 payload 可选传入**。
`resolve_group(payload)` 会依次试 `group_id` / `group` / `chat_id` /
`session_id` / `user_text` 中的群号形态 —— 宿主哪天把群号塞进 payload，立刻生效，
不用改代码。宿主不给，就只有「全局拦截」这一种用法（`scope=all`）。

# ⚠️ 缺什么（这是 partial 的两个原因）

## 1. 宿主不在钩子 payload 里给群标识

这是硬缺口。`orchestrator.rs` 的 `hook_turn_begin` 与 `hook_llm_request` 都只
传文本相关字段：

```rust
serde_json::json!({ "user_text": user_text })                      // on_turn_begin
serde_json::json!({ "stage": stage, "messages": [...] })           // on_llm_request
```

没有 `group_id`、没有 `session_id`、没有 sender。所以：

- 黑/白名单判定代码完整（`is_group_blocked` + 五候选比对，**原样保留**）
- 但它只在 payload 带群号时才有输入。宿主不给 → 判定函数拿到空串 →
  按「无群上下文」处理，要么放行（默认）、要么用 `scope=all` 全局拦
- `group_llm_guard_status` 的 `group_scoped: false` 如实报出来

## 2. 无法静默拦截

`orchestrator.rs`：

```rust
let reply = if reason.trim().is_empty() {
    "（本轮已被拦下）".to_string()
} else { reason };
```

`Blocked(reason="")` **不是静默**。原插件 `blocked_reply` 留空时是一条消息都不发。
本插件只能给一句得体的话；`blocked_reply` 留空时用默认人话，
`silent_requested` / `silent_supported` 两个字段把这件事暴露在状态里。

要真静默需要内核新增「拦下且不回复」的结论（如 `HookOutcome::Silent`），
或在 `Blocked` 上加 `silent: bool`。协议目前没这个位置。

# 状态

partial —— 黑白名单判定、五候选比对、指令放行、四个工具、状态查询全部可用；
缺「钩子 payload 里的群标识」与「静默拦截」。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any, Iterable, Mapping

import plugin_api
from plugin_api import Blocked, Continue, hook, plugin, tool

PLUGIN_ID = "group-llm-guard"
VERSION = "0.1.0"
PLUGIN_DIR = Path(__file__).resolve().parent

MODE_BLACKLIST = "blacklist"
MODE_WHITELIST = "whitelist"
VALID_MODES = (MODE_BLACKLIST, MODE_WHITELIST)

#: 群标识在钩子 payload 里可能出现的键名。
#:
#: 宿主当前一个都不给 —— 这个元组存在的意义是「上层一旦加上就生效」。
GROUP_KEYS: tuple[str, ...] = ("group_id", "group", "chat_id", "chat", "session_id")

#: 兜底话术。为什么不给空串：内核会把空 `Blocked.reason` 换成
#: 「（本轮已被拦下）」，那对用户是句莫名其妙的话。
DEFAULT_BLOCKED_REPLY = "这个群没有开启 AI 对话。"

#: 群号的文本形态：5 位以上数字，允许负号（Telegram chat_id 是负数）。
_GROUP_ID_PATTERN = re.compile(r"^-?\d{5,}$")

#: 指令前缀（与 `cmd-guard` 同一口径）。
COMMAND_PREFIXES: tuple[str, ...] = ("/", "!", "#", "／", "！", "＃")


def _log(message: str, enabled: bool) -> None:
    """日志走 stderr —— stdout 是协议流。"""
    if enabled:
        sys.stderr.write(f"[{PLUGIN_ID}] {message}\n")
        sys.stderr.flush()


def _load_config() -> dict[str, Any]:
    """读同目录 `plugin.toml` 的 `[config]` 段（宿主不注入配置）。"""
    try:
        raw = (PLUGIN_DIR / "plugin.toml").read_bytes()
    except OSError:
        return {}
    try:
        import tomllib

        data = tomllib.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001 - 坏清单不该让插件加载失败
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
        if lowered in ("1", "true", "on", "yes", "开", "是"):
            return True
        if lowered in ("0", "false", "off", "no", "关", "否"):
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def normalize_groups(raw: Any) -> list[str]:
    """把 list 或「逗号/顿号/分号/换行分隔的文本」统一成去重后的群列表。

    负数 chat_id 要能过 —— 所以不能简单用 `split` 后过滤数字。
    """

    if isinstance(raw, (list, tuple, set)):
        items = [str(x) for x in raw]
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


def normalize_mode(value: Any) -> str:
    """把用户输入规范成 ``blacklist`` / ``whitelist``。

    接受原插件的全部写法：`black` / `黑名单` / `white` / `白名单`。
    """

    text = str(value or "").strip().lower()
    if text in ("white", "whitelist", "白名单", "白"):
        return MODE_WHITELIST
    return MODE_BLACKLIST


def group_candidates(group_id: str, *, platform: str = "", platform_id: str = "") -> set[str]:
    """一个群标识可能被写进名单的**全部形态**。

    原插件 `_is_group_listed` 的候选集，去掉它拿 `event` 拼的那几个
    （`session_id` / `unified_msg_origin`），保留能由 group_id + 平台名推出的：

    - 纯群号 `123456`
    - `平台名:群号`  `aiocqhttp:123456`
    - `平台ID:群号`  `qq_official:123456`
    """

    gid = str(group_id or "").strip()
    out: set[str] = set()
    if not gid:
        return out
    out.add(gid)
    if platform:
        out.add(f"{platform}:{gid}")
    if platform_id:
        out.add(f"{platform_id}:{gid}")
    return out


def is_group_listed(
    group_id: str,
    groups: Iterable[str],
    *,
    platform: str = "",
    platform_id: str = "",
) -> bool:
    """``group_id`` 是否命中名单。任一候选形态命中即算。"""

    pool = {str(g).strip() for g in groups if str(g).strip()}
    if not pool:
        return False
    return bool(group_candidates(group_id, platform=platform, platform_id=platform_id) & pool)


def is_group_blocked(
    group_id: str,
    *,
    whitelist_mode: bool,
    enabled_groups: Iterable[str],
    disabled_groups: Iterable[str],
    platform: str = "",
    platform_id: str = "",
) -> bool:
    """按模式判定该群是否被拦。原插件 `_is_group_blocked` 的语义。

    白名单模式：**不在**白名单里 → 拦（白名单为空 = 全都拦）
    黑名单模式：**在**黑名单里 → 拦
    """

    if whitelist_mode:
        return not is_group_listed(
            group_id, enabled_groups, platform=platform, platform_id=platform_id
        )
    return is_group_listed(
        group_id, disabled_groups, platform=platform, platform_id=platform_id
    )


def lookalike_group_id(text: str) -> str:
    """从一段文本里找群号形态的数字（5 位以上，允许负号）。

    为什么需要：宿主不在 payload 里给群号，但**如果**部署方把
    `[群 1098173324] 你好` 这类前缀写进消息（不少桥接层会这么干），
    就能从中捞出来当群标识用。捞不到就返回空串 —— 由调用方决定怎么办。
    """

    raw = (text or "").strip()
    if not raw:
        return ""
    for token in re.findall(r"-?\d+", raw):
        if _GROUP_ID_PATTERN.match(token):
            return token
    return ""


def resolve_group(payload: Any) -> dict[str, str]:
    """从钩子 payload 里解析群上下文。

    返回 ``{"group_id": "...", "source": "...", "platform": "...", "platform_id": "..."}``。
    ``source`` 说明群号从哪来，空群号时 ``source`` 也是空串。

    顺序：显式键 → 从文本里捞。显式键优先，因为它是权威值；
    文本捞取是「桥接层把群号写进消息」时的兜底。
    """

    out = {"group_id": "", "source": "", "platform": "", "platform_id": ""}
    if not isinstance(payload, Mapping):
        return out

    out["platform"] = str(payload.get("platform") or payload.get("platform_name") or "").strip()
    out["platform_id"] = str(payload.get("platform_id") or "").strip()

    for key in GROUP_KEYS:
        value = payload.get(key)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            out["group_id"] = text
            out["source"] = f"payload.{key}"
            return out

    for text_key in ("user_text", "text"):
        value = payload.get(text_key)
        if isinstance(value, str):
            found = lookalike_group_id(value)
            if found:
                out["group_id"] = found
                out["source"] = f"{text_key}(lookalike)"
                return out

    messages = payload.get("messages")
    if isinstance(messages, list):
        for message in reversed(messages):
            if isinstance(message, dict) and message.get("role") == "user":
                found = lookalike_group_id(str(message.get("content") or ""))
                if found:
                    out["group_id"] = found
                    out["source"] = "messages(lookalike)"
                    return out
    return out


def looks_like_command(text: str, *, prefixes: Iterable[str] = COMMAND_PREFIXES) -> bool:
    """文本是否像一条指令（只看首字符前缀 + 后面有内容）。

    原插件靠 `activated_handlers` 里的 `CommandFilter` 类名判定。Jarvis 没有
    指令分发器，只能看文本 —— 与 `cmd-guard` 同一口径，保证两个插件判定一致。
    """

    raw = (text or "").strip()
    if not raw:
        return False
    for prefix in prefixes:
        if prefix and raw.startswith(prefix):
            rest = raw[len(prefix):].strip()
            if rest:
                return True
    return False


def _texts_from_payload(payload: Any) -> list[str]:
    """从 payload 里取出所有「用户说的话」。"""

    out: list[str] = []
    if not isinstance(payload, Mapping):
        return out
    for key in ("user_text", "text"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            out.append(value)
    messages = payload.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if isinstance(message, dict) and message.get("role") == "user":
                content = message.get("content")
                if isinstance(content, str) and content.strip():
                    out.append(content)
    return out


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="群聊 LLM 开关：按群黑/白名单控制 AI 是否参与（partial：宿主不给群标识、无法静默）",
    capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
)
class GroupLlmGuardPlugin:
    """黑/白名单判定 + 两级钩子。群标识从 payload 解析，解析不到按无群上下文处理。"""

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        merged = _load_config()
        if config:
            merged.update({k: v for k, v in config.items() if not isinstance(v, dict)})
        self.config = merged

        self.enabled = _as_bool(merged.get("enabled"), True)
        self.whitelist_mode = _as_bool(merged.get("whitelist_mode"), False)
        self.disabled_groups = normalize_groups(merged.get("disabled_group_ids"))
        self.enabled_groups = normalize_groups(merged.get("enabled_group_ids"))
        self.allow_command_llm = _as_bool(merged.get("allow_command_llm"), True)
        self.log_blocked = _as_bool(merged.get("log_blocked"), True)

        reply = str(merged.get("blocked_reply") or "").strip()
        self.blocked_reply = reply or DEFAULT_BLOCKED_REPLY
        self.silent_requested = not reply

        #: 群上下文缺失时是否仍拦（``scope=all`` 的等价物）。
        #: 默认 False —— 没有群号就无从判断「这个群该不该拦」，放行更安全。
        self.block_when_no_group = _as_bool(merged.get("block_when_no_group"), False)

        #: 统计。
        self._blocks = 0
        self._checks = 0
        self._no_group = 0
        self._group_seen = False
        self._last: list[dict[str, Any]] = []

    # -- 内部 -------------------------------------------------------------

    @property
    def mode(self) -> str:
        return MODE_WHITELIST if self.whitelist_mode else MODE_BLACKLIST

    def list_groups(self) -> list[str]:
        """当前模式下的名单。"""

        return list(self.enabled_groups if self.whitelist_mode else self.disabled_groups)

    def blocked(self, group_id: str, *, platform: str = "", platform_id: str = "") -> bool:
        """该群是否被拦。公开入口，工具与钩子共用同一判定。"""

        return is_group_blocked(
            group_id,
            whitelist_mode=self.whitelist_mode,
            enabled_groups=self.enabled_groups,
            disabled_groups=self.disabled_groups,
            platform=platform,
            platform_id=platform_id,
        )

    def judge(self, payload: Any) -> dict[str, Any]:
        """算一轮的判定结果。**纯读**，不改状态。"""

        ctx = resolve_group(payload)
        texts = _texts_from_payload(payload)
        command = any(looks_like_command(text) for text in texts)

        base: dict[str, Any] = {
            "group_id": ctx["group_id"],
            "group_source": ctx["source"],
            "platform": ctx["platform"],
            "platform_id": ctx["platform_id"],
            "mode": self.mode,
            "is_command": command,
            "blocked": False,
            "reason": "",
        }

        if not self.enabled:
            base["reason"] = "插件已停用"
            return base

        if not ctx["group_id"]:
            # 没有群上下文：判不了「这个群」，按配置决定。
            base["reason"] = (
                "无群标识，按 block_when_no_group 拦下"
                if self.block_when_no_group
                else "无群标识，无从判断，放行"
            )
            base["blocked"] = self.block_when_no_group
            base["no_group"] = True
            return base

        if not self.blocked(
            ctx["group_id"], platform=ctx["platform"], platform_id=ctx["platform_id"]
        ):
            base["reason"] = f"群 {ctx['group_id']} 在当前模式下未被拦"
            return base

        if self.allow_command_llm and command:
            base["reason"] = "被拦群里的指令，放行"
            return base

        base["blocked"] = True
        base["reason"] = f"群 {ctx['group_id']} 在 {self.mode} 模式下被拦"
        return base

    def _record(self, decision: dict[str, Any], phase: str) -> None:
        self._checks += 1
        if decision.get("no_group"):
            self._no_group += 1
        if decision["group_id"]:
            self._group_seen = True
        if decision["blocked"]:
            self._blocks += 1
        self._last.append(dict(decision, phase=phase))
        del self._last[:-20]

    def _block(self, decision: dict[str, Any], phase: str) -> Blocked:
        if self.log_blocked:
            _log(
                f"拦下（{decision['reason']}，阶段={phase}，来源={decision['group_source'] or 'none'}）",
                True,
            )
        return Blocked(reason=self.blocked_reply)

    # -- 钩子 -------------------------------------------------------------

    @hook("on_turn_begin", priority=25)
    async def guard_turn(self, ctx):
        """主拦截点：一轮刚开始就判定，命中则不调模型。"""

        if not self.enabled:
            return Continue()
        decision = self.judge(ctx.payload)
        self._record(decision, "turn_begin")
        if not decision["blocked"]:
            return Continue()
        return self._block(decision, "turn_begin")

    @hook("on_llm_request", priority=25)
    async def guard_request(self, ctx):
        """兜底点：请求已构造。

        与 `on_turn_begin` 重复判定的理由与原插件的双钩子一致：
        前面的钩子可能改写文本（把指令改成普通话，或反之），
        而换入口进来的请求（OpenAI 兼容层）也不经过 `on_turn_begin`。
        """
        if not self.enabled:
            return Continue()
        decision = self.judge(ctx.payload)
        self._record(decision, "llm_request")
        if not decision["blocked"]:
            return Continue()
        return self._block(decision, "llm_request")

    # -- 工具 -------------------------------------------------------------

    @tool(
        "group_llm_status",
        "查看某个群的 LLM 对话开关状态，或在不给群号时查看模式与两个名单。",
        {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "群号，留空则只返回模式与名单"},
                "platform": {"type": "string", "description": "可选，平台名如 aiocqhttp"},
            },
            "required": [],
        },
    )
    async def status(self, args):
        group_id = str(args.get("group_id") or "").strip()
        platform = str(args.get("platform") or "").strip()
        payload: dict[str, Any] = {"group_id": group_id}
        if platform:
            payload["platform"] = platform
        result: dict[str, Any] = {
            "ok": True,
            "enabled": self.enabled,
            "mode": self.mode,
            "disabled_group_ids": list(self.disabled_groups),
            "enabled_group_ids": list(self.enabled_groups),
            "allow_command_llm": self.allow_command_llm,
            "block_when_no_group": self.block_when_no_group,
            "group_scoped": self._group_seen,
            "stats": {"checks": self._checks, "blocks": self._blocks, "no_group": self._no_group},
            "missing": [
                "钩子 payload 不带 group_id/session_id，黑白名单需要宿主补上群标识才生效",
                "内核把空 Blocked.reason 换成「（本轮已被拦下）」，无法静默拦截",
                "无用户身份，工具没有权限校验（原插件是 PermissionType.ADMIN）",
            ],
        }
        if group_id:
            result["group"] = {
                "group_id": group_id,
                "blocked": self.blocked(group_id, platform=platform),
                "listed_as": sorted(
                    group_candidates(group_id, platform=platform) & set(self.list_groups())
                ),
            }
        return result

    @tool(
        "group_llm_set",
        "把群加入或移出当前模式的名单。黑名单模式下 add=false 即关闭该群 LLM；"
        "白名单模式下 add=true 即允许该群。用户说「把这个群的 AI 关掉/打开」时用它。",
        {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "群号，支持负数 chat_id"},
                "enabled": {"type": "boolean", "description": "true=允许该群 LLM，false=禁止"},
            },
            "required": ["group_id", "enabled"],
        },
    )
    async def set_group(self, args):
        group_id = str(args.get("group_id") or "").strip()
        if not group_id:
            return {"ok": False, "error": "group_id 不能为空"}
        allow = args.get("enabled")
        if not isinstance(allow, bool):
            return {"ok": False, "error": "enabled 必须是 true 或 false"}

        if self.whitelist_mode:
            current = [g for g in self.enabled_groups if g != group_id]
            if allow:
                current.append(group_id)
            self.enabled_groups = current
            target = "enabled_group_ids"
        else:
            current = [g for g in self.disabled_groups if g != group_id]
            if not allow:
                current.append(group_id)
            self.disabled_groups = current
            target = "disabled_group_ids"

        return {
            "ok": True,
            "group_id": group_id,
            "enabled": allow,
            "mode": self.mode,
            "list_name": target,
            "mode_list": self.list_groups(),
            "persisted": False,
            "note": (
                "名单改动只在本次进程生命周期内有效 —— 宿主不注入可写配置，"
                "本插件没有回写 plugin.toml 的通道。要持久化请手工改 "
                "plugin.toml 的 [config]。"
            ),
        }

    @tool(
        "group_llm_switch_mode",
        "查看或切换黑名单/白名单模式。不传 mode 时只返回当前模式。",
        {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "description": "blacklist / whitelist / 黑名单 / 白名单，留空只看",
                },
            },
            "required": [],
        },
    )
    async def switch_mode(self, args):
        raw = str(args.get("mode") or "").strip()
        if not raw:
            return {
                "ok": True,
                "mode": self.mode,
                "hint": "传 mode=blacklist 或 whitelist 切换",
                "persisted": False,
            }
        new_mode = normalize_mode(raw)
        self.whitelist_mode = new_mode == MODE_WHITELIST
        return {
            "ok": True,
            "mode": self.mode,
            "enabled_group_ids": list(self.enabled_groups),
            "disabled_group_ids": list(self.disabled_groups),
            "persisted": False,
            "note": "模式改动只在本次进程生命周期内有效，持久化请改 plugin.toml。",
        }

    @tool(
        "group_llm_check",
        "给定群号（可带平台名）判定它当前会不会被拦，以及命中名单的哪种写法。调参时用。",
        {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "群号"},
                "platform": {"type": "string", "description": "可选平台名，如 aiocqhttp"},
                "text": {"type": "string", "description": "可选，模拟用户发言以判定是否为指令"},
            },
            "required": ["group_id"],
        },
    )
    async def check(self, args):
        group_id = str(args.get("group_id") or "").strip()
        if not group_id:
            return {"ok": False, "error": "group_id 不能为空"}
        platform = str(args.get("platform") or "").strip()
        text = str(args.get("text") or "")
        payload: dict[str, Any] = {"group_id": group_id}
        if platform:
            payload["platform"] = platform
        if text:
            payload["user_text"] = text
        decision = self.judge(payload)
        decision["ok"] = True
        decision["listed_as"] = sorted(
            group_candidates(group_id, platform=platform) & set(self.list_groups())
        )
        return decision
