"""模型自动切换（由 `astrbot_plugin_deepseek_automatic_switch` v1.0.0 移植）。

# 原插件解决什么问题

DeepSeek 这类提供商在高峰期（白天上班时段）限流明显、低峰更稳。所以按**时段**
自动在两组 Provider 之间切换，无需人工干预：

- 低峰期 → 主力模型（如 DeepSeek V4 Pro）
- 高峰期 → 备用渠道（如 DeepSeek V4 Flash）

以**会话**（`unified_msg_origin`）为单位切换，会话之间互不影响。可配多组规则：
当前会话用的是某一组的低峰模型时，只在该组的两端之间切换；第一组同时是默认规则。

# AstrBot 的什么缺陷迫使它那样实现

1. **「会话用哪个 provider」是 AstrBot 的**进程级全局状态**，插件只能通过
   `context.provider_manager.set_provider(target, ProviderType.CHAT_COMPLETION,
   umo=umo)` 去改。**没有一个「针对这一次请求指定模型」的通道**。
2. **所以必须做「先读当前、再算目标、再写回」三步。** `_get_current_provider_id`
   调 `context.get_current_chat_provider_id(umo)`，读到当前 provider 才能判断
   「它属于哪一组规则」。读不到时返回 `""`（异常被吞掉），于是 `_get_target_
   provider_id` 会退到 `rules[0]` —— 这是被迫的模糊兜底。
3. **切换是「改会话状态」，不是「改这一次请求」。** `set_provider` 影响的是该
   会话**之后的所有**请求，直到下一次切换。副作用：并发处理同一会话的两条消息
   时，后一条会把前一条正在用的 provider 换掉。
4. **高峰时段硬编码在代码里**（`PEAK_WINDOWS` 两个常量），README 明说
   「暂不可配置」—— 因为要改时段就得改代码，没有可用的配置项位置。

# 在 Jarvis 里为什么可以换个做法

Jarvis **没有「会话绑定 provider」这个概念**。`on_llm_request` 的 payload 里只有
`messages` 与 `stage`，钩子的返回值只能改 `messages`：

```rust
// orchestrator.rs hook_llm_request
let Some(arr) = p.get("messages").and_then(|v| v.as_array()) else {
    return Ok(messages);        // ← 其它字段全忽略
};
```

也没有 `provider_manager` 一类可写对象，没有 `unified_msg_origin`。

于是本插件把「切换模型」这件事**拆成两半**：

- **能做的**：把「现在该用哪个模型」算出来。时段判定 + 规则匹配是纯逻辑，
  与时区、规则表、当前模型三个输入有关，完全可以本地算清，并且**可测**
  （`is_peak_time(now=...)` 接受注入的时钟）。
- **做不到的**：把结论应用到请求上。没有字段可写。

所以本插件的形态是「**决策器 + 状态暴露**」：钩子里算出该用哪个模型、记进
状态、通过 `on_llm_request` 的 `Modified` 顺手往 messages 里插一条
`[模型路由] 当前应使用 xxx` 的 system 提示（可选，默认关），让模型自己知道
「现在是备用期」。真正的切换要等宿主补能力。

时段也不再硬编码：`peak_windows` 是可配置的 `HH:MM-HH:MM` 列表，
`tz_offset_hours` 可调（默认 +8 北京时间，与原插件一致）。

# ⚠️ 缺什么（这是 partial 的原因）

宿主无法在请求上指定模型。需要：

```
on_llm_request 的 Modified payload 支持 "model" / "provider" 字段；
orchestrator 构造请求时优先取它（未给则用配置的默认模型）。
```

在那之前：

- ✅ 时段判定、规则匹配、多组规则、旧版单组迁移、状态查询、决策日志全部可用
- ❌ **一次切换都没真的发生** —— 这是原插件的全部价值所在

另外两处与原插件的结构性差异：

| | 原插件 | 本插件 |
|---|---|---|
| 切换粒度 | 会话级（`umo`），写回全局状态 | 无 —— 无从写起 |
| 读当前模型 | `get_current_chat_provider_id(umo)` | 读不到。用 `current_model` 配置项模拟，或留空表示「不知道」 |
| 时段 | 硬编码两个窗口 | `peak_windows` 可配置 |
| 命令 | `/deepseek_switch_status`（含别名） | `model_switch_status` 工具（宿主无指令分发器） |

# 状态

partial —— 决策与状态可用；**应用切换做不到**，缺 `model`/`provider` 改写通道。
"""

