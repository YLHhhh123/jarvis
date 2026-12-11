"""群消息转发监控。

# 原插件解决什么问题

`astrbot_plugin_monitor`（163 行，无配置项）四个功能：

| 命令 | 作用 |
|---|---|
| `/监听 [群号]` | 让**当前群**开始监听另一个群 |
| `/取消监听` | 停掉 |
| `/抽消息 [群号] [数量]` | 管理员把某群最近 N 条历史以合并转发搬到当前群 |
| `/回复 (引用群号) 内容` | 管理员借当前 bot 往指定群发一句话 |

外加一个 `@filter.event_message_type(ALL)` 的钩子：被监听群有人说话 →
自动转发到所有监听它的群，转发完 `event.stop_event()` 让这条消息不再进 LLM。

# AstrBot 的什么机制迫使它那样实现

**这个插件 100% 是平台能力，没有一丝业务逻辑。** 每一行都在调 AstrBot 的平台通道：

| 机制 | 用在哪 |
|---|---|
| `event.get_group_id()` / `get_sender_name()` | 判断"这条消息属于哪个群、谁说的" |
| `event.get_messages()` 找 `Reply` 段 | 判断"这是不是一条引用回复"（是就不转发，防循环） |
| `event.message_str` | 转发正文 |
| `bot.get_group_msg_history(group_id, count)` | `/抽消息` |
| `bot.send_group_msg(group_id, message)` | 转发与 `/回复` |
| `bot.send_group_forward_msg` / `send_private_forward_msg` | `/抽消息` 的合并转发 |
| `Comp.Node` | 转发节点的载荷 |
| `filter.permission_type(ADMIN)` | `/抽消息` 与 `/回复` 的管理员门 |
| `event.stop_event()` | 转发完阻止消息继续进 LLM |
| ``re.findall(r"\\d{6,10}", text)`` | 从引用文本/命令文本里抠群号 |

`monitor_map` 是**内存字典**（`dict[int, int]`，监听群 → 被监听群）：重启即丢，
原插件也没做持久化。

# 在 Jarvis 里换成什么做法

**没有一行能照搬。** 宿主的能力边界是：

- 收：只有 `HookCall`（`on_turn_begin` / `on_llm_request` / ...），payload 里
  没有 `group_id`、没有 `sender_name`、没有段结构
- 发：只有 `ToolResult.content` 一个字符串。没有"发到指定群"、没有"合并转发"、
  没有"引用"、没有"停止事件传播"

所以这个插件**只保留判定与状态逻辑**，把平台动作全部抽象掉：

| 原实现 | Jarvis | 状态 |
|---|---|---|
| `monitor_map` 内存字典 | `MonitorStore`（落 JSON） | 可用（比原来更稳：重启不丢） |
| 从文本抠群号 ``\\d{6,10}`` | `extract_group_ids()` 纯函数 | 可用 |
| 该不该转发（有引用就不转） | `should_forward()` 纯函数 | 可用 |
| 转发文案 `[来自群X的Y]\\n正文` | `build_forward_text()` 纯函数 | 可用 |
| `bot.send_group_msg` | `PlatformChannel` 接口（`available = False`） | **缺** |
| `bot.get_group_msg_history` | 同上接口的 `fetch_history` | **缺** |
| `send_group_forward_msg` + `Comp.Node` | `build_forward_nodes()` 产出节点结构（**不发**） | **降级** |
| `event.stop_event()` | 没有"阻止传播"的钩子结论（`Blocked` 是拦下当代请求） | **缺** |
| `@filter.permission_type(ADMIN)` | 钩子 payload 里没有权限位 | **缺** |

## 状态

`partial`。**判定逻辑、状态持久化、文案生成**都是真的；**每一个平台动作**都缺。

这不是偷懒 —— 转发动作在宿主里没有对应表达。硬写一个"看起来能跑"的版本会是
一个调不通的 HTTP 客户端，那比明说缺口更糟。
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

_PLUGIN_DIR = Path(__file__).resolve().parent
_SHARED = _PLUGIN_DIR.parent / "_shared"
if str(_SHARED) not in sys.path:
    sys.path.insert(0, str(_SHARED))

import plugin_config  # noqa: E402
from plugin_api import Continue, hook, plugin, tool  # noqa: E402

PLUGIN_ID = "monitor"
VERSION = "1.0.0"
_MAIN_FILE = __file__

DEFAULTS: dict[str, Any] = {
    "state_dir": "",
    "max_history": 1000,
    "max_text_bytes": 1200,
    "skip_quoted": True,
    "kb_base_url": "http://127.0.0.1:8787",
    "kb_api_key": "",
    "request_timeout": 15.0,
}

#: 群号形态：6~10 位数字。与原插件的 `\d{6,10}` 一致。
GROUP_ID_RE = re.compile(r"\d{6,10}")


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------


def extract_group_ids(text: str) -> list[int]:
    """从一段文本里抠出所有群号。

    原实现同时用在两处：引用消息的文本、命令文本。所以这里不区分来源 ——
    只要有 6~10 位连续数字就算。这会导致误把 UID 当群号，但原实现就这样，
    而且调用方（`/监听 [群号]`）本来就只有群号一个数字参数。
    """
    return [int(match) for match in GROUP_ID_RE.findall(text or "")]


def has_quote(segments: Sequence[Mapping[str, Any]] | None) -> bool:
    """这条消息里有没有引用段。

    原实现用 ``any(isinstance(seg, Reply) for seg in event.get_messages())``。
    这里按段类型名判 —— 不同适配器的引用段可能叫 ``reply`` 或 ``quote``。
    """
    for segment in segments or ():
        if not isinstance(segment, Mapping):
            continue
        if str(segment.get("type") or "") in ("reply", "quote"):
            return True
    return False


def should_forward(
    *,
    text: str,
    segments: Sequence[Mapping[str, Any]] | None = None,
    group_id: str = "",
    skip_quoted: bool = True,
) -> dict[str, Any]:
    """判断一条消息该不该被转发。返回 ``{forward, reason}``。

    三条拒绝理由（与原实现的早退顺序一致）：

    1. **没有正文** → 不转发（纯图片/表情转过去也是一片空白）
    2. **不在群里** → 不转发（私聊没有"群"这个维度）
    3. **是引用回复** → 不转发（`skip_quoted`）。这条是关键：两个群互相监听时，
       转发过去的消息如果带引用，会被对端再转发回来 —— 无限循环。
    """
    if not (text or "").strip():
        return {"forward": False, "reason": "empty_text"}
    if not str(group_id or "").strip():
        return {"forward": False, "reason": "not_in_group"}
    if skip_quoted and has_quote(segments):
        return {"forward": False, "reason": "quoted"}
    return {"forward": True, "reason": ""}


def build_forward_text(group_id: str, sender_name: str, text: str) -> str:
    """转发文案：``[来自群X的Y]`` + 正文。

    格式与原实现逐字一致 —— 收到转发的人靠这一行判断"这是从哪来的"。
    """
    who = (sender_name or "").strip() or "未知"
    return f"[来自群{group_id}的{who}]\n{text}"


def truncate_bytes(text: str, limit: int, suffix: str = "") -> str:
    """按 UTF-8 字节截断，不切开多字节字符。"""
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    budget = max(limit - len(suffix.encode("utf-8")), 64)
    cut = raw[:budget].decode("utf-8", errors="ignore").rstrip()
    return f"{cut}{suffix}"


def build_forward_nodes(
    messages: Sequence[Mapping[str, Any]],
    *,
    user_id: int | None = None,
) -> list[dict[str, Any]]:
    """把一批历史消息转成合并转发节点。

    节点形状照 OneBot 的 ``{"type":"node","data":{name,uin,content}}``：即使
    宿主发不出去，这个结构仍然有用（调用方可能自己渲染）。

    ``user_id`` 非空时只保留该用户的消息 —— 对应原实现的
    ``if user_id and msg["sender"]["user_id"] != user_id: continue``。
    """
    nodes: list[dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        sender = message.get("sender") if isinstance(message.get("sender"), Mapping) else {}
        sender_id = sender.get("user_id")
        if user_id is not None and str(sender_id) != str(user_id):
            continue
        segments = message.get("message")
        nodes.append(
            {
                "type": "node",
                "data": {
                    "name": str(sender.get("nickname") or ""),
                    "uin": str(sender_id if sender_id is not None else ""),
                    # 原实现把原始 message 段数组整段塞进去；这里保留段数组，
                    # 但也接受纯文本（有些平台历史只给 message_str）。
                    "content": segments
                    if isinstance(segments, list)
                    else str(message.get("message_str") or message.get("content") or ""),
                },
            }
        )
    return nodes


def listeners_for(monitor_map: Mapping[str, str], target_group: str) -> list[str]:
    """哪些群在监听 ``target_group``。返回监听方群号列表（排序保证稳定）。"""
    target = str(target_group or "").strip()
    if not target:
        return []
    return sorted(
        str(from_gid)
        for from_gid, to_gid in monitor_map.items()
        if str(to_gid) == target
    )


# ---------------------------------------------------------------------------
# 状态
# ---------------------------------------------------------------------------


def _empty_state() -> dict[str, Any]:
    return {"version": 1, "monitors": {}}


class MonitorStore:
    """``{监听群: 被监听群}`` 落一份 JSON。

    原插件是内存字典，重启就丢。落盘是**改进**而不是偏离意图 —— 用户配了
    监听关系，重启后自动失效没有任何理由。
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, Any] = _empty_state()
        self.load_error = ""

    def load(self) -> "MonitorStore":
        if not self.path.is_file():
            return self
        try:
            raw = json.loads(self.path.read_bytes().decode("utf-8"))
        except (OSError, ValueError) as exc:
            self.load_error = f"监听关系读不出来（按空表处理）：{exc}"
            return self
        if isinstance(raw, dict) and isinstance(raw.get("monitors"), dict):
            self.data = {
                "version": int(raw.get("version") or 1),
                "monitors": {str(k): str(v) for k, v in raw["monitors"].items()},
            }
        return self

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(
            json.dumps(self.data, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
        )

    @property
    def monitors(self) -> dict[str, str]:
        return self.data["monitors"]

    def set(self, from_group: str, to_group: str) -> str:
        """建立/覆盖一条监听。返回被覆盖掉的旧目标（没有则空串）。"""
        key, value = str(from_group), str(to_group)
        old = self.monitors.get(key, "")
        self.monitors[key] = value
        return old if old != value else ""

    def remove(self, from_group: str) -> str:
        """取消监听。返回原来监听的目标（没有则空串）。"""
        return self.monitors.pop(str(from_group), "")


# ---------------------------------------------------------------------------
# 平台通道（缺口，留接口）
# ---------------------------------------------------------------------------


class PlatformUnavailable(RuntimeError):
    """宿主没有平台收发能力。

    这不是 bug，是**能力缺口**：宿主协议里没有"按群号发消息"、
    "读群历史"、"合并转发"这些帧。要补得先定协议。
    """


@dataclass
class PlatformChannel:
    """平台通道的**占位**实现。

    刻意不用假的成功返回值：如果 ``send`` 假装成功，调用方会以为消息发出去了，
    而用户什么都不会收到 —— 那比明说缺口糟得多。
    """

    available: bool = False
    reason: str = "Jarvis 的 Python 宿主没有平台收发能力（按群号发消息 / 读群历史 / 合并转发）"

    def send_group_text(self, group_id: str, text: str) -> None:
        raise PlatformUnavailable(
            f"发不出消息到群 {group_id}：{self.reason}。"
            "要补这个能力，宿主得暴露一个「按群号发文本」的能力位。"
        )

    def fetch_history(self, group_id: str, *, count: int = 20) -> list[dict[str, Any]]:
        raise PlatformUnavailable(
            f"读不到群 {group_id} 的历史：{self.reason}。"
            "原实现走 OneBot 的 get_group_msg_history。"
        )

    def send_forward(
        self, group_id: str, nodes: Sequence[Mapping[str, Any]], *, private_user: str = ""
    ) -> None:
        raise PlatformUnavailable(
            f"发不出合并转发到 {'群 ' + group_id if group_id else '用户 ' + private_user}："
            f"{self.reason}。原实现走 send_group_forward_msg / send_private_forward_msg。"
        )


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="群消息转发监控：维护监听关系、判定该不该转发、生成转发文案（平台收发能力缺失，partial）",
    capabilities=["tools", "hooks"],
)
class MonitorPlugin:
    """监听关系 + 判定 + 文案；平台动作交给 `PlatformChannel`（当前不可用）。"""

    def __init__(self) -> None:
        self.cfg = plugin_config.load_config(
            PLUGIN_ID,
            DEFAULTS,
            manifest_path=plugin_config.default_manifest_path(_MAIN_FILE),
        )
        base = str(self.cfg.get("state_dir") or "").strip()
        self.var_dir = Path(base) if base else (_PLUGIN_DIR / "var")
        self.var_dir.mkdir(parents=True, exist_ok=True)
        self.store = MonitorStore(self.var_dir / "monitors.json").load()
        self.channel = PlatformChannel()

    # -- 监听关系 --------------------------------------------------------

    def monitor(self, from_group: str, to_group: str) -> dict[str, Any]:
        src, dst = str(from_group or "").strip(), str(to_group or "").strip()
        if not src or not dst:
            return {"ok": False, "error": "监听群与被监听群都得给"}
        if src == dst:
            return {"ok": False, "error": "不能让一个群监听自己（会造成自己转发给自己）"}
        old = self.store.set(src, dst)
        self.store.save()
        if old:
            return {
                "ok": True,
                "message": f"已把监听目标从群 {old} 改成群 {dst}",
                "from_group": src,
                "to_group": dst,
                "replaced": old,
            }
        return {"ok": True, "message": f"开始监听群 {dst}", "from_group": src, "to_group": dst}

    def unmonitor(self, from_group: str) -> dict[str, Any]:
        src = str(from_group or "").strip()
        if not src:
            return {"ok": False, "error": "要指定是哪个群取消监听"}
        removed = self.store.remove(src)
        if not removed:
            return {"ok": False, "error": "你当前没有监听任何群", "from_group": src}
        self.store.save()
        return {"ok": True, "message": f"已取消监听群 {removed}", "from_group": src, "to_group": removed}

    def list_monitors(self) -> dict[str, Any]:
        return {
            "ok": True,
            "count": len(self.store.monitors),
            "monitors": [
                {"from_group": src, "to_group": dst}
                for src, dst in sorted(self.store.monitors.items())
            ],
            "store_path": str(self.store.path),
            "store_error": self.store.load_error or None,
        }

    # -- 转发判定 --------------------------------------------------------

    def forward_decision(
        self,
        *,
        text: str,
        group_id: str,
        sender_name: str = "",
        segments: Sequence[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """一条消息来了：该转发给谁、转什么内容。

        **只算不发**。返回 ``{forward, targets, texts}``：`targets` 是要发给哪些群，
        `texts` 是每个群各自该发的文案（目前都同一条，但保留结构 —— 将来要
        按群定制前缀时不用改接口）。
        """
        verdict = should_forward(
            text=text,
            segments=segments,
            group_id=group_id,
            skip_quoted=bool(self.cfg.get("skip_quoted")),
        )
        if not verdict["forward"]:
            return {"ok": True, "forward": False, "reason": verdict["reason"], "targets": []}

        targets = listeners_for(self.store.monitors, group_id)
        if not targets:
            return {"ok": True, "forward": False, "reason": "no_listener", "targets": []}

        body = build_forward_text(group_id, sender_name, text)
        limit = int(self.cfg.get("max_text_bytes") or 1200)
        body = truncate_bytes(body, limit, "\n…（超出单条长度上限，已截断）")
        return {
            "ok": True,
            "forward": True,
            "reason": "",
            "targets": targets,
            "texts": [{"group_id": target, "text": body} for target in targets],
            "note": "这些消息**还没发**：宿主没有按群号发消息的能力。",
        }

    # -- 抽查历史 --------------------------------------------------------

    def extract_history(
        self,
        group_id: str,
        *,
        count: int = 20,
        user_id: int | None = None,
    ) -> dict[str, Any]:
        """把某群最近 ``count`` 条历史整理成转发节点。**不发送**。"""
        gid = str(group_id or "").strip()
        if not gid:
            return {"ok": False, "error": "要指定群号"}
        limit = max(1, min(int(count), int(self.cfg.get("max_history") or 1000)))
        try:
            messages = self.channel.fetch_history(gid, count=limit)
        except PlatformUnavailable as exc:
            return {
                "ok": False,
                "reason": "platform_unavailable",
                "error": str(exc),
            }
        nodes = build_forward_nodes(messages, user_id=user_id)
        return {
            "ok": True,
            "group_id": gid,
            "count": len(nodes),
            "nodes": nodes,
            "note": "节点结构已生成，但宿主导不出去（没有合并转发能力）。",
        }

    # -- 能力报告 --------------------------------------------------------

    def capability_report(self) -> dict[str, Any]:
        return {
            "status": "partial",
            "available": [
                "维护「哪个群监听哪个群」（落盘，重启不丢）",
                "判定一条消息该不该转发（空正文/非群聊/引用回复三种拒绝理由）",
                "生成转发文案 `[来自群X的Y]` + 正文，含字节上限截断",
                "把历史消息整理成 OneBot 形态的转发节点结构",
                "从文本里抠群号（6~10 位数字）",
            ],
            "missing": [
                "按群号发消息 —— 宿主只能通过 ToolResult 回一条字符串",
                "读群历史 —— 没有 get_group_msg_history 的等价能力",
                "合并转发 —— 没有 Node/Nodes，也没有 send_group_forward_msg",
                "阻止消息继续进 LLM —— 没有 event.stop_event 的等价语义",
                "群号/发送人/引用段 —— 钩子 payload 里没有这些",
                "管理员权限位 —— 钩子 payload 里没有权限信息",
            ],
            "why": (
                "原插件的每一行都在调 AstrBot 的平台通道（bot.send_group_msg / "
                "get_group_msg_history / send_group_forward_msg / event.stop_event）。"
                "Jarvis 的宿主协议只有 HookCall 与 ToolResult，没有任何平台收发表达。"
            ),
            "channel_available": self.channel.available,
        }

    # -- 钩子 ------------------------------------------------------------

    @hook("on_turn_begin", priority=80)
    def on_turn_begin(self, ctx: Any = None) -> Any:
        """看一眼这轮要不要转发。

        **永远返回 `Continue()`**。理由：宿主没有「阻止传播」的钩子结论
        （`Blocked` 是拦下当代请求让用户看到一句拒绝，语义完全不同），
        而且就算拦下也发不出去 —— 平台通道不可用。

        所以这个钩子只做一件事：把"本该转发什么"记进最近一次判定结果，
        让 `monitor_last_decision` 能查到。真正的转发要等平台能力补齐。
        """
        payload = ctx.payload if hasattr(ctx, "payload") else ctx
        if not isinstance(payload, Mapping):
            return Continue()
        text = str(payload.get("user_text") or "")
        group_id = str(payload.get("group_id") or payload.get("session_id") or "")
        if not text or not group_id:
            return Continue()
        try:
            self._last_decision = self.forward_decision(
                text=text,
                group_id=group_id,
                sender_name=str(payload.get("sender_name") or payload.get("user_name") or ""),
                segments=payload.get("segments") if isinstance(payload.get("segments"), list) else None,
            )
        except Exception:  # noqa: BLE001 - 判定失败不能影响对话
            return Continue()
        return Continue()

    # -- 工具 ------------------------------------------------------------

    @tool(
        "monitor_follow",
        "让当前群开始监听另一个群（后者的新消息会转发到当前群）。"
        "用户说「监听 123456」「把那个群的消息转过来」时用它。",
        {
            "type": "object",
            "properties": {
                "from_group": {"type": "string", "description": "监听方（接收转发）的群号"},
                "to_group": {"type": "string", "description": "被监听（消息来源）的群号"},
            },
            "required": ["from_group", "to_group"],
        },
    )
    def tool_follow(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        spec = args or {}
        return self.monitor(str(spec.get("from_group") or ""), str(spec.get("to_group") or ""))

    @tool(
        "monitor_unfollow",
        "取消某个群的监听。用户说「别转发了」「取消监听」时用它。",
        {
            "type": "object",
            "properties": {"from_group": {"type": "string", "description": "要取消的监听方群号"}},
            "required": ["from_group"],
        },
    )
    def tool_unfollow(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return self.unmonitor(str((args or {}).get("from_group") or ""))

    @tool(
        "monitor_list",
        "列出当前的监听关系（谁在监听谁）。",
        {"type": "object", "properties": {}},
    )
    def tool_list(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return self.list_monitors()

    @tool(
        "monitor_decide",
        "判定一条群消息该不该被转发、要转给哪些群，并给出文案。**只判定不发送**。"
        "想知道「这条会不会被转走」时用它。",
        {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "消息正文"},
                "group_id": {"type": "string", "description": "消息来自哪个群"},
                "sender_name": {"type": "string", "description": "发送人昵称"},
                "has_quote": {"type": "boolean", "description": "这条消息是否引用了别的消息"},
            },
            "required": ["text", "group_id"],
        },
    )
    def tool_decide(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        spec = args or {}
        segments = [{"type": "reply"}] if spec.get("has_quote") else []
        return self.forward_decision(
            text=str(spec.get("text") or ""),
            group_id=str(spec.get("group_id") or ""),
            sender_name=str(spec.get("sender_name") or ""),
            segments=segments,
        )

    @tool(
        "monitor_extract_history",
        "把某个群最近 N 条历史整理成转发节点结构（OneBot 的 node 形态）。**不发送** —— "
        "宿主没有合并转发能力，这里只产出结构。可只保留某个用户的消息。",
        {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "群号"},
                "count": {"type": "integer", "description": "取几条（缺省 20）"},
                "user_id": {"type": "integer", "description": "只保留这个用户的消息"},
            },
            "required": ["group_id"],
        },
    )
    def tool_extract_history(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        spec = args or {}
        try:
            count = int(spec.get("count") or 20)
        except (TypeError, ValueError):
            count = 20
        user_id = spec.get("user_id")
        try:
            uid = int(user_id) if user_id is not None else None
        except (TypeError, ValueError):
            uid = None
        return self.extract_history(
            str(spec.get("group_id") or ""), count=count, user_id=uid
        )

    @tool(
        "monitor_capability",
        "报告群监控能力现状：哪些能做、哪些缺。用户问「能不能把那个群的消息转过来」时用它，"
        "它会如实说明缺哪一块而不是假装在转发。",
        {"type": "object", "properties": {}},
    )
    def tool_capability(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return self.capability_report()

    @tool(
        "monitor_last_decision",
        "看最近一次钩子判定结果（这条消息本来会转发给谁、为什么没转）。排查用。",
        {"type": "object", "properties": {}},
    )
    def tool_last_decision(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        decision = getattr(self, "_last_decision", None)
        if not decision:
            return {"ok": True, "decision": None, "note": "还没有过判定"}
        return {"ok": True, "decision": decision}


# ---------------------------------------------------------------------------
# 群号解析（对应原插件的 get_group_ids）
# ---------------------------------------------------------------------------


def groups_from_event_text(quoted_text: str = "", command_text: str = "") -> list[int]:
    """按原实现的优先级取群号：**引用文本优先，命令文本兜底**。

    原代码：``extract_group_ids(reply_seg.message_str if reply_seg else "") or
    extract_group_ids(event.message_str)``。这个顺序不能反 —— 引用了一条含群号的
    消息时，用户输入的命令里可能没有群号。
    """
    return extract_group_ids(quoted_text) or extract_group_ids(command_text)
