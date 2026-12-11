"""屏蔽指定对象（由 `astrbot_plugin_ignore_user` v2.1.0 移植，540 行）。

# 原插件解决什么问题

对指定对象**停止处理任何行为** —— 指令、AI 对话、其它插件 handler 一律不执行。

两个维度，任一命中即生效：

| 维度 | 名单 | 管理命令 |
|---|---|---|
| 用户 | `ignore_list`（QQ 号 / 平台 openid） | `/忽略QQ`、`/取消忽略QQ` |
| 群聊 | `group_list`（群号 / chat_id，支持负数） | `/忽略群`、`/取消忽略群` |

两档强度：

| mode | 效果 |
|---|---|
| `full`（默认） | 停止处理任何行为（指令 + LLM + 其它 handler + 出站回复全部阻断） |
| `chat` | 仅阻断 AI 对话；指令与其它插件功能照常 |

两个范围：

| scope | 效果 |
|---|---|
| `user`（默认） | 仅名单内对象 |
| `all` | **全局静默 / 停机模式**：对**所有**消息生效 |

名单与开关存在插件目录的 `ignore_list.json`，**按 mtime 热加载**，直接改文件即时
生效 —— 这是「完全不例外」策略下的唯一自救通道：把管理员自己加进名单而被锁死时，
编辑 JSON 即可恢复，不用重启。

# AstrBot 的什么缺陷迫使它那样实现

原版的「**三层拦截**」是被内核结构逼出来的：

1. **层1 事件级（主）**：`event_message_type(ALL, priority=maxsize-2)` 的超高优先级
   handler，命中即 `stop_event()`。之所以要 `maxsize-2` 这么大：内核
   `star_handler.py` 按 `-priority` 降序排序，而 `star_request.py` 在**执行每个
   handler 前**检查 `if event.is_stopped(): break`。所以只有排到最前面，才能让
   后续**所有** handler（含命令处理器）都被跳过。这是「靠排序抢第一」的做法。
2. **层2 LLM 兜底**：`on_waiting_llm_request` + `on_llm_request` 双钩子，
   `priority=1_000_000`。层1 若被别的插件抢先发出回复，这一层还能挡住 LLM。
3. **层3 出站兜底**：`on_decorating_result` 清空 `result.chain` 并 `stop_event()`，
   防止优先级更高的插件抢跑发出回复。
4. **命令名从 `activated_handlers` 抠。** `_activated_commands` 遍历被激活的处理器，
   读 `CommandFilter.command_name` / `CommandGroupFilter.group_name` —— 因为插件
   拿不到「这条消息命中了哪些命令」这个事实，只能从过滤器对象上反查。这也是
   `_ESCAPE_COMMANDS = {"全局静默", "忽略开关"}` 能按命令名豁免的唯一途径。
5. **QQ 号要从消息组件里抠。** `_extract_qq` 优先读 `At` 组件，再正则抠
   `<@openid>` 与五位以上数字 —— 因为 QQ 官方通道的「@别人」不是 `At` 段，
   而是正文里的 `<@openid>` 纯文本。

三层 + 双钩子的本质是「**同一个判定在不同时机重复执行**」，赌的是「总有一层能赶上」。

# 在 Jarvis 里为什么可以换个做法

Jarvis 没有 handler 流水线、没有 `stop_event`、没有 `activated_handlers`、
没有 `At` 组件，也没有「装饰结果」这个阶段。**层1 与层3 赖以存在的基础都不在了。**

所以映射关系是：

| 原层 | AstrBot 机制 | Jarvis 对应 | 状态 |
|---|---|---|---|
| 层1 事件级 | 最高 priority handler + `stop_event()` | `on_turn_begin` 的 `Blocked`（内核直接 return，不调模型） | ✅ 等效 |
| 层2 LLM 兜底 | `on_waiting_llm_request` + `on_llm_request` | `on_llm_request` 的 `Blocked` | ✅ 等效 |
| 层3 出站兜底 | `on_decorating_result` 清空消息链 | `on_llm_response` 把 `text` 改成空串 | ⚠️ 近似 |

层3 只能**近似**：`hook_llm_response` 的 `Modified{text}` 会被内核原样采用，所以
`text=""` 是最接近「不发」的手段。但适配器会不会把空串当成一条空消息发出去，
取决于适配器实现 —— 宿主没有「不发」这个结论（见下）。

热加载、名单语义、模式与范围、自救豁免全部保留，因为它们是纯逻辑。

# ⚠️ 缺什么（这是 partial 的三个原因）

## 1. 宿主不在钩子 payload 里给发送者与群标识

`orchestrator.rs` 传给钩子的只有文本：

```rust
serde_json::json!({ "user_text": user_text })                 // on_turn_begin
serde_json::json!({ "stage": stage, "messages": [...] })      // on_llm_request
serde_json::json!({ "text": text, "user_text": user_text })   // on_llm_response
```

**没有 `sender_id`、没有 `group_id`、没有 `session_id`。** 这是本插件最核心的缺口：

- `ignore_list`（用户维度）**完全没法用** —— 判定需要「谁发的」，而这个信息在
  宿主侧就丢了。从消息文本里抠自己的 QQ 号是无意义的（用户不会在消息里写自己的号）。
- `group_list`（群维度）**用不了** —— 同样的原因。只能靠桥接层把群号写进文本
  （`[群 1098173324] 你好`），那属于兜底，不是可靠通杀。
- `scope=all`（全局静默）**完全可用** —— 它不需要任何身份信息。

代码里留了 `identity_from(payload)`：依次试 `sender_id` / `user_id` / `sender` /
`author` / `uid` / `qq` 六个键名，以及 `group_id` / `group` / `chat_id` /
`chat` / `session_id` 五个群键名。宿主哪天补上，**立刻生效，不用改插件**。
`ignore_user_status` 的 `identity_available` 字段如实报当前有没有拿到。

## 2. 无法真正「不发消息」

原插件层3 的做法是 `result.chain = []` + `stop_event()` —— 一条消息都不发。
Jarvis 的 `on_llm_response` 三个结论：

- `Continue` → 原样发
- `Modified{text}` → 用新文本发（`text=""` 最接近「不发」，但可能变成一条空消息）
- `Blocked{reason}` → **用 reason 替换回复**（一定会发出去）

所以「彻底静默」在协议层没有位置。本插件用 `Modified{text=""}` 逼近，并在
状态里报 `silent_supported: false`。要真静默需要内核支持「丢弃回复」。

## 3. 无法阻断「指令」与「其它插件」

原插件 `full` 模式连**指令**都不执行，靠的是层1 的 `stop_event()` 让内核在
执行每个 handler 前 `break`。Jarvis 没有 handler 分发器（`cmd-guard` 的 README
也记了这条），所以：

- `full` 在 Jarvis 里的实际语义是「**不让这一轮进入 AI**」
- 「指令不执行」无从谈起 —— 没有东西会执行指令
- 「其它插件 handler 不执行」也无从谈起 —— 插件只在四个钩子上被调用，
  本插件只能影响**自己**在这四个钩子上的结论，不能阻止别的插件被调用

这不是本插件的缺陷，是宿主还没有「插件级调度」这层。要真做到，需要宿主在
调用其它插件前提供一个「这轮被全局屏蔽」的查询入口（类似
`feature-toggle` 的协作式 `is_enabled`）。

# 状态

partial —— 状态存储（热加载/原子写/BOM/解析失败保留）、模式与范围、
`scope=all` 全局静默、自救豁免、三层判定、七个工具全部可用；
缺「发送者与群标识」「真正静默」「指令与其它插件级阻断」。
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Iterable, Mapping

import plugin_api
from plugin_api import Blocked, Continue, Modified, hook, plugin, tool

PLUGIN_ID = "ignore-user"
VERSION = "0.1.0"
PLUGIN_DIR = Path(__file__).resolve().parent

MODE_CHAT = "chat"
MODE_FULL = "full"
SCOPE_USER = "user"
SCOPE_ALL = "all"
VALID_MODES = (MODE_FULL, MODE_CHAT)
VALID_SCOPES = (SCOPE_USER, SCOPE_ALL)

#: 状态文件名（与原插件同名，便于迁移时直接搬文件）。
STATE_FILE = "ignore_list.json"

#: 发送者标识在 payload 里可能出现的键名。
SENDER_KEYS: tuple[str, ...] = ("sender_id", "user_id", "sender", "author", "uid", "qq")

#: 群标识在 payload 里可能出现的键名。
GROUP_KEYS: tuple[str, ...] = ("group_id", "group", "chat_id", "chat", "session_id")

#: 全局静默（`scope=all`）下必须豁免的自救指令名。
#:
#: 原插件 `_ESCAPE_COMMANDS`。停机模式下如果连自救命令都拦，就再也恢复不了 ——
#: 这是「完全不例外」策略唯一必须开的洞。
ESCAPE_COMMANDS: frozenset[str] = frozenset({"全局静默", "忽略开关"})

#: 指令前缀（与 `cmd-guard` / `group-llm-guard` 同一口径）。
COMMAND_PREFIXES: tuple[str, ...] = ("/", "!", "#", "／", "！", "＃")

#: 命中时给用户的话。为什么不给空串：内核会把空 `Blocked.reason` 换成
#: 「（本轮已被拦下）」，反而让被屏蔽的人看到反馈。
DEFAULT_BLOCKED_REPLY = "（静默中）"

#: 群号/QQ 号的文本形态：5 位以上数字，允许负号（Telegram chat_id）。
_ID_PATTERN = re.compile(r"^-?\d{5,}$")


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


def normalize_mode(value: Any) -> str:
    """`full` / `chat`（含中文写法）。原插件 `_norm_mode` 的语义。"""

    text = str(value or "").strip().lower()
    if text in ("chat", "chat_only", "聊天", "仅聊天"):
        return MODE_CHAT
    return MODE_FULL


def normalize_scope(value: Any) -> str:
    """`user` / `all`（含中文写法）。原插件 `_norm_scope` 的语义。"""

    text = str(value or "").strip().lower()
    if text in ("all", "全局", "全部"):
        return SCOPE_ALL
    return SCOPE_USER


def clean_list(raw: Any) -> list[str]:
    """把 list 或分隔文本清洗成去重列表。原插件 `_clean_list` 的加强版。"""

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


def identity_from(payload: Any) -> dict[str, str]:
    """从钩子 payload 里解析发送者与群标识。

    返回 ``{"sender": "...", "sender_source": "...", "group": "...", "group_source": "..."}``。
    宿主当前的 payload 里**两个都没有** —— 所以这两个字段经常是空串，
    调用方必须处理这种情况（见 `judge`）。
    """

    out = {"sender": "", "sender_source": "", "group": "", "group_source": ""}
    if not isinstance(payload, Mapping):
        return out
    for key in SENDER_KEYS:
        value = payload.get(key)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            out["sender"] = text
            out["sender_source"] = f"payload.{key}"
            break
    for key in GROUP_KEYS:
        value = payload.get(key)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            out["group"] = text
            out["group_source"] = f"payload.{key}"
            break
    return out


def group_from_text(text: str) -> str:
    """从一段文本里捞群号形态的数字（5 位以上，允许负号）。

    兜底通路：桥接层常把 `[群 1098173324] ` 这类前缀写进消息。
    捞不到返回空串。
    """

    for token in re.findall(r"-?\d+", text or ""):
        if _ID_PATTERN.match(token):
            return token
    return ""


def lookalike_group_from_payload(payload: Any) -> str:
    """从 payload 的文本字段里捞群号。"""

    if not isinstance(payload, Mapping):
        return ""
    for key in ("user_text", "text"):
        value = payload.get(key)
        if isinstance(value, str):
            found = group_from_text(value)
            if found:
                return found
    messages = payload.get("messages")
    if isinstance(messages, list):
        for message in reversed(messages):
            if isinstance(message, dict) and message.get("role") == "user":
                found = group_from_text(str(message.get("content") or ""))
                if found:
                    return found
    return ""


def command_name(text: str, *, prefixes: Iterable[str] = COMMAND_PREFIXES) -> str:
    """从头像指令的文本里取命令名（不含前缀）。

    原插件靠 `activated_handlers` 里的 `CommandFilter.command_name` 拿命令名。
    Jarvis 没有指令分发器，只能从文本首部解析 —— 与 `cmd-guard` 同一口径，
    这样 `ESCAPE_COMMANDS` 的豁免判定在两个插件里一致。
    """

    raw = (text or "").strip()
    for prefix in prefixes:
        if prefix and raw.startswith(prefix):
            rest = raw[len(prefix):].strip()
            if not rest:
                return ""
            match = re.match(r"[0-9A-Za-z_\u4e00-\u9fff\-]+", rest)
            return match.group(0) if match else ""
    return ""


def texts_in(payload: Any) -> list[str]:
    """payload 里所有「用户说的话」。"""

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


def is_escape(texts: Iterable[str]) -> bool:
    """是否命中自救指令豁免。全局静默下只放行这两条。"""

    for text in texts:
        if command_name(text) in ESCAPE_COMMANDS:
            return True
    return False


class IgnoreState:
    """名单状态。原子写 + mtime 热加载 + BOM 容忍 + 解析失败保留内存状态。

    这四条都是原插件 `_read_data` / `_save_data` 的性质，理由一致：
    这个文件是**被锁死时的唯一自救通道**，任何「读不动就清空」的行为都会
    变成「一改文件人就被永久屏蔽」。
    """

    def __init__(
        self,
        path: Path | str,
        *,
        enabled: bool = True,
        scope: str = SCOPE_USER,
        mode: str = MODE_FULL,
        ignore_list: Iterable[str] = (),
        group_list: Iterable[str] = (),
    ) -> None:
        self.path = Path(path)
        self._default = {
            "enabled": enabled,
            "scope": scope,
            "mode": mode,
            "ignore_list": clean_list(list(ignore_list)),
            "group_list": clean_list(list(group_list)),
        }
        self.enabled = enabled
        self.scope = scope
        self.mode = mode
        self.ignore_set: set[str] = set(self._default["ignore_list"])
        self.ignore_groups: set[str] = set(self._default["group_list"])
        self._sig: Any = object()  # 哨兵：保证首次 refresh 一定执行
        self.load_error = ""
        self.refresh(force=True)

    # -- 磁盘 -------------------------------------------------------------

    def _signature(self):
        try:
            stat = os.stat(self.path)
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size)

    def refresh(self, force: bool = False) -> None:
        """按文件指纹热加载。文件未变时零开销返回。"""

        sig = self._signature()
        if not force and sig == self._sig:
            return
        self._sig = sig

        if sig is None:
            self.enabled = bool(self._default["enabled"])
            self.scope = normalize_scope(self._default["scope"])
            self.mode = normalize_mode(self._default["mode"])
            self.ignore_set = set(self._default["ignore_list"])
            self.ignore_groups = set(self._default["group_list"])
            self.load_error = ""
            return

        try:
            data = json.loads(self.path.read_bytes().decode("utf-8-sig"))
        except Exception as exc:  # noqa: BLE001 - 解析失败沿用内存状态
            self.load_error = f"{type(exc).__name__}: {exc}"
            return
        if not isinstance(data, dict):
            self.load_error = "ignore_list.json 顶层不是对象，已忽略"
            return

        self.load_error = ""
        self.enabled = _as_bool(data.get("enabled"), self._default["enabled"])
        self.scope = normalize_scope(data.get("scope", self._default["scope"]))
        self.mode = normalize_mode(data.get("mode", self._default["mode"]))
        self.ignore_set = set(clean_list(data.get("ignore_list", [])))
        self.ignore_groups = set(clean_list(data.get("group_list", [])))

    def save(self) -> bool:
        """原子写：先写临时文件再 replace，避免半截 JSON。"""

        payload = json.dumps(
            {
                "enabled": self.enabled,
                "scope": self.scope,
                "mode": self.mode,
                "ignore_list": sorted(self.ignore_set),
                "group_list": sorted(self.ignore_groups),
            },
            ensure_ascii=False,
            indent=2,
        )
        tmp = self.path.with_suffix(".json.tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_bytes(payload.encode("utf-8"))
            os.replace(tmp, self.path)
            self._sig = self._signature()
            return True
        except OSError as exc:
            self.load_error = f"写入失败: {exc}"
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return False

    # -- 名单操作 ---------------------------------------------------------

    def add_users(self, ids: Iterable[str]) -> list[str]:
        added = [i for i in clean_list(list(ids)) if i not in self.ignore_set]
        self.ignore_set.update(added)
        if added:
            self.save()
        return added

    def remove_users(self, ids: Iterable[str]) -> list[str]:
        removed = [i for i in clean_list(list(ids)) if i in self.ignore_set]
        for item in removed:
            self.ignore_set.discard(item)
        if removed:
            self.save()
        return removed

    def add_groups(self, ids: Iterable[str]) -> list[str]:
        added = [i for i in clean_list(list(ids)) if i not in self.ignore_groups]
        self.ignore_groups.update(added)
        if added:
            self.save()
        return added

    def remove_groups(self, ids: Iterable[str]) -> list[str]:
        removed = [i for i in clean_list(list(ids)) if i in self.ignore_groups]
        for item in removed:
            self.ignore_groups.discard(item)
        if removed:
            self.save()
        return removed

    def set_enabled(self, enabled: bool) -> bool:
        self.enabled = bool(enabled)
        return self.save()

    def set_mode(self, mode: str) -> bool:
        self.mode = normalize_mode(mode)
        return self.save()

    def set_scope(self, scope: str) -> bool:
        self.scope = normalize_scope(scope)
        return self.save()

    def snapshot(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "scope": self.scope,
            "mode": self.mode,
            "ignore_list": sorted(self.ignore_set),
            "group_list": sorted(self.ignore_groups),
        }


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="屏蔽指定对象：对名单内用户/群停止处理（partial：宿主不给发送者与群标识、无法静默）",
    capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
)
class IgnoreUserPlugin:
    """三层判定的 Jarvis 版：turn_begin / llm_request / llm_response。"""

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        merged = _load_config()
        if config:
            merged.update({k: v for k, v in config.items() if not isinstance(v, dict)})
        self.config = merged

        self.log_blocked = _as_bool(merged.get("log_blocked"), True)

        state_path = Path(str(merged.get("state_path") or "")).expanduser()
        if not str(state_path) or str(state_path) == ".":
            state_path = PLUGIN_DIR / STATE_FILE
        elif not state_path.is_absolute():
            state_path = PLUGIN_DIR / state_path

        self.state = IgnoreState(
            state_path,
            enabled=_as_bool(merged.get("enabled"), True),
            scope=normalize_scope(merged.get("scope", SCOPE_USER)),
            mode=normalize_mode(merged.get("mode", MODE_FULL)),
            ignore_list=clean_list(merged.get("ignore_list")),
            group_list=clean_list(merged.get("group_list")),
        )

        block_reply = str(merged.get("blocked_reply") or "").strip()
        #: 空值不能交给内核 —— 它会被换成「（本轮已被拦下）」。
        self.blocked_reply = block_reply or DEFAULT_BLOCKED_REPLY

        #: 层3 是否用「清空回复文本」逼近静默。关掉则改用 Blocked 说明。
        self.silence_outbound = _as_bool(merged.get("silence_outbound"), True)

        #: 统计。
        self._blocks = 0
        self._outbound = 0
        self._identity_seen = False
        self._last: list[dict[str, Any]] = []

    # -- 内部 -------------------------------------------------------------

    def identity(self, payload: Any) -> dict[str, str]:
        ident = identity_from(payload)
        if not ident["group"]:
            found = lookalike_group_from_payload(payload)
            if found:
                ident["group"] = found
                ident["group_source"] = "text(lookalike)"
        if ident["sender"] or ident["group"]:
            self._identity_seen = True
        return ident

    def matched(self, payload: Any) -> dict[str, Any]:
        """当前这一轮是否命中屏蔽对象。返回判定详情。"""

        self.state.refresh()
        ident = self.identity(payload)
        out: dict[str, Any] = {
            "matched": False,
            "reason": "",
            "mode": self.state.mode,
            "scope": self.state.scope,
            "sender": ident["sender"],
            "sender_source": ident["sender_source"],
            "group": ident["group"],
            "group_source": ident["group_source"],
            "enabled": self.state.enabled,
        }

        if not self.state.enabled:
            out["reason"] = "插件已停用"
            return out

        if self.state.scope == SCOPE_ALL:
            out["matched"] = True
            out["reason"] = "全局静默（scope=all）"
            return out

        if ident["group"] and ident["group"] in self.state.ignore_groups:
            out["matched"] = True
            out["reason"] = f"群 {ident['group']} 在屏蔽名单里"
            return out

        if ident["sender"] and ident["sender"] in self.state.ignore_set:
            out["matched"] = True
            out["reason"] = f"用户 {ident['sender']} 在屏蔽名单里"
            return out

        if not ident["sender"] and not ident["group"]:
            out["reason"] = (
                "拿不到发送者与群标识，用户/群维度的名单无法判定（宿主需在钩子 payload 里补身份）"
            )
            return out

        out["reason"] = "未命中任何名单"
        return out

    def _should_block(self, payload: Any) -> dict[str, Any]:
        """层1/层2 用的判定：命中 + `full` 模式 + 非自救指令。

        `chat` 模式不拦整轮 —— 它只该影响 AI 对话，不影响别的功能。
        原插件 `_should_block` 也是这么写的（`if self.mode != MODE_FULL: return False`），
        但层1 另有分支处理 `chat`（只 `should_call_llm(True)`）。Jarvis 里
        「只影响 AI」正好等价于「不拦整轮」，所以 `chat` 在这里直接放行，
        由 `on_llm_request` / `on_llm_response` 负责。
        """

        decision = self.matched(payload)
        if not decision["matched"]:
            return decision
        if is_escape(texts_in(payload)):
            decision["matched"] = False
            decision["reason"] += "；命中自救指令豁免"
            return decision
        if self.state.mode != MODE_FULL:
            decision["matched"] = False
            decision["reason"] += "；mode=chat 不拦整轮"
            return decision
        return decision

    def _record(self, decision: dict[str, Any], phase: str) -> None:
        self._last.append(dict(decision, phase=phase))
        del self._last[:-20]
        if self.log_blocked:
            _log(
                f"拦截 [{phase}] mode={self.state.mode} scope={self.state.scope} "
                f"sender={decision['sender'] or '(无)'} group={decision['group'] or '(无)'} "
                f"原因={decision['reason']}",
                True,
            )

    # -- 层1：一轮开始，省整轮 --------------------------------------------

    @hook("on_turn_begin", priority=1)
    async def guard_turn(self, ctx):
        """最高优先级：命中即拦，内核一次模型都不调。

        `priority=1`：这是「完全不例外」策略的入口，必须比所有判定类钩子
        （`cmd-guard` 5、`reply-dedup` 10、`feature-toggle` 20、
        `group-llm-guard` 25、`model-switch` 30、`cascade-router` 60）都早 ——
        被屏蔽的人连「这条是不是指令」都不该被判定。
        """
        decision = self._should_block(ctx.payload)
        if not decision["matched"]:
            if self.log_blocked and decision["enabled"] and (decision["sender"] or decision["group"]):
                # 只在拿到身份时记放行日志，否则纯噪音。
                _log(f"放行 [turn_begin] 原因={decision['reason']}", True)
            return Continue()
        self._blocks += 1
        self._record(decision, "turn_begin")
        return Blocked(reason=self.blocked_reply)

    # -- 层2：LLM 兜底 ----------------------------------------------------

    @hook("on_llm_request", priority=1)
    async def guard_request(self, ctx):
        """请求已构造时的兜底。

        存在理由与原插件层2 完全一致：层1 可能被别的钩子改写文本绕开，
        以及换入口进来的请求（OpenAI 兼容层）不经过 `on_turn_begin`。
        """
        decision = self._should_block(ctx.payload)
        if not decision["matched"]:
            return Continue()
        self._blocks += 1
        self._record(decision, "llm_request")
        return Blocked(reason=self.blocked_reply)

    # -- 层3：出站兜底 ----------------------------------------------------

    @hook("on_llm_response", priority=1)
    async def guard_response(self, ctx):
        """出站兜底：命中就把回复文本清空（近似「不发」）。

        为什么不用 `Blocked`：内核会把 `Blocked{reason}` **当作回复发出去**，
        正好与被屏蔽的意图相反 —— 用户会看到一句解释，而不是什么都没有。

        为什么只能说「近似」：协议里没有「丢弃回复」这个结论，
        `text=""` 之后会不会变成一条空消息取决于适配器。
        `ignore_user_status` 的 `silent_supported: false` 如实写明。
        """
        decision = self.matched(ctx.payload)
        if not decision["matched"]:
            return Continue()
        if is_escape(texts_in(ctx.payload)):
            return Continue()

        self._outbound += 1
        self._record(decision, "llm_response")

        if not self.silence_outbound:
            return Blocked(reason=self.blocked_reply)

        payload = dict(ctx.payload) if isinstance(ctx.payload, dict) else {}
        payload["text"] = ""
        return Modified(payload=payload)

    # -- 工具 -------------------------------------------------------------

    @tool(
        "ignore_user_list",
        "查看屏蔽名单：用户表、群表、开关、模式与范围。用户问「谁被屏蔽了」时用它。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def list_ignored(self, args):
        self.state.refresh()
        snap = self.state.snapshot()
        return {
            "ok": True,
            **snap,
            "user_count": len(snap["ignore_list"]),
            "group_count": len(snap["group_list"]),
            "state_path": str(self.state.path),
            "load_error": self.state.load_error,
        }

    @tool(
        "ignore_user_add",
        "把用户或群加入屏蔽名单。target=user 时 ids 填用户号；target=group 时填群号（支持负数）。"
        "用户说「屏蔽这个人 / 把这个群静音」时用它。",
        {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "user（默认）或 group"},
                "ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "要屏蔽的号，可多个",
                },
            },
            "required": ["ids"],
        },
    )
    async def add(self, args):
        ids = clean_list(args.get("ids"))
        if not ids:
            return {"ok": False, "error": "ids 不能为空"}
        target = str(args.get("target") or "user").strip().lower()
        if target == "group":
            added = self.state.add_groups(ids)
            total = len(self.state.ignore_groups)
        elif target == "user":
            added = self.state.add_users(ids)
            total = len(self.state.ignore_set)
        else:
            return {"ok": False, "error": "target 只能是 user 或 group"}
        return {
            "ok": True,
            "target": target,
            "added": added,
            "skipped": [i for i in ids if i not in added],
            "total": total,
            "load_error": self.state.load_error,
        }

    @tool(
        "ignore_user_remove",
        "把用户或群移出屏蔽名单。target=user 或 group。用户说「解除屏蔽 / 解除静音」时用它。",
        {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "user（默认）或 group"},
                "ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "要解除的号，可多个",
                },
            },
            "required": ["ids"],
        },
    )
    async def remove(self, args):
        ids = clean_list(args.get("ids"))
        if not ids:
            return {"ok": False, "error": "ids 不能为空"}
        target = str(args.get("target") or "user").strip().lower()
        if target == "group":
            removed = self.state.remove_groups(ids)
            total = len(self.state.ignore_groups)
        elif target == "user":
            removed = self.state.remove_users(ids)
            total = len(self.state.ignore_set)
        else:
            return {"ok": False, "error": "target 只能是 user 或 group"}
        return {
            "ok": True,
            "target": target,
            "removed": removed,
            "not_found": [i for i in ids if i not in removed],
            "total": total,
        }

    @tool(
        "ignore_user_toggle",
        "启停屏蔽功能，或切换强度/范围。kind=enabled 时 value=on/off；"
        "kind=mode 时 value=full/chat；kind=scope 时 value=user/all（all=全局静默）。",
        {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "description": "enabled（默认）/ mode / scope"},
                "value": {"type": "string", "description": "on/off、full/chat 或 user/all"},
            },
            "required": ["value"],
        },
    )
    async def toggle(self, args):
        value = str(args.get("value") or "").strip()
        if not value:
            return {"ok": False, "error": "value 不能为空"}
        kind = str(args.get("kind") or "enabled").strip().lower()

        if kind == "enabled":
            lowered = value.lower()
            if lowered in ("on", "启用", "开", "true", "1"):
                self.state.set_enabled(True)
                return {"ok": True, "kind": "enabled", "value": True, "state": self.state.snapshot()}
            if lowered in ("off", "停用", "关", "false", "0"):
                self.state.set_enabled(False)
                return {"ok": True, "kind": "enabled", "value": False, "state": self.state.snapshot()}
            return {"ok": False, "error": "kind=enabled 时 value 只能是 on / off"}

        if kind == "mode":
            lowered = value.lower()
            if lowered not in ("full", "chat", "全部", "完全", "停止", "聊天", "仅聊天"):
                return {"ok": False, "error": "kind=mode 时 value 只能是 full / chat"}
            self.state.set_mode(lowered)
            return {"ok": True, "kind": "mode", "value": self.state.mode, "state": self.state.snapshot()}

        if kind == "scope":
            lowered = value.lower()
            if lowered not in ("user", "all", "全局", "全部"):
                return {"ok": False, "error": "kind=scope 时 value 只能是 user / all"}
            self.state.set_scope(lowered)
            return {
                "ok": True,
                "kind": "scope",
                "value": self.state.scope,
                "state": self.state.snapshot(),
                "note": (
                    "scope=all 是停机模式：所有消息都不进 AI。恢复用 kind=scope value=user，"
                    "或直接改 state 文件里的 scope。"
                ),
            }
        return {"ok": False, "error": "kind 只能是 enabled / mode / scope"}

    @tool(
        "ignore_user_check",
        "判定给定发送者/群在当前配置下会不会被屏蔽。想知道「这个人现在会被无视吗」时用它。",
        {
            "type": "object",
            "properties": {
                "sender_id": {"type": "string", "description": "发送者标识，留空表示不按用户判定"},
                "group_id": {"type": "string", "description": "群标识，留空表示不按群判定"},
                "text": {"type": "string", "description": "可选，模拟发言内容（用于自救指令豁免）"},
            },
            "required": [],
        },
    )
    async def check(self, args):
        payload: dict[str, Any] = {}
        sender = str(args.get("sender_id") or "").strip()
        group = str(args.get("group_id") or "").strip()
        text = str(args.get("text") or "")
        if sender:
            payload["sender_id"] = sender
        if group:
            payload["group_id"] = group
        if text:
            payload["user_text"] = text
        decision = self.matched(payload)
        decision["ok"] = True
        decision["would_block_turn"] = self._should_block(payload)["matched"]
        decision["escape"] = is_escape([text]) if text else False
        return decision

    @tool(
        "ignore_user_status",
        "查看屏蔽插件自身状态：开关、模式、范围、统计、身份是否拿得到、缺什么能力。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def status(self, args):
        self.state.refresh()
        return {
            "ok": True,
            **self.state.snapshot(),
            "identity_available": self._identity_seen,
            "blocks": self._blocks,
            "outbound_cleared": self._outbound,
            "last": self._last[-5:],
            "state_path": str(self.state.path),
            "load_error": self.state.load_error,
            "silent_supported": False,
            "escape_commands": sorted(ESCAPE_COMMANDS),
            "missing": [
                "钩子 payload 不带 sender_id / group_id，用户与群维度的名单拿不到判定输入；"
                "scope=all 不受影响",
                "内核没有「丢弃回复」的结论，层3 只能把 text 改成空串，可能变成一条空消息",
                "没有 handler 分发器，full 模式无法阻断指令与其它插件，只影响本轮是否进 AI",
                "无用户身份，工具写操作没有权限校验（原插件是 require_tier(1)）",
            ],
        }