from __future__ import annotations

import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

import plugin_api
from plugin_api import Continue, Modified, hook, plugin, tool

PLUGIN_ID = "model-switch"
VERSION = "0.1.0"
PLUGIN_DIR = Path(__file__).resolve().parent

#: 原插件的默认时段（北京时间）。保留为默认值是为了「装上就等效」。
DEFAULT_PEAK_WINDOWS: tuple[str, ...] = ("09:00-12:00", "14:00-18:00")

#: 原插件的默认时区偏移。
DEFAULT_TZ_OFFSET_HOURS = 8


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


def _as_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_list(raw: Any) -> list[str]:
    """接受 list 或「逗号/顿号/分号/换行分隔的文本」。"""
    if isinstance(raw, (list, tuple, set)):
        items = [str(x) for x in raw]
    else:
        import re

        items = re.split(r"[\n,，、;；]+", str(raw or ""))
    out: list[str] = []
    for item in items:
        text = item.strip()
        if text:
            out.append(text)
    return out


def parse_window(spec: str) -> tuple[time, time] | None:
    """解析 `HH:MM-HH:MM`。格式不对返回 ``None``（坏配置跳过，不炸插件）。"""

    text = (spec or "").strip()
    if not text or "-" not in text:
        return None
    left, _, right = text.partition("-")
    try:
        start_h, start_m = (int(part) for part in left.strip().split(":")[:2])
        end_h, end_m = (int(part) for part in right.strip().split(":")[:2])
        return time(start_h, start_m), time(end_h, end_m)
    except (TypeError, ValueError):
        return None


def is_peak(
    windows: Iterable[tuple[time, time]],
    *,
    now: datetime | None = None,
    tz_offset_hours: int = DEFAULT_TZ_OFFSET_HOURS,
) -> bool:
    """当前是否落在任一高峰窗口内。左闭右开（与原插件 `start <= x < end` 一致）。"""

    zone = timezone(timedelta(hours=tz_offset_hours), f"UTC{tz_offset_hours:+d}")
    current = (now or datetime.now(zone)).astimezone(zone).time()
    return any(start <= current < end for start, end in windows)


def parse_rules(entries: Iterable[Any]) -> list[tuple[str, str]]:
    """解析切换规则。

    接受三种写法（**都保留**，因为从 AstrBot 配置迁移过来的形态不一样）：

    - dict：`{"deepseek_provider_id": "...", "peak_provider_id": "..."}`
      —— 原插件 `provider_switch_rules` 的 template_list 形态
    - `"低峰=高峰"` 字符串
    - 二元组 / 二元列表

    两端都非空才算一条有效规则（与原插件一致）。
    """

    rules: list[tuple[str, str]] = []
    for entry in entries or ():
        low = high = ""
        if isinstance(entry, dict):
            low = str(entry.get("deepseek_provider_id") or "").strip()
            high = str(entry.get("peak_provider_id") or "").strip()
        elif isinstance(entry, str):
            left, sep, right = entry.partition("=")
            if not sep:
                continue
            low, high = left.strip(), right.strip()
        elif isinstance(entry, (list, tuple)) and len(entry) >= 2:
            low, high = str(entry[0]).strip(), str(entry[1]).strip()
        if low and high:
            rules.append((low, high))
    return rules


