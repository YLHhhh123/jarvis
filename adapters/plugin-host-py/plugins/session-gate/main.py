"""会话闸门（由 `astrbot_plugin_session_gate` v1.0.0，1542 行，移植）。

# 原插件解决什么问题

把**别的插件**限制在指定群聊/会话里：其余会话中那个插件完全静默。规则以
「世界书式条目」组织 —— 一组条目，每条有 `name` / `enabled` / `order` /
`mode` / `plugins` / `targets`，条目可单独开关、可排序、可命名；目标既可写
单个会话，也可引用可复用的「会话组」。判定是白名单为主（未配置即禁用），
并且带一道「空白名单保护」：严格模式下一启用条目都没有时拒绝生效，
否则所有插件会在所有会话失效。

# AstrBot 的什么缺陷迫使它那样实现

三层拦截全是「同一个判定在不同时机重复执行」，赌总有一层赶上：

| 层 | 原插件做法 | 为什么只能这么做 |
|---|---|---|
| L1 | 向受限插件每个 handler 的 `event_filters` **末尾注入** `SessionGateFilter` | 内核在 `waking_check` 阶段逐 filter 求值，任一返回 False 该 handler 不被激活。注入点必须**原本就带 filter**，否则会把内核「零 filter 直接跳过」的 handler 变成可激活 —— 那是行为扩大 |
| L2 | 用最高优先级的 `AdapterMessageEvent` handler 把 `event.plugins_name` 收窄 | `call_event_hook` **不求值 event_filters**，只用 `plugins_name` 过滤。所以要覆盖 `on_llm_request` / `on_decorating_result` 那些点，只能改 `plugins_name` |
| L3 | 在 `on_llm_request` 里从 `req.func_tool` 摘掉受限插件的工具 | 工具集不经 `plugins_name` 过滤，是另一条通路 |

再加两个补丁才勉强闭环：

- `_repair_submodule_names()`：内核 `get_handlers_by_event_type` 按
  `plugins_name` 过滤时会丢弃 `plugin.name` 为空的 handler，而子模块的
  `star_map` 条目 name 为空 —— 不补名 L2 就会误伤自己人。
- 命令被拦下后置 `event._has_send_oper = True`：否则内核认为「这条唤醒消息
  什么都没做」，会把命令文本当普通消息**再走一次默认 LLM**，用户收到一段
  莫名其妙的 AI 回复。

# 在 Jarvis 里为什么可以换个做法

Jarvis **没有插件级调度**：插件不是被「分发」的，是内核在 4 个固定时机回调
宿主进程。所以「拦住别的插件」这个动作在本协议下不存在 —— 本插件能拦的
只有**这一轮本身**。这不是妥协，是重新定位：

| 原插件 | Jarvis |
|---|---|
| 判定单元 = (插件, 会话) | 判定单元 = **(插件, 会话)**，判定引擎原样保留 |
| 拦截对象 = 别的插件 | 拦截对象 = **本轮对话**，作用在 `target_plugins` 上（缺省 `["jarvis"]`，即 AI 自己） |
| L1 filter 注入 | `on_turn_begin` 的 `Blocked`（内核直接 return，**一次模型都不调**） |
| L2 `plugins_name` 收窄 | `on_llm_request` 的 `Blocked`（兜底：换入口进来的请求不经过 turn_begin） |
| L3 摘工具 | **工具层守卫**：本插件的写操作工具先过闸；另暴露 `session_gate_allows` 给外部查询 |

`target_plugins` 缺省 `["jarvis"]` 时，一条 `restrict jarvis 群:123` 的实际
效果就是「AI 只在这个群说话」—— 这是原插件最常用的用法，且**判定逻辑一行
没改**。

# ⚠️ 缺什么（这是 partial 的原因）

## 1. `group_id` 恒为 `null`：按 `session_id` 分键

`docs/PLUGIN-HOOKS.md` 的表格写明三个入口都**没有群 id 字段**，
`session_id` 的形状（`qq:123456`）也无法区分「私聊对方」与「群号」，
内核不猜，一律留 `None`（见 v4「三条硬规则」第 2 条：缺席 ≠ 私聊）。

所以本插件：

- 会话键 = `ident.session_id`；缺席时用 `""` 并走保守分支；
- 匹配用**分词**（`[:!@#|]` 切开比对令牌），所以 `*:123456` 能命中
  `qq:123456`；`群:123456` 归一化成 `*:123456`（而不是原插件的
  `*:GroupMessage:123456`，因为 Jarvis 的 session_id 里没有 `GroupMessage`
  这一段，带上它反而永远失配）；
- 「群 A 与群 B 分开限制」做不到 —— 只有会话标识这一个维度。同一个人在同一
  平台的私聊与群聊，只要适配器给了不同 `session_id`，就能分开；给不出就合一。

## 2. 无法拦「别的插件」

协议里没有「插件级调度」这层：本插件只能影响**自己**在 4 个钩子上的结论。
原插件 L1/L2/L3 的真实能力（让某个第三方插件在某个群里连 handler 都不被激活、
连工具都看不见）在 Jarvis 里没有对应位置。要恢复，需要宿主提供
「这轮被全局屏蔽」的查询入口，或一个真正的插件调度器。

## 3. `Blocked.silent` 到不了线上（宿主侧缺口，已定位到具体两行）

协议（Rust `HookOutcome::Blocked { silent }`，见
`crates/jarvis-proto/src/plugin.rs`）**已经支持** `silent`，`PLUGIN-HOOKS.md`
也写清了语义。但 Python 宿主这一侧还没接上，两处硬伤（我只读，没改）：

1. `frames_v3.Blocked` 只有 `reason: str` 一个字段 —— 构造
   `Blocked(reason=..., silent=True)` 直接 `TypeError`；
   `HookOutcome.from_json` 也会把 `silent` 丢掉。
2. `host.py` 的 `_run_hooks` 收尾时**重建**结论：
   `return v3.Blocked(reason=result.reason)` —— 即使插件返回一个带 `silent`
   的子类，也会在这里被拍平成只有 `reason`。

本插件的做法：所有拦截都走 `blocked_outcome(silent=True)` 这一个出口，它返回
**`SilentBlocked`**（`Blocked` 的子类，`to_json()` 带上 `silent: true`）。
于是：

- 宿主现在这一版：用户会看到 `blocked_reply`（缺省空串 → 内核那句中性文案），
  即**静默降级成一句话**；
- 宿主补上那两行后：同一条代码路径**立即变成真静默**，本插件不用改一个字。

`session_gate_status.silent_supported` 如实报 `false`，`missing` 里写明原因。

## 4. 工具拿不到身份

`ToolCall` 帧只有 `name` + `arguments`，**没有 `ident`**。所以「当前会话」
在工具里只能取「最近一次钩子看到的 `session_id`」（`self._last_session`）。
多会话并发时它可能是别人的会话 —— 写操作因此要求显式传 `session_id`，
不传才退回 `_last_session` 并在返回值里标明来源。

# 状态

partial —— 判定引擎（三模式 / 通配兜底 / 显式条目优先 / 并集 / 排序 / 开关 /
会话组复用 / 豁免 / 空白名单保护 / 热加载 / 原子写 / 全开逃生舱 / 全清）与
三层拦截（turn_begin / llm_request / 工具守卫）全部实现并测试；
缺「拦别的插件」「真静默（宿主两行）」。
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import plugin_api
from plugin_api import Blocked, Continue, hook, plugin, tool

PLUGIN_ID = "session-gate"
VERSION = "0.1.0"
PLUGIN_DIR = Path(__file__).resolve().parent
RULES_FILENAME = "rules.json"

MODE_PUBLIC = "public"
MODE_RESTRICT = "restrict"
MODE_GROUP = "group"
VALID_MODES = (MODE_PUBLIC, MODE_RESTRICT, MODE_GROUP)

POLICY_DENY = "deny"
POLICY_ALLOW = "allow"
VALID_POLICIES = (POLICY_DENY, POLICY_ALLOW)

#: 模式别名（原插件 `_MODE_ALIASES`，逐条保留）。
MODE_ALIASES: dict[str, str] = {
    "public": MODE_PUBLIC,
    "公开": MODE_PUBLIC,
    "放行": MODE_PUBLIC,
    "all": MODE_PUBLIC,
    "restrict": MODE_RESTRICT,
    "限制": MODE_RESTRICT,
    "白名单": MODE_RESTRICT,
    "group": MODE_GROUP,
    "限制组": MODE_GROUP,
    "组": MODE_GROUP,
}

MODE_LABEL: dict[str, str] = {
    MODE_PUBLIC: "公开",
    MODE_RESTRICT: "限制",
    MODE_GROUP: "限制组",
}

#: 判定来源，进返回值便于排查「为什么这条被放行/被拦」。
TIER_EXEMPT = "exempt"
TIER_INACTIVE = "inactive"
TIER_EXPLICIT = "explicit"
TIER_WILDCARD = "wildcard"
TIER_DEFAULT = "default"

#: 「当前会话」令牌（原插件 `_CURRENT_TOKENS`）。
CURRENT_TOKENS: frozenset[str] = frozenset({"当前", "本会话", "current", "here", "本群"})
ON_TOKENS: frozenset[str] = frozenset({"on", "开", "启用", "1", "true", "yes", "y"})
OFF_TOKENS: frozenset[str] = frozenset({"off", "关", "禁用", "0", "false", "no", "n"})

#: umo/session_id 分词符（原插件 `_TOKEN_SPLIT`）。
TOKEN_SPLIT = re.compile(r"[:!@#|]")

#: 条目 id 生成用（毫秒取模，与原型一致，便于两份规则文件互认）。
_ID_MOD = 100000000


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _log(message: str, enabled: bool = True) -> None:
    """日志走 stderr —— stdout 是协议流。"""
    if enabled:
        sys.stderr.write(f"[{PLUGIN_ID}] {message}\n")
        sys.stderr.flush()


def _as_str_list(raw: Any) -> list[str]:
    """把 list / 各种分隔符文本统一成去重列表（原插件 `_as_str_list`）。

    分隔符集合与原型一致：`，` `、` `;` `；` 换行 制表 + 半角逗号。
    """

    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        items = [str(x) for x in raw]
    else:
        text = str(raw)
        for sep in ("，", "、", ";", "；", "\n", "\r", "\t"):
            text = text.replace(sep, ",")
        items = text.split(",")
    out: list[str] = []
    for item in items:
        value = str(item).strip()
        if value and value not in out:
            out.append(value)
    return out


def norm_mode(raw: Any) -> str:
    """模式归一化。无法识别时退回 `restrict`（原插件 `_norm_mode` 的行为）。"""

    return MODE_ALIASES.get(str(raw or "").strip().lower(), MODE_RESTRICT)


def norm_policy(raw: Any) -> str:
    """`allow` / `deny`。无法识别时退回 `deny`（白名单为主）。"""

    text = str(raw or "").strip().lower()
    return POLICY_ALLOW if text == POLICY_ALLOW else POLICY_DENY


def to_int(raw: Any, default: int = 0) -> int:
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def is_on(token: Any) -> bool:
    return str(token or "").strip().lower() in ON_TOKENS


def is_off(token: Any) -> bool:
    return str(token or "").strip().lower() in OFF_TOKENS


def as_bool(value: Any, default: bool) -> bool:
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


def short(text: str, limit: int = 1500) -> str:
    body = str(text)
    if len(body) <= limit:
        return body
    return body[: limit - 24] + f"\n…（省略 {len(body) - limit + 24} 字）"


def new_id() -> str:
    return f"e{int(time.time() * 1000) % _ID_MOD:08d}"


# ---------------------------------------------------------------------------
# 会话写法：解析 / 归一化 / 匹配
# ---------------------------------------------------------------------------


def pretty_session(spec: str) -> str:
    """人话化一个会话写法（原插件 `_pretty_session`）。"""

    text = str(spec or "")
    if text == "*":
        return "全部会话"
    if text.startswith("*:GroupMessage:"):
        return f"群 {text[len('*:GroupMessage:'):]}"
    if text.startswith("*:FriendMessage:"):
        return f"私聊 {text[len('*:FriendMessage:'):]}"
    if text.startswith("*:"):
        # Jarvis 侧新增形态：只按令牌匹配，不区分群/私聊。
        return f"会话令牌 {text[2:]}"
    return text


def spec_from_session(session_id: str) -> str:
    """把「当前会话」归一化成稳定写法（原插件 `_spec_from_event`）。

    WebChat 型 umo 带每条消息都变的 uuid（`webchat!<用户名>!<uuid>`），
    直接存完整值下一条就失配。这里识别出用户名段，存成 `*:<消息类型>:<用户名>`。
    其它形态（`qq:123456` 这种稳定的）原样返回，走精确匹配。
    """

    raw = str(session_id or "").strip()
    if not raw:
        return ""
    segments = raw.split(":")
    if len(segments) >= 3:
        mtype = segments[1]
        tail = segments[2]
        if "!" in tail:
            parts = tail.split("!")
            if len(parts) >= 2 and parts[1]:
                return f"*:{mtype}:{parts[1]}"
    return raw


def normalize_spec(token: str) -> str | None:
    """把一个目标令牌归一化成规则文件里的写法（原插件 `_parse_session_token`）。

    返回：

    - ``"__CURRENT__"`` —— 调用方用 `spec_from_session()` 换成本会话
    - ``"*"`` —— 全部会话
    - ``"*:<token>"`` / ``"*:<消息类型>:<token>"`` —— 分词匹配
    - 原样（含 `:` 的完整会话 id）—— 精确匹配
    - ``None`` —— 认不出来，调用方应当报错

    与原型的一处**有意差异**：`群:X` 归一化成 `*:X` 而不是
    `*:GroupMessage:X`。Jarvis 的 session_id 里没有 `GroupMessage` 这一段，
    带上它会让分词匹配恒失败（详见模块文档「缺什么」第 1 条）。
    """

    text = str(token or "").strip()
    if not text:
        return None
    if text in CURRENT_TOKENS:
        return "__CURRENT__"
    if text == "*":
        return "*"
    for prefix in ("群:", "群：", "会话:", "会话：", "私:", "私："):
        if text.startswith(prefix):
            rest = text[len(prefix):].strip()
            return f"*:{rest}" if rest else None
    if text.isdigit():
        return f"*:{text}"
    if text.startswith("*:"):
        return text
    if ":" in text:
        return text  # 完整会话 id，精确匹配
    return None


def session_match(spec: str, session_id: str) -> bool:
    """`spec` 是否覆盖 `session_id`（原插件 `_session_match` 的语义）。

    - `*` → 任意会话
    - 与 session_id 全等 → 精确匹配（`qq:123456` 这类稳定标识）
    - `*:<令牌>` → 令牌出现在 session_id 的分词里
    - `*:<消息类型>:<令牌>` → 两个条件都满足（消息类型也必须出现在分词里）
    - 其它 → 不匹配
    """

    rule = str(spec or "").strip()
    target = str(session_id or "").strip()
    if not rule:
        return False
    if rule == "*":
        return True
    if not target:
        return False
    if rule == target:
        return True
    if not rule.startswith("*:"):
        return False

    body = rule[2:]
    if not body:
        return False
    tokens = [tok for tok in TOKEN_SPLIT.split(target) if tok]
    if ":" in body:
        mtype, token = body.split(":", 1)
        if not token:
            return False
        if mtype and mtype not in tokens:
            return False
        return token in tokens
    return body in tokens


# ---------------------------------------------------------------------------
# 静默拦截出口
# ---------------------------------------------------------------------------


@dataclass
class SilentBlocked(Blocked):
    """拦下且要求「一个字都不发」。

    `Blocked` 是协议层（`frames_v3`）的类，`plugin_api` 只是再导出同一个对象，
    所以子类化是安全的。`to_json()` 覆写会带上 `silent: True`。
    """

    silent: bool = True

    def to_json(self) -> dict[str, Any]:
        data: dict[str, Any] = {"decision": "blocked", "reason": self.reason}
        if self.silent:
            data["silent"] = True
        return data


def blocked_outcome(reason: str = "", *, silent: bool = True) -> Blocked:
    """统一的拦截出口。

    `silent=False` 时退回普通 `Blocked`（用户会看到 `reason`）。
    这个函数是唯一的出口，宿主接上 `Blocked.silent` 之后**不需要改插件**。
    """

    if silent:
        return SilentBlocked(reason=reason, silent=True)
    return Blocked(reason=reason)


# ---------------------------------------------------------------------------
# 规则文件
# ---------------------------------------------------------------------------


def normalize_group(name: str, raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raw = {}
    return {
        "name": str(raw.get("name") or name),
        "sessions": _as_str_list(raw.get("sessions")),
    }


def normalize_entry(raw: Any, index: int, groups: Mapping[str, Any]) -> dict[str, Any]:
    """一条世界书式条目。字段与原型逐一对应。"""

    data = raw if isinstance(raw, Mapping) else {}
    return {
        "id": str(data.get("id") or f"e{index + 1:08d}"),
        "name": str(data.get("name") or f"条目{index + 1}"),
        "enabled": as_bool(data.get("enabled"), True),
        "order": to_int(data.get("order"), index),
        "mode": norm_mode(data.get("mode")),
        "plugins": _as_str_list(data.get("plugins")),
        # 引用了不存在的组就丢掉 —— 否则「组被删了但条目还指着它」会让判定
        # 静默变成「什么都不允许」，排查时看不到线索。
        "groups": [g for g in _as_str_list(data.get("groups")) if g in groups],
        "sessions": _as_str_list(data.get("sessions")),
    }


def rules_from_dict(raw: Any) -> dict[str, Any]:
    """把 `rules.json` 的内容规范成 `{"groups", "entries", "exempt"}`。"""

    data = raw if isinstance(raw, Mapping) else {}

    groups: dict[str, dict[str, Any]] = {}
    raw_groups = data.get("groups")
    if isinstance(raw_groups, Mapping):
        for key, value in raw_groups.items():
            groups[str(key)] = normalize_group(str(key), value)

    entries: list[dict[str, Any]] = []
    raw_entries = data.get("entries")
    if isinstance(raw_entries, list):
        for index, item in enumerate(raw_entries):
            if not isinstance(item, Mapping):
                continue
            entries.append(normalize_entry(item, index, groups))

    return {
        "groups": groups,
        "entries": entries,
        "exempt": _as_str_list(data.get("exempt")),
    }


class RuleBook:
    """规则状态：原子写 + 指纹热加载 + 坏文件保留内存状态。

    热加载的理由与原插件一致：规则文件是**被锁死时的自救通道**，
    任何「读不动就清空」的行为都会变成「一改文件所有人都被拦」。
    """

    def __init__(
        self,
        path: Path | str,
        *,
        groups: Mapping[str, Any] | None = None,
        entries: Sequence[Mapping[str, Any]] | None = None,
        exempt: Iterable[str] = (),
    ) -> None:
        self.path = Path(path)
        self._sig: Any = object()  # 哨兵：首次 refresh 一定真读
        self.load_error = ""

        seed_groups = dict(groups or {})
        self.groups: dict[str, dict[str, Any]] = {
            name: normalize_group(name, value) for name, value in seed_groups.items()
        }
        self.entries: list[dict[str, Any]] = [
            normalize_entry(item, index, self.groups)
            for index, item in enumerate(entries or ())
            if isinstance(item, Mapping)
        ]
        self.exempt: list[str] = _as_str_list(list(exempt))
        self.refresh(force=True)

    # -- 磁盘 -------------------------------------------------------------

    def _signature(self):
        try:
            stat = os.stat(self.path)
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size)

    def refresh(self, force: bool = False) -> None:
        sig = self._signature()
        if not force and sig == self._sig:
            return
        self._sig = sig
        if sig is None:
            self.load_error = ""
            return
        try:
            raw = json.loads(self.path.read_bytes().decode("utf-8-sig"))
        except Exception as exc:  # noqa: BLE001 - 解析失败沿用内存状态
            self.load_error = f"{type(exc).__name__}: {exc}"
            return
        if not isinstance(raw, Mapping):
            self.load_error = "rules.json 顶层不是对象，已忽略"
            return
        parsed = rules_from_dict(raw)
        self.groups = parsed["groups"]
        self.entries = parsed["entries"]
        self.exempt = parsed["exempt"]
        self.load_error = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "exempt": list(self.exempt),
            "groups": {name: dict(value) for name, value in self.groups.items()},
            "entries": [dict(entry) for entry in self.entries],
        }

    def save(self) -> bool:
        """原子写：临时文件 + `os.replace`，避免半截 JSON。"""

        payload = json.dumps(self.to_dict(), ensure_ascii=False, indent=2)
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

    def import_json(self, raw: Any) -> tuple[bool, str]:
        """把一段 JSON 覆盖进规则文件（原插件 `rules_json` 导入通道）。"""

        if not isinstance(raw, Mapping):
            return False, "rules_json 必须是 JSON 对象"
        parsed = rules_from_dict(raw)
        backup = ""
        if self.path.exists():
            backup_path = self.path.with_name(RULES_FILENAME + ".bak")
            try:
                backup_path.write_bytes(self.path.read_bytes())
                backup = str(backup_path)
            except OSError:
                backup = ""
        self.groups = parsed["groups"]
        self.entries = parsed["entries"]
        self.exempt = parsed["exempt"]
        ok = self.save()
        return ok, backup

    # -- 条目/组操作 ------------------------------------------------------

    def find_entry(self, token: str) -> dict[str, Any] | None:
        """按 id → 精确名 → 子串，三级查找（原插件 `_find_entry`）。"""

        text = str(token or "").strip()
        if not text:
            return None
        for entry in self.entries:
            if entry["id"] == text:
                return entry
        for entry in self.entries:
            if entry["name"] == text:
                return entry
        for entry in self.entries:
            if text in entry["name"]:
                return entry
        return None

    def sorted_entries(self) -> list[dict[str, Any]]:
        """按 `order` 展示（判定本身与顺序无关 —— 命中取并集）。"""

        return sorted(self.entries, key=lambda entry: (entry.get("order", 0), entry["id"]))

    def entry_refs(self, group_name: str) -> list[str]:
        return [entry["name"] for entry in self.entries if group_name in entry["groups"]]

    def add_entry(
        self,
        *,
        mode: str,
        plugins: Iterable[str],
        groups: Iterable[str] = (),
        sessions: Iterable[str] = (),
        name: str = "",
        order: int | None = None,
    ) -> dict[str, Any]:
        plugin_list = _as_str_list(list(plugins))
        entry = {
            "id": new_id(),
            "name": name or (plugin_list[0] if len(plugin_list) == 1 else f"{MODE_LABEL[norm_mode(mode)]}·{len(plugin_list)}插件"),
            "enabled": True,
            "order": len(self.entries) if order is None else int(order),
            "mode": norm_mode(mode),
            "plugins": plugin_list,
            "groups": [g for g in _as_str_list(list(groups)) if g in self.groups],
            "sessions": _as_str_list(list(sessions)),
        }
        self.entries.append(entry)
        return entry

    def delete_entry(self, token: str) -> dict[str, Any] | None:
        entry = self.find_entry(token)
        if entry is not None:
            self.entries.remove(entry)
        return entry

    def add_group(self, name: str, sessions: Iterable[str] = ()) -> dict[str, Any] | None:
        key = str(name or "").strip()
        if not key or key in self.groups:
            return None
        self.groups[key] = {"name": key, "sessions": _as_str_list(list(sessions))}
        return self.groups[key]

    def delete_group(self, name: str) -> tuple[bool, list[str]]:
        key = str(name or "").strip()
        if key not in self.groups:
            return False, []
        refs = self.entry_refs(key)
        if refs:
            return False, refs
        self.groups.pop(key, None)
        return True, []


# ---------------------------------------------------------------------------
# 判定引擎（纯函数 + 一个薄封装）
# ---------------------------------------------------------------------------


def entry_allows_session(
    entry: Mapping[str, Any],
    session_id: str,
    groups: Mapping[str, Any],
) -> bool:
    """条目是否覆盖这个会话：直接会话命中，或引用的某个组里有会话命中。"""

    for spec in entry.get("sessions") or ():
        if session_match(spec, session_id):
            return True
    for group_name in entry.get("groups") or ():
        group = groups.get(group_name)
        if not isinstance(group, Mapping):
            continue
        for spec in group.get("sessions") or ():
            if session_match(spec, session_id):
                return True
    return False


def judge_entry_pool(
    pool: Sequence[Mapping[str, Any]],
    session_id: str,
    groups: Mapping[str, Any],
) -> tuple[bool, str, str]:
    """在给定条目池上判定。

    白名单为主，`public` 最高优先：

    1. 池里有 `public` → 放行
    2. 池里有 `restrict`/`group` 且本会话命中它的白名单 → 放行
    3. 否则拦下

    多条 restrict/group 同时命中取**并集**（任一命中即放行）。
    返回 `(blocked, reason, allowed_by)`。
    """

    public_entries = [entry for entry in pool if entry.get("mode") == MODE_PUBLIC]
    if public_entries:
        return False, "命中 public 条目", public_entries[0].get("name", "")

    for entry in pool:
        if entry.get("mode") not in (MODE_RESTRICT, MODE_GROUP):
            continue
        if entry_allows_session(entry, session_id, groups):
            return False, "本会话命中白名单", entry.get("name", "")

    names = "、".join(str(entry.get("name", "")) for entry in pool if entry.get("name"))
    return True, f"本会话不在白名单内（条目：{names or '无'}）", ""


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description=(
        "会话闸门：世界书式条目把对话限制在指定会话（public/restrict/group 三模式，"
        "会话组复用，白名单为主），三层拦截 + 工具守卫。"
        "partial：宿主 Blocked.silent 未落地、group_id 恒 null"
    ),
    capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
)
class SessionGatePlugin:
    """判定引擎 + 三层拦截。"""

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        merged: dict[str, Any] = dict(_load_config())
        if config:
            merged.update({k: v for k, v in config.items() if not isinstance(v, Mapping)})
        self.config = merged

        self.enabled = as_bool(merged.get("enabled"), False)
        self.default_policy = norm_policy(merged.get("default_policy", POLICY_DENY))
        self.guard_empty_whitelist = as_bool(merged.get("guard_empty_whitelist"), True)
        self.suppress_gated_commands = as_bool(merged.get("suppress_gated_commands"), True)
        self.log_blocked = as_bool(merged.get("log_blocked"), True)
        self.debug_diag = as_bool(merged.get("debug_diag"), False)
        #: 被闸门作用的「插件」名。Jarvis 没有插件调度，缺省作用在 AI 自己身上。
        self.target_plugins = _as_str_list(merged.get("target_plugins")) or ["jarvis"]
        #: `any` = 任一目标被拦就拦；`all` = 全部被拦才拦。
        self.enforce_mode = (
            "all"
            if str(merged.get("enforce_mode") or "any").strip().lower() == "all"
            else "any"
        )
        #: 身份缺失（没有 session_id）时的判定。缺省跟随白名单为主：拦。
        self.allow_when_identity_missing = as_bool(
            merged.get("allow_when_identity_missing"), False
        )
        self.cfg_exempt = _as_str_list(merged.get("exempt_plugins"))

        reply = str(merged.get("blocked_reply") or "")
        #: 拦下时给用户的话。空串 → 让内核用那句中性文案（最接近静默的降级）。
        self.blocked_reply = reply
        #: 是否请求静默（协议支持，宿主当前拍平）。
        self.silent_requested = as_bool(merged.get("silent_block"), True)

        state_path = Path(str(merged.get("state_path") or "")).expanduser()
        if not str(state_path) or str(state_path) == ".":
            state_path = PLUGIN_DIR / RULES_FILENAME
        elif not state_path.is_absolute():
            state_path = PLUGIN_DIR / state_path

        self.book = RuleBook(
            state_path,
            groups=merged.get("groups") if isinstance(merged.get("groups"), Mapping) else None,
            entries=merged.get("entries") if isinstance(merged.get("entries"), list) else None,
            exempt=_as_str_list(merged.get("exempt")),
        )

        # `rules_json` 是导入通道而不是常驻配置：只在构造时用一次。
        import_blob = merged.get("rules_json")
        if isinstance(import_blob, str) and import_blob.strip():
            try:
                data = json.loads(import_blob)
            except ValueError as exc:
                _log(f"rules_json 解析失败，已忽略：{exc}")
            else:
                ok, backup = self.book.import_json(data)
                _log(f"rules_json 导入{'成功' if ok else '失败'}{f'（旧文件备份 {backup}）' if backup else ''}")

        #: 运行态开关（`session_gate_switch` 只改内存）。
        self._runtime_on: bool | None = None

        #: 统计与最近判定。
        self._checks = 0
        self._blocks = 0
        self._no_identity = 0
        self._last: list[dict[str, Any]] = []
        #: 最近一次钩子看到的会话（工具层「当前会话」只能靠它）。
        self._last_session = ""

    # -- 生效条件 ---------------------------------------------------------

    def _effective_exempt(self) -> set[str]:
        """豁免集合 = 自身 + 默认 + 配置 + rules.json。

        原插件还有「内核保留插件」，Jarvis 没有这个概念，所以那个来源是空的
        （见模块文档）。
        """

        return (
            {PLUGIN_ID}
            | set(self.cfg_exempt)
            | set(self.book.exempt)
        )

    def _evaluate_guard(self) -> str:
        """严格模式下若一条启用条目都没有，拒绝生效。

        否则所有会话都会被拦 —— 那是「装上一个插件把机器人打死」，
        比不生效糟得多。

        刻意做成**每次现算**而不是缓存：规则文件是热加载的，缓存一份
        「已挂起」会让「补上条目后仍然不生效」变成一个查不到原因的静默失败。
        `RuleBook.refresh()` 有 mtime 指纹，重复调用是零开销的。
        """

        if self.default_policy != POLICY_DENY or not self.guard_empty_whitelist:
            return ""
        self.book.refresh()
        if any(entry.get("enabled") for entry in self.book.entries):
            return ""
        return (
            "default_policy=deny 但没有任何启用中的条目：严格模式会让所有会话失效。"
            "已临时暂停拦截。请先建一条白名单条目（session_gate_entry action=new），"
            "或把 default_policy 改成 allow。"
        )

    @property
    def suspended_reason(self) -> str:
        return self._evaluate_guard()

    @property
    def enabled_now(self) -> bool:
        if self._runtime_on is not None:
            return self._runtime_on
        return self.enabled

    @property
    def active(self) -> bool:
        return bool(self.enabled_now) and not self.suspended_reason

    # -- 判定（纯读） -----------------------------------------------------

    def is_plugin_blocked(self, plugin_name: str, session_id: str) -> bool:
        return bool(self.judge(plugin_name, session_id)["blocked"])

    def judge(self, plugin_name: str, session_id: str) -> dict[str, Any]:
        """给定 (插件, 会话) 算一次判定。**纯读，不改状态。**

        优先级（原插件语义，逐条保留）：

        1. 显式点名该插件的条目 → 只看这批
        2. 没有显式条目但有通配 `*` 条目 → 用通配这批
        3. 两批都没有 → 由 `default_policy` 决定

        通配条目是**全局兜底**，会被针对单个插件的条目覆盖 —— 所以
        「先全开、再单独把某个插件钉住」才能成立。
        """

        self.book.refresh()
        session = str(session_id or "").strip()
        name = str(plugin_name or "").strip()

        out: dict[str, Any] = {
            "plugin": name,
            "session": session,
            "blocked": False,
            "reason": "",
            "tier": TIER_INACTIVE,
            "allowed_by": "",
            "entries": [],
            "enabled": self.enabled_now,
            "policy": self.default_policy,
            "suspended": self.suspended_reason,
        }

        if not self.active:
            out["reason"] = (
                f"闸门被挂起：{self.suspended_reason}" if self.suspended_reason else "闸门未启用"
            )
            return out

        out["tier"] = TIER_EXEMPT
        if not name or name in self._effective_exempt():
            out["reason"] = "豁免，任何会话都可用"
            return out

        enabled_entries = [entry for entry in self.book.entries if entry.get("enabled")]

        explicit = [entry for entry in enabled_entries if name in (entry.get("plugins") or ())]
        if explicit:
            pool, tier = explicit, TIER_EXPLICIT
        else:
            wildcard = [entry for entry in enabled_entries if "*" in (entry.get("plugins") or ())]
            if wildcard:
                pool, tier = wildcard, TIER_WILDCARD
            else:
                out["tier"] = TIER_DEFAULT
                out["blocked"] = self.default_policy == POLICY_DENY
                out["reason"] = (
                    "没有任何条目覆盖该插件：未配置即禁用（default_policy=deny）"
                    if out["blocked"]
                    else "没有任何条目覆盖该插件：未配置即放行（default_policy=allow）"
                )
                return out

        out["tier"] = tier
        out["entries"] = [entry.get("name", "") for entry in pool]

        if not session:
            # 拿不到会话标识：restrict/group 的白名单无从匹配。保守分支。
            #
            # 但 `public` 不需要会话标识 —— 它表达的是「任何会话都可用」，
            # 所以先放行再谈保守。否则一条 public 条目会因为「不知道这是哪个
            # 会话」而被拦，与条目的字面语义相悖。
            if any(entry.get("mode") == MODE_PUBLIC for entry in pool):
                out["blocked"] = False
                out["reason"] = "命中 public 条目（public 不需要会话标识）"
                return out
            out["blocked"] = not self.allow_when_identity_missing
            out["reason"] = (
                "拿不到 session_id（ident 缺席），无法匹配会话白名单"
                + ("，按保守策略放行" if self.allow_when_identity_missing else "，按白名单为主拦下")
            )
            return out

        blocked, reason, allowed_by = judge_entry_pool(pool, session, self.book.groups)
        out["blocked"] = blocked
        out["reason"] = reason
        out["allowed_by"] = allowed_by
        return out

    def blocked_plugins(self, session_id: str, candidates: Iterable[str]) -> set[str]:
        return {name for name in candidates if self.is_plugin_blocked(name, session_id)}

    def allowed_plugin_names(self, session_id: str, candidates: Iterable[str]) -> list[str]:
        return sorted(name for name in candidates if not self.is_plugin_blocked(name, session_id))

    def turn_blocked(self, session_id: str) -> dict[str, Any]:
        """本轮要不要拦：对 `target_plugins` 逐个判定后按 `enforce_mode` 合并。"""

        decisions = [self.judge(name, session_id) for name in self.target_plugins]
        if not decisions:
            return {"blocked": False, "reason": "没有配置 target_plugins", "decisions": []}
        hits = [item for item in decisions if item["blocked"]]
        if self.enforce_mode == "all":
            blocked = len(hits) == len(decisions)
        else:
            blocked = bool(hits)
        reason = hits[0]["reason"] if hits else "所有目标均放行"
        return {
            "blocked": blocked,
            "reason": reason,
            "decisions": decisions,
            "session": str(session_id or ""),
            "tier": hits[0]["tier"] if hits else (decisions[0]["tier"] if decisions else ""),
        }

    # -- 内部 -------------------------------------------------------------

    def _record(self, decision: Mapping[str, Any], phase: str) -> None:
        self._checks += 1
        if not decision.get("session"):
            self._no_identity += 1
        if decision.get("blocked"):
            self._blocks += 1
        self._last.append(dict(decision, phase=phase))
        del self._last[:-20]

    def _session_of(self, payload: Any) -> str:
        """从 payload 取会话标识（只认 `ident.session_id` 与几个兜底键）。"""

        if not isinstance(payload, Mapping):
            return ""
        ident = payload.get("ident")
        if isinstance(ident, Mapping):
            value = ident.get("session_id")
            if value is not None and str(value).strip():
                session = str(value).strip()
                self._last_session = session
                return session
        for key in ("session_id", "session", "chat_id", "group_id"):
            value = payload.get(key)
            if value is not None and str(value).strip():
                session = str(value).strip()
                self._last_session = session
                return session
        return ""

    def _block(self, decision: Mapping[str, Any], phase: str) -> Blocked:
        self._record(decision, phase)
        if self.log_blocked:
            _log(
                f"拦下[{phase}] tier={decision.get('tier')} "
                f"session={decision.get('session') or '(无)'} 原因={decision.get('reason')}"
            )
        return blocked_outcome(self.blocked_reply, silent=self.silent_requested)

    # -- L1：一轮开始 -----------------------------------------------------

    @hook("on_turn_begin", priority=0)
    async def gate_turn(self, ctx):
        """主拦截点：优先级 0，排在任何判定类钩子之前。

        被闸门拦下的这一轮连「是不是指令」「要不要唤醒」都不该被其它插件
        判定 —— 权限先于一切策略。
        """

        # 先记会话再判生效条件：身份是「这一轮在哪」的事实，不是策略结论。
        # 闸门挂起（比如严格模式还没配条目）时也必须记下来，否则工具侧的
        # 「当前会话」永远拿不到值，`targets=当前` 就成了死路。
        session = self._session_of(ctx.payload)
        if not self.active:
            return Continue()
        decision = self.turn_blocked(session)
        if not decision["blocked"]:
            self._record({"session": session, "blocked": False,
                          "reason": decision["reason"], "tier": decision["tier"]}, "turn_begin")
            return Continue()
        return self._block(
            {"session": session, "blocked": True, "reason": decision["reason"],
             "tier": decision["tier"]},
            "turn_begin",
        )

    # -- L2：请求已构造 ---------------------------------------------------

    @hook("on_llm_request", priority=0)
    async def gate_request(self, ctx):
        """兜底点。存在理由与原插件 L2 一致：

        - 前面的钩子可能改写文本（把普通消息改成指令形态，或反之）；
        - 换入口进来的请求（OpenAI 兼容层）**不经过** `on_turn_begin`。
        """

        if not self.active:
            return Continue()
        session = self._session_of(ctx.payload)
        decision = self.turn_blocked(session)
        if not decision["blocked"]:
            return Continue()
        return self._block(
            {"session": session, "blocked": True, "reason": decision["reason"],
             "tier": decision["tier"]},
            "llm_request",
        )

    # -- 旁路 -------------------------------------------------------------

    @hook("on_turn_end", priority=100)
    async def note_turn(self, ctx):
        """只记一笔：静默轮也会到这里（`spoken: false`），统计不能漏。"""

        return Continue()

    # -- L3：工具层守卫 ---------------------------------------------------

    def _tool_session(self, args: Mapping[str, Any]) -> tuple[str, str]:
        """工具里的会话标识：显式参数优先，否则退回「最近一次钩子看到的」。"""

        explicit = str(args.get("session_id") or "").strip()
        if explicit:
            return explicit, "argument"
        if self._last_session:
            return self._last_session, "last_hook"
        return "", "missing"

    def _tool_guard(self, args: Mapping[str, Any]) -> tuple[bool, dict[str, Any]]:
        """写操作前的闸门判定。返回 `(allowed, detail)`。

        L3 的 Jarvis 形态：原插件是从 `req.func_tool` **摘掉**受限插件的工具
        （协议里做不到），这里是**工具自己先过闸** —— 被条目显式限制的会话
        不允许改规则（否则「限制」可以被被限制者自己解掉）。

        注意这里判定的是 `admin_decision` 而不是 `turn_blocked`：
        `default_policy=deny` 表达的是「未配置的**目标插件**默认禁用」，
        它对该不该允许**管理员改规则**一句判断都没有。拿它当管理闸门会让
        严格模式下的工具全部不可用 —— 而严格模式恰恰是最需要配规则的时候。
        """

        session, source = self._tool_session(args)
        decision = self.admin_decision(session)
        detail = {
            "session": session,
            "session_source": source,
            "blocked": decision["blocked"],
            "reason": decision["reason"],
            "tier": decision["tier"],
        }
        if not self.active:
            detail["blocked"] = False
            detail["reason"] = "闸门未生效，工具守卫不介入"
        elif source == "missing":
            # 一个会话标识都拿不到（既没传参、也没有任何钩子跑过）。
            # 无从判断「是谁在改规则」，硬拦只会把配置能力锁死 —— 放行并标明。
            detail["blocked"] = False
            detail["reason"] = "拿不到任何会话标识，无从判定，放行"
        return (not detail["blocked"]), detail

    def admin_decision(self, session_id: str) -> dict[str, Any]:
        """管理动作是否被禁：只在**条目显式限制**了本会话时才算被禁。

        - `tier=explicit` / `tier=wildcard` 且判定为拦 → 禁（真被条目点名了）
        - `tier=default`（没有任何条目覆盖）→ 放行：规则还没写到这里，
          此刻拦下等于把「配规则」这件事本身锁死
        - 闸门未生效 / 豁免 → 放行
        """

        decision = self.turn_blocked(session_id)
        blocked = bool(decision["blocked"]) and decision.get("tier") in (
            TIER_EXPLICIT,
            TIER_WILDCARD,
        )
        return {
            "session": str(session_id or ""),
            "blocked": blocked,
            "reason": decision["reason"],
            "tier": decision.get("tier", ""),
        }

    # -- 工具 -------------------------------------------------------------

    @tool(
        "session_gate_status",
        "查看会话闸门的整体状态：开关、默认策略、目标插件、条目/组数量、"
        "三层拦截统计、静默是否可用、缺什么能力。用户问「闸门现在怎么样」时用它。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def status(self, args):
        self.book.refresh()
        self._evaluate_guard()
        return {
            "ok": True,
            "enabled": self.enabled_now,
            "active": self.active,
            "default_policy": self.default_policy,
            "guard_empty_whitelist": self.guard_empty_whitelist,
            "target_plugins": list(self.target_plugins),
            "enforce_mode": self.enforce_mode,
            "entries": len(self.book.entries),
            "entries_enabled": sum(1 for entry in self.book.entries if entry["enabled"]),
            "groups": len(self.book.groups),
            "exempt": sorted(self._effective_exempt()),
            "suspended": self.suspended_reason,
            "stats": {
                "checks": self._checks,
                "blocks": self._blocks,
                "no_identity": self._no_identity,
            },
            "last": self._last[-5:],
            "state_path": str(self.book.path),
            "load_error": self.book.load_error,
            "last_session": self._last_session,
            "silent_requested": self.silent_requested,
            "silent_supported": False,
            "missing": [
                "宿主 frames_v3.Blocked 没有 silent 字段，host._run_hooks 还会重建 "
                "Blocked(reason=...)，所以 silent 到不了线上（协议已支持，宿主未接）",
                "钩子 payload 的 group_id 恒为 None，只能按 session_id 分键；"
                "同平台私聊与群聊若 session_id 不同即可分开，否则合一",
                "没有插件级调度，无法拦住别的插件在某个会话里的 handler/工具",
                "ToolCall 帧不带 ident，「当前会话」在工具里只能取最近一次钩子看到的值",
                "工具没有权限校验（原插件要求 tier>=2）",
            ],
        }

    @tool(
        "session_gate_overview",
        "概览：本会话会被拦的目标、命中的白名单条目、条目与组的总数。"
        "用户问「这个会话能用哪些」时用它。",
        {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "会话标识；留空用最近一次钩子看到的"},
            },
            "required": [],
        },
    )
    async def overview(self, args):
        self.book.refresh()
        session, source = self._tool_session(args)
        decision = self.turn_blocked(session)
        hits = [
            entry["name"]
            for entry in self.book.entries
            if entry["enabled"]
            and entry["mode"] in (MODE_RESTRICT, MODE_GROUP)
            and entry_allows_session(entry, session, self.book.groups)
        ]
        return {
            "ok": True,
            "session_id": session,
            "session_source": source,
            "active": self.active,
            "blocked": decision["blocked"],
            "reason": decision["reason"],
            "target_plugins": {
                item["plugin"]: {
                    "blocked": item["blocked"],
                    "tier": item["tier"],
                    "reason": item["reason"],
                }
                for item in decision["decisions"]
            },
            "matched_whitelist_entries": hits,
            "entries": len(self.book.entries),
            "groups": len(self.book.groups),
        }

    @tool(
        "session_gate_check",
        "纯判定：给定插件名与会话标识，返回会不会被拦、命中哪条条目、为什么。"
        "调规则时用它验证，**不改任何状态**。",
        {
            "type": "object",
            "properties": {
                "plugin": {"type": "string", "description": "插件名，缺省用 target_plugins 的第一个"},
                "session_id": {"type": "string", "description": "会话标识；留空用最近的"},
            },
            "required": [],
        },
    )
    async def check(self, args):
        self.book.refresh()
        name = str(args.get("plugin") or "").strip() or (
            self.target_plugins[0] if self.target_plugins else "jarvis"
        )
        session, source = self._tool_session(args)
        result = self.judge(name, session)
        result["ok"] = True
        result["session_source"] = source
        return result

    @tool(
        "session_gate_entry",
        "管理世界书式条目。action=list（默认）/ new / delete / toggle / mode / plugins / "
        "bind / unbind / rename。new 需要 mode + plugins，非 public 模式还需要 targets。",
        {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": "list / new / delete / toggle / mode / plugins / bind / unbind / rename",
                },
                "name": {"type": "string", "description": "条目名或 id（delete/toggle/mode/plugins/bind/unbind/rename 用）"},
                "mode": {"type": "string", "description": "public / restrict / group"},
                "plugins": {"type": "string", "description": "插件名，逗号分隔；`*` 表示全部"},
                "targets": {"type": "string", "description": "目标：当前 / 群:123 / * / <组名>，逗号分隔"},
                "enabled": {"type": "boolean", "description": "toggle 时显式指定开关"},
                "new_name": {"type": "string", "description": "rename 的新名字"},
            },
            "required": [],
        },
    )
    async def entry(self, args):
        action = str(args.get("action") or "list").strip().lower()
        self.book.refresh()

        if action in ("list", "列表"):
            rows = [
                {
                    "id": item["id"],
                    "name": item["name"],
                    "enabled": item["enabled"],
                    "order": item["order"],
                    "mode": item["mode"],
                    "mode_label": MODE_LABEL.get(item["mode"], item["mode"]),
                    "plugins": item["plugins"],
                    "groups": item["groups"],
                    "sessions": [pretty_session(spec) for spec in item["sessions"]],
                }
                for item in self.book.sorted_entries()
            ]
            return {"ok": True, "action": "list", "count": len(rows), "entries": rows}

        allowed, guard = self._tool_guard(args)
        if not allowed:
            return {"ok": False, "error": "本会话被闸门拦下，不允许修改规则", "guard": guard}

        if action in ("new", "新建", "add"):
            plugins = _as_str_list(args.get("plugins"))
            if not plugins:
                return {"ok": False, "error": "plugins 不能为空"}
            mode = norm_mode(args.get("mode"))
            groups, sessions, errors = self.split_targets(args.get("targets"))
            if mode != MODE_PUBLIC and not groups and not sessions:
                hint = ""
                if errors:
                    hint = f"（认不出来的目标：{errors}）"
                return {
                    "ok": False,
                    "error": "非 public 模式必须至少给一个可识别的 target"
                    f"（当前 / 群:123 / <组名>）{hint}",
                    "ignored_targets": errors,
                }
            item = self.book.add_entry(
                mode=mode,
                plugins=plugins,
                groups=groups,
                sessions=sessions,
                name=str(args.get("name") or "").strip(),
            )
            saved = self.book.save()
            self._evaluate_guard()
            return {
                "ok": True,
                "action": "new",
                "entry": item,
                "saved": saved,
                "ignored_targets": errors,
            }

        token = str(args.get("name") or "").strip()
        if not token:
            return {"ok": False, "error": f"action={action} 需要 name（条目名或 id）"}

        if action in ("delete", "删除", "rm"):
            removed = self.book.delete_entry(token)
            if removed is None:
                return {"ok": False, "error": f"未找到条目「{token}」"}
            saved = self.book.save()
            self._evaluate_guard()
            return {"ok": True, "action": "delete", "removed": removed["name"], "saved": saved}

        item = self.book.find_entry(token)
        if item is None:
            return {"ok": False, "error": f"未找到条目「{token}」"}

        if action in ("toggle", "开关", "enable"):
            flag = args.get("enabled")
            item["enabled"] = (not item["enabled"]) if not isinstance(flag, bool) else bool(flag)
            saved = self.book.save()
            self._evaluate_guard()
            return {"ok": True, "action": "toggle", "entry": item["name"],
                    "enabled": item["enabled"], "saved": saved}

        if action in ("mode", "模式"):
            item["mode"] = norm_mode(args.get("mode"))
            saved = self.book.save()
            return {"ok": True, "action": "mode", "entry": item["name"],
                    "mode": item["mode"], "saved": saved}

        if action in ("plugins", "插件"):
            plugins = _as_str_list(args.get("plugins"))
            if not plugins:
                return {"ok": False, "error": "plugins 不能为空"}
            item["plugins"] = plugins
            saved = self.book.save()
            self._evaluate_guard()
            return {"ok": True, "action": "plugins", "entry": item["name"],
                    "plugins": plugins, "saved": saved}

        if action in ("bind", "绑定", "unbind", "解绑"):
            groups, sessions, errors = self.split_targets(args.get("targets"))
            if action in ("bind", "绑定"):
                for group_name in groups:
                    if group_name not in item["groups"]:
                        item["groups"].append(group_name)
                for spec in sessions:
                    if spec not in item["sessions"]:
                        item["sessions"].append(spec)
            else:
                item["groups"] = [g for g in item["groups"] if g not in groups]
                item["sessions"] = [s for s in item["sessions"] if s not in sessions]
            saved = self.book.save()
            self._evaluate_guard()
            return {
                "ok": True,
                "action": action,
                "entry": item["name"],
                "groups": item["groups"],
                "sessions": [pretty_session(spec) for spec in item["sessions"]],
                "ignored_targets": errors,
                "saved": saved,
            }

        if action in ("rename", "改名"):
            new_name = str(args.get("new_name") or "").strip()
            if not new_name:
                return {"ok": False, "error": "rename 需要 new_name"}
            item["name"] = new_name
            saved = self.book.save()
            return {"ok": True, "action": "rename", "name": new_name, "saved": saved}

        return {"ok": False, "error": f"未知 action={action!r}"}

    def split_targets(self, raw: Any) -> tuple[list[str], list[str], list[str]]:
        """把目标令牌拆成 `(组名, 会话写法, 认不出来的)`。组名优先。

        原插件的 `_split_targets` 里 `__CURRENT__` 要换成 `event.unified_msg_origin`；
        这里换成 `self._last_session`（工具拿不到事件）。拿不到就报错，
        而不是静默存一个空会话 —— 空串会让条目永远不命中。
        """

        groups: list[str] = []
        sessions: list[str] = []
        errors: list[str] = []
        for token in _as_str_list(raw):
            if token in self.book.groups:
                if token not in groups:
                    groups.append(token)
                continue
            spec = normalize_spec(token)
            if spec is None:
                errors.append(token)
                continue
            if spec == "__CURRENT__":
                spec = spec_from_session(self._last_session)
                if not spec:
                    errors.append(token)
                    continue
            if spec not in sessions:
                sessions.append(spec)
        return groups, sessions, errors

    @tool(
        "session_gate_group",
        "管理会话组（可复用的会话集合，被条目引用后自动生效）。"
        "action=list（默认）/ new / add / remove / delete。",
        {
            "type": "object",
            "properties": {
                "action": {"type": "string", "description": "list / new / add / remove / delete"},
                "name": {"type": "string", "description": "组名"},
                "targets": {"type": "string", "description": "会话目标：当前 / 群:123 / *，逗号分隔"},
            },
            "required": [],
        },
    )
    async def group(self, args):
        action = str(args.get("action") or "list").strip().lower()
        self.book.refresh()

        if action in ("list", "列表"):
            rows = [
                {
                    "name": value["name"],
                    "sessions": [pretty_session(spec) for spec in value["sessions"]],
                    "count": len(value["sessions"]),
                    "referenced_by": self.book.entry_refs(name),
                }
                for name, value in self.book.groups.items()
            ]
            return {"ok": True, "action": "list", "count": len(rows), "groups": rows}

        allowed, guard = self._tool_guard(args)
        if not allowed:
            return {"ok": False, "error": "本会话被闸门拦下，不允许修改规则", "guard": guard}

        name = str(args.get("name") or "").strip()
        if not name:
            return {"ok": False, "error": f"action={action} 需要 name"}

        if action in ("new", "新建"):
            _groups, sessions, errors = self.split_targets(args.get("targets"))
            created = self.book.add_group(name, sessions)
            if created is None:
                return {"ok": False, "error": f"会话组「{name}」已存在或名字为空"}
            saved = self.book.save()
            return {"ok": True, "action": "new", "group": created["name"],
                    "sessions": [pretty_session(spec) for spec in created["sessions"]],
                    "ignored_targets": errors, "saved": saved}

        if action in ("add", "添加", "join", "remove", "移除", "leave"):
            value = self.book.groups.get(name)
            if value is None:
                return {"ok": False, "error": f"未找到会话组「{name}」"}
            _groups, sessions, errors = self.split_targets(args.get("targets"))
            if action in ("add", "添加", "join"):
                added = [spec for spec in sessions if spec not in value["sessions"]]
                value["sessions"].extend(added)
                changed = added
            else:
                changed = [spec for spec in sessions if spec in value["sessions"]]
                value["sessions"] = [spec for spec in value["sessions"] if spec not in sessions]
            saved = self.book.save()
            return {
                "ok": True,
                "action": action,
                "group": name,
                "changed": [pretty_session(spec) for spec in changed],
                "total": len(value["sessions"]),
                "referenced_by": self.book.entry_refs(name),
                "ignored_targets": errors,
                "saved": saved,
            }

        if action in ("delete", "删除", "rm"):
            ok, refs = self.book.delete_group(name)
            if not ok:
                return {
                    "ok": False,
                    "error": f"会话组「{name}」不存在，或仍被 {len(refs)} 条条目引用：{refs}",
                    "referenced_by": refs,
                }
            saved = self.book.save()
            return {"ok": True, "action": "delete", "group": name, "saved": saved}

        return {"ok": False, "error": f"未知 action={action!r}"}

    @tool(
        "session_gate_exempt",
        "管理豁免插件（不参与任何限制）。action=list（默认）/ add / remove。",
        {
            "type": "object",
            "properties": {
                "action": {"type": "string", "description": "list / add / remove"},
                "plugins": {"type": "string", "description": "插件名，逗号分隔"},
            },
            "required": [],
        },
    )
    async def exempt(self, args):
        action = str(args.get("action") or "list").strip().lower()
        self.book.refresh()

        if action in ("list", "列表"):
            return {
                "ok": True,
                "action": "list",
                "effective": sorted(self._effective_exempt()),
                "self": PLUGIN_ID,
                "config": list(self.cfg_exempt),
                "rules": list(self.book.exempt),
            }

        allowed, guard = self._tool_guard(args)
        if not allowed:
            return {"ok": False, "error": "本会话被闸门拦下，不允许修改规则", "guard": guard}

        names = _as_str_list(args.get("plugins"))
        if not names:
            return {"ok": False, "error": "plugins 不能为空"}

        if action in ("add", "添加"):
            added = [name for name in names if name not in self.book.exempt]
            self.book.exempt.extend(added)
            saved = self.book.save()
            return {"ok": True, "action": "add", "added": added, "saved": saved}

        if action in ("remove", "移除", "del"):
            removed = [name for name in names if name in self.book.exempt]
            self.book.exempt = [name for name in self.book.exempt if name not in removed]
            saved = self.book.save()
            return {"ok": True, "action": "remove", "removed": removed, "saved": saved}

        return {"ok": False, "error": f"未知 action={action!r}"}

    @tool(
        "session_gate_switch",
        "临时启停闸门（只改内存，重启还原）。value=on/off；不传只报当前状态。",
        {
            "type": "object",
            "properties": {"value": {"type": "string", "description": "on / off"}},
            "required": [],
        },
    )
    async def switch(self, args):
        value = str(args.get("value") or "").strip()
        if not value:
            return {
                "ok": True,
                "config_enabled": self.enabled,
                "runtime": self._runtime_on,
                "active": self.active,
                "suspended": self.suspended_reason,
            }
        if is_on(value):
            self._runtime_on = True
            self._evaluate_guard()
            return {"ok": True, "runtime": True, "active": self.active,
                    "suspended": self.suspended_reason}
        if is_off(value):
            self._runtime_on = False
            return {"ok": True, "runtime": False, "active": False}
        return {"ok": False, "error": "value 只能是 on / off"}

    @tool(
        "session_gate_reload",
        "重读规则文件并重新评估空白名单保护。手改了 rules.json 之后用它。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def reload(self, args):
        self.book.refresh(force=True)
        self._evaluate_guard()
        return {
            "ok": True,
            "entries": len(self.book.entries),
            "groups": len(self.book.groups),
            "exempt": sorted(self._effective_exempt()),
            "suspended": self.suspended_reason,
            "load_error": self.book.load_error,
        }

    @tool(
        "session_gate_open_all",
        "逃生舱：新增一条「全部公开」通配条目，让所有目标在所有会话恢复可用。"
        "严格模式把自己锁死时用它。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def open_all(self, args):
        self.book.refresh()
        for item in self.book.entries:
            if item["plugins"] == ["*"] and item["mode"] == MODE_PUBLIC:
                return {"ok": True, "already": True, "entry": item["name"]}
        item = self.book.add_entry(
            mode=MODE_PUBLIC,
            plugins=["*"],
            name="全部公开（逃生舱）",
            order=9999,
        )
        saved = self.book.save()
        self._evaluate_guard()
        return {"ok": True, "created": item["name"], "saved": saved, "active": self.active}

    @tool(
        "session_gate_clear",
        "清空全部条目与会话组。严格模式下会自动暂停拦截（否则所有会话都会失效）。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def clear(self, args):
        allowed, guard = self._tool_guard(args)
        if not allowed:
            return {"ok": False, "error": "本会话被闸门拦下，不允许清空规则", "guard": guard}
        self.book.refresh()
        entries, groups = len(self.book.entries), len(self.book.groups)
        self.book.entries = []
        self.book.groups = {}
        saved = self.book.save()
        self._evaluate_guard()
        return {
            "ok": True,
            "cleared_entries": entries,
            "cleared_groups": groups,
            "saved": saved,
            "suspended": self.suspended_reason,
        }

    @tool(
        "session_gate_diag",
        "排障：把生效条件、条目/组数量、豁免集合、最近判定与规则文件错误一次性打出来。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def diag(self, args):
        self.book.refresh()
        lines = [
            f"enabled={self.enabled_now} active={self.active} policy={self.default_policy}",
            f"entries={len(self.book.entries)}"
            f"（启用 {sum(1 for e in self.book.entries if e['enabled'])}）"
            f" groups={len(self.book.groups)}",
            f"target_plugins={self.target_plugins} enforce_mode={self.enforce_mode}",
            f"exempt={sorted(self._effective_exempt())}",
            f"state_path={self.book.path}",
            f"load_error={self.book.load_error or '无'}",
            f"suspended={self.suspended_reason or '无'}",
            f"last_session={self._last_session or '(未见过)'}",
        ]
        return {"ok": True, "text": short("\n".join(lines), 1800), "lines": lines}


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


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
    if not isinstance(section, Mapping):
        return {}
    return {key: value for key, value in section.items() if not isinstance(value, Mapping)}


#: 便于测试与外部复用：把「判定引擎」单独暴露出来。
__all__ = [
    "MODE_GROUP",
    "MODE_PUBLIC",
    "MODE_RESTRICT",
    "RuleBook",
    "SessionGatePlugin",
    "SilentBlocked",
    "blocked_outcome",
    "entry_allows_session",
    "judge_entry_pool",
    "normalize_entry",
    "normalize_spec",
    "norm_mode",
    "norm_policy",
    "pretty_session",
    "rules_from_dict",
    "session_match",
    "spec_from_session",
]