def pick_target(
    rules: list[tuple[str, str]],
    *,
    peak: bool,
    current_model: str = "",
) -> dict[str, Any]:
    """按规则算出目标模型。

    返回 ``{"target": "...", "rule": (低, 高) | None, "reason": "..."}``。

    选规则的顺序与原插件 `_get_target_provider_id` 一致：
    当前模型命中某组的**任一端**就用那一组；都不命中退回第一组；没规则就空。
    """

    if not rules:
        return {"target": "", "rule": None, "reason": "没有可用的切换规则"}

    selected: tuple[str, str] | None = None
    if current_model:
        for rule in rules:
            if current_model in rule:
                selected = rule
                break
    if selected is None:
        selected = rules[0]
        reason = "当前模型未命中任何规则，用第一组"
    else:
        reason = f"当前模型 {current_model!r} 命中该组"

    target = selected[1] if peak else selected[0]
    label = "高峰期" if peak else "低峰期"
    return {
        "target": target,
        "rule": selected,
        "reason": f"{reason}；{label} → {target}",
    }


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="模型自动切换：按高峰/低峰时段算出该用哪个模型（partial：宿主无法换模型）",
    capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
)
class ModelSwitchPlugin:
    """决策器：算目标模型并暴露状态；应用切换需要宿主补能力。"""

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        merged = _load_config()
        if config:
            merged.update({k: v for k, v in config.items() if not isinstance(v, dict)})
        self.config = merged

        self.enabled = _as_bool(merged.get("enabled"), True)
        self.tz_offset_hours = _as_int(merged.get("tz_offset_hours"), DEFAULT_TZ_OFFSET_HOURS)

        raw_windows = _as_list(merged.get("peak_windows"))
        parsed = [w for w in (parse_window(spec) for spec in raw_windows) if w]
        #: 全解析失败时退回原插件的默认窗口 —— 否则「装上就等效」不成立。
        self.peak_windows: tuple[tuple[time, time], ...] = tuple(parsed) or tuple(
            w for w in (parse_window(spec) for spec in DEFAULT_PEAK_WINDOWS) if w
        )
        self.bad_windows = [spec for spec in raw_windows if parse_window(spec) is None]

        rules = parse_rules(merged.get("switch_rules") if isinstance(merged.get("switch_rules"), list) else [])
        if not rules:
            # 旧版单组配置（原插件的 deepseek_provider_id / peak_provider_id）
            low = str(merged.get("deepseek_provider_id") or "").strip()
            high = str(merged.get("peak_provider_id") or "").strip()
            if low and high:
                rules = [(low, high)]
        self.rules: list[tuple[str, str]] = rules

        #: 宿主不给「当前模型」，只能用配置项模拟。空 = 不知道。
        self.current_model = str(merged.get("current_model") or "").strip()
        self.log_decision = _as_bool(merged.get("log_decision"), True)
        self.announce_model = _as_bool(merged.get("announce_model"), False)

        #: 最近若干次决策，供工具查询。
        self._last: list[dict[str, Any]] = []
        self._total = 0
        self._switches_needed = 0

    # -- 内部 -------------------------------------------------------------

    def now(self, now: datetime | None = None) -> datetime:
        zone = timezone(timedelta(hours=self.tz_offset_hours), f"UTC{self.tz_offset_hours:+d}")
        return (now or datetime.now(zone)).astimezone(zone)

    def is_peak_time(self, now: datetime | None = None) -> bool:
        """与原插件 `_is_peak_time` 同语义，但窗口来自配置。"""
        return is_peak(self.peak_windows, now=now, tz_offset_hours=self.tz_offset_hours)

    def decide(self, *, now: datetime | None = None, current_model: str | None = None) -> dict[str, Any]:
        """算出这一轮的目标模型。纯函数（除读配置外），可直接测。"""

        model = self.current_model if current_model is None else current_model
        peak = self.is_peak_time(now)
        picked = pick_target(self.rules, peak=peak, current_model=model)
        needs_switch = bool(picked["target"]) and model != picked["target"]
        return {
            "peak": peak,
            "period": "高峰期" if peak else "低峰期",
            "current_model": model,
            "target": picked["target"],
            "rule": list(picked["rule"]) if picked["rule"] else [],
            "reason": picked["reason"],
            "needs_switch": needs_switch,
            "time": self.now(now).strftime("%Y-%m-%d %H:%M:%S"),
        }

    def _record(self, decision: dict[str, Any]) -> None:
        self._total += 1
        if decision["needs_switch"]:
            self._switches_needed += 1
        self._last.append(decision)
        del self._last[:-20]
        if self.log_decision:
            _log(
                f"{decision['period']} 当前={decision['current_model'] or '(未知)'} "
                f"目标={decision['target'] or '(无规则)'} "
                f"{'需要切换' if decision['needs_switch'] else '无需切换'}",
                True,
            )

    # -- 钩子 -------------------------------------------------------------

    @hook("on_llm_request", priority=30)
    async def route_model(self, ctx):
        """在请求上算一遍「该用哪个模型」，并（可选地）把结论告诉模型。

        为什么是 `priority=30`：模型路由与 `cascade-router`（60）都在决定
        「这一轮怎么答」，但路由是更强的前置条件（决定用哪个脑子），该先跑。

        为什么**不改 messages**（默认）：往提示词里塞「当前模型」会污染
        上下文，而且对用户没有价值。只有 `announce_model=true` 时才插，
        那是给「想知道现在是备用期」的部署用的。
        """
        if not self.enabled:
            return Continue()

        stage = str(ctx.get("stage") or "decide")
        if stage not in ("decide", ""):
            return Continue()

        decision = self.decide()
        self._record(decision)

        if not self.announce_model:
            return Continue()

        messages = ctx.get("messages")
        if not isinstance(messages, list) or not messages:
            return Continue()

        note = f"[模型路由] 当前为{decision['period']}，应使用 {decision['target'] or '默认模型'}。"
        for message in messages:
            if isinstance(message, dict) and message.get("content") == note:
                return Continue()

        out = list(messages)
        insert_at = 0
        for index, message in enumerate(out):
            if isinstance(message, dict) and message.get("role") == "system":
                insert_at = index + 1
        out.insert(insert_at, {"role": "system", "content": note})
        payload = dict(ctx.payload) if isinstance(ctx.payload, dict) else {}
        payload["messages"] = out
        return Modified(payload=payload)

    # -- 工具 -------------------------------------------------------------

    @tool(
        "model_switch_status",
        "查看模型自动切换的状态：当前时段、目标模型、切换规则、最近决策，以及做不到什么。"
        "用户问「现在用的是哪个模型 / 是不是高峰期」时用它。",
        {
            "type": "object",
            "properties": {
                "at": {
                    "type": "string",
                    "description": "可选，按 ISO 时间算一次（如 2026-01-02T10:30:00），用来验证时段判定",
                },
            },
            "required": [],
        },
    )
    async def status(self, args):
        at_raw = str(args.get("at") or "").strip()
        now: datetime | None = None
        if at_raw:
            try:
                now = datetime.fromisoformat(at_raw)
            except ValueError:
                return {"ok": False, "error": f"时间格式不对：{at_raw!r}（要 ISO 格式）"}

        decision = self.decide(now=now)
        return {
            "ok": True,
            "enabled": self.enabled,
            "timezone_offset_hours": self.tz_offset_hours,
            "peak_windows": [f"{s.strftime('%H:%M')}-{e.strftime('%H:%M')}" for s, e in self.peak_windows],
            "bad_windows": self.bad_windows,
            "rules": [list(rule) for rule in self.rules],
            "decision": decision,
            "stats": {"total": self._total, "needs_switch": self._switches_needed},
            "last_decisions": self._last[-5:],
            "can_apply_switch": False,
            "missing": [
                "on_llm_request 的 Modified 只认 messages，没有 model/provider 字段，"
                "算出的目标模型无法应用到请求上",
                "宿主没有会话级 provider 绑定（原插件用 context.provider_manager.set_provider），"
                "也没有 unified_msg_origin 可读",
                "读不到「当前会话正在用哪个模型」，只能用 current_model 配置项模拟",
            ],
        }

    @tool(
        "model_switch_preview",
        "按指定时间试算模型切换结果，用于验证高峰/低峰规则是否符合预期。不会真的切换。",
        {
            "type": "object",
            "properties": {
                "at": {"type": "string", "description": "ISO 时间，如 2026-01-02T10:30:00"},
                "current_model": {"type": "string", "description": "模拟当前模型，留空用配置"},
            },
            "required": ["at"],
        },
    )
    async def preview(self, args):
        at_raw = str(args.get("at") or "").strip()
        if not at_raw:
            return {"ok": False, "error": "at 不能为空"}
        try:
            now = datetime.fromisoformat(at_raw)
        except ValueError:
            return {"ok": False, "error": f"时间格式不对：{at_raw!r}（要 ISO 格式）"}
        model = str(args.get("current_model") or "").strip() or None
        return {"ok": True, **self.decide(now=now, current_model=model)}
