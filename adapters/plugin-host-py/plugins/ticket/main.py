"""工单系统（由 `astrbot_plugin_ticket` v2.1.0 移植，901 行业务）。

# 原插件解决什么问题

`/工单 <内容>` 全员可提交，工单统一投递到一个固定群；管理员在群里
`/处理工单 <编号...>` 批量销单，提交人收到回执。工单有配额（每人最多 N 条
未处理）、可撤销、可出统计报告。

七条命令：提交 / 我的 / 详情 / 撤销 / 处理 / 列表 / 报告。

# AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 |
|---|---|
| `context.send_message(session, chain)` 能指定任意会话 | 「提交可能来自任意会话，投递要进固定群」只能这样解 —— `event.send()` 只回当前会话 |
| `event.unified_msg_origin` | 工单里必须存 `origin_umo`，处理完要按它回执给提交人 |
| `context.platform_manager.get_insts()` + `client.call_action("get_group_list")` | 目标群靠**遍历已加载适配器 + 拉全量群列表 + 按群名/群号匹配**得到，还要 TTL 缓存（每次提交都拉一次太贵） |
| `get_kv_data` / `put_kv_data` | 工单表是插件 KV，读写要 `asyncio.Lock` 串行化 |
| `GreedyStr` | 普通 `str` 参数只取第一个空格前的词，工单正文会被截断 |
| `event.is_admin()` | 处理/列表/报告的权限判据 |

第三条是最别扭的：**平台侧没有「按名字找群」的 API**，只能拉全量列表自己匹配。

# 在 Jarvis 里换成什么做法

| 原实现 | Jarvis | 差异 |
|---|---|---|
| `get_kv_data` / `put_kv_data` | 插件目录 `var/tickets.json`，`threading.Lock` + 原子替换 | 单进程，不需要 asyncio 锁；但要跨进程存活 |
| `get_group_list` 按名匹配群 | `platform_api` 的 `message.send_text`（按 `chat_id` 直投） | **不再猜群号**：目标群直接配 `ticket_group_id`。原实现那套「拉全量群列表按名匹配」是平台缺陷的绕法，Jarvis 侧没有这个缺陷 |
| `context.send_message(umo)` 主动回执 | 同左，走 `message.send_text` | 缺少平台能力时如实报 `PlatformCapabilityMissing` |
| `@filter.command` 七条 | 七个工具 | 内核 v3 只有 `ToolCall` |
| `asyncio.Lock` | `threading.Lock` | 宿主在事件循环线程里同步跑钩子、在线程池里跑工具，`threading.Lock` 覆盖两者 |

**生命周期、配额、批量、报告统计全部是纯逻辑，一行不减**：`next_id` 分配、
`max_open` 配额、状态机 open/done/cancelled、批量去重与去不存在的号、
`archive_keep_done` 归档裁剪、报告的分组统计与处理率、`_brief` 摘要、
编号解析（`#3`、`3 4 5`、`3，4、5` 混排）。

# 状态

`complete`（工单全生命周期），投递部分 `partial`。

**缺什么**：`message.send_text` 需要宿主注入平台客户端。没注入时本插件
**不假装成功**：提交时如实回「工单已记录，但投递失败：缺 message.send_text」，
并把工单状态留在 open —— 与「投递成功」在返回值里可区分（`delivered` 字段）。
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

_PLUGIN_DIR = Path(__file__).resolve().parent
_SHARED = _PLUGIN_DIR.parent / "_shared"
for _p in (str(_PLUGIN_DIR), str(_SHARED)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import platform_api  # noqa: E402
import plugin_config  # noqa: E402
from plugin_api import plugin, tool  # noqa: E402

PLUGIN_ID = "ticket"
VERSION = "2.1.0"
_MAIN_FILE = __file__

STATUS_OPEN = "open"
STATUS_DONE = "done"
STATUS_CANCELLED = "cancelled"

STATUS_TEXT = {
    STATUS_OPEN: "未处理",
    STATUS_DONE: "已处理",
    STATUS_CANCELLED: "已撤销",
}

RANGE_ALL = "all"
RANGE_OPEN = "open"
RANGE_TODAY = "today"

#: 一批最多处理多少条（原实现的 `BATCH_MAX`）。
BATCH_MAX = 20
#: 列表/报告里摘要正文的截断长度（原实现的 `BRIEF_LEN`）。
BRIEF_LEN = 34

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "ticket_group_id": "",
    "ticket_group_name": "",
    "max_open_tickets": 5,
    "manage_admin_only": True,
    "notify_group_on_handle": True,
    "notify_reporter_on_handle": True,
    "list_limit": 30,
    "max_content_chars": 800,
    "archive_keep_done": 200,
    "report_admin_only": True,
    "report_show_content": True,
    "state_path": "var/tickets.json",
}


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------


def brief(text: Any, limit: int = BRIEF_LEN) -> str:
    """把任意正文压成一行摘要。空白折叠成单空格，超长加省略号。"""
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[:limit] + "…"


def parse_id(raw: Any) -> int | None:
    """解析单个工单编号。接受 `3` / `#3` / `＃3`。非数字返回 None。"""
    text = str(raw or "").strip().lstrip("#＃")
    return int(text) if text.isdigit() else None


def parse_ids(raw: Any) -> list[int]:
    """从任意分隔的文本里抽出工单编号，保序去重。

    原实现用 `re.findall(r"\\d+")`：所以 `3,4、5`、`#3 4 5`、`3 3` 都能处理。
    去重是必要的 —— 重复编号在同一批里会被处理两遍，第二遍的状态检查会把它
    记成「已处理」，用户看到的跳过原因就错了。
    """
    out: list[int] = []
    for chunk in re.findall(r"\d+", str(raw or "")):
        value = int(chunk)
        if value not in out:
            out.append(value)
    return out


def normalize_range(raw: Any) -> str:
    """把报告范围归一化。非法值回退 all（原实现同口径）。"""
    key = str(raw or "").strip().lower()
    return {
        "全部": RANGE_ALL,
        "all": RANGE_ALL,
        "未处理": RANGE_OPEN,
        "open": RANGE_OPEN,
        "待处理": RANGE_OPEN,
        "今日": RANGE_TODAY,
        "今天": RANGE_TODAY,
        "today": RANGE_TODAY,
    }.get(key, RANGE_ALL)


def is_known_range(raw: Any) -> bool:
    """用户给的范围是不是合法取值（空串视为合法，表示缺省 all）。"""
    key = str(raw or "").strip().lower()
    if not key:
        return True
    return key in {
        "全部", "all",
        "未处理", "open", "待处理",
        "今日", "今天", "today",
    }


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today_text() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def archive(tickets: Sequence[Mapping[str, Any]], keep_done: int) -> list[dict[str, Any]]:
    """保留全部未处理 + 最近 N 条已结束，按 id 升序。

    原实现的 `_archive`：**未处理的一条都不能丢**（丢了用户就问不到自己的工单），
    已结束的按 id 倒序取前 N 条。`keep_done <= 0` 表示不裁剪。
    """
    rows = [dict(t) for t in tickets]
    if keep_done <= 0:
        return rows
    active = [t for t in rows if t.get("status") == STATUS_OPEN]
    closed = [t for t in rows if t.get("status") != STATUS_OPEN]
    closed.sort(key=lambda t: int(t.get("id") or 0), reverse=True)
    merged = active + closed[:keep_done]
    merged.sort(key=lambda t: int(t.get("id") or 0))
    return merged


def count_open(tickets: Iterable[Mapping[str, Any]], user_id: str) -> int:
    """某用户当前未处理工单数（配额判据）。"""
    uid = str(user_id)
    return sum(
        1
        for t in tickets
        if str(t.get("user_id")) == uid and t.get("status") == STATUS_OPEN
    )


def count_closed(tickets: Iterable[Mapping[str, Any]], user_id: str) -> int:
    uid = str(user_id)
    return sum(
        1
        for t in tickets
        if str(t.get("user_id")) == uid and t.get("status") != STATUS_OPEN
    )


def find_ticket(tickets: Iterable[Mapping[str, Any]], ticket_id: int) -> dict[str, Any] | None:
    for t in tickets:
        if int(t.get("id") or 0) == int(ticket_id):
            return dict(t)
    return None


def format_ticket(ticket: Mapping[str, Any], *, detail: bool = False) -> str:
    """工单的展示文本。`detail` 用于「详情」与「投递给群」两种场景。"""
    source = f"群 {ticket.get('group_id')}" if ticket.get("group_id") else "私聊"
    platform = ticket.get("platform") or "未知平台"
    lines = [
        f"【{'工单' if detail else '新工单'} #{ticket.get('id')}】",
        f"提交人：{ticket.get('user_name')}（{ticket.get('user_id')}）",
        f"来源：{source} · {platform}",
        f"时间：{ticket.get('created_at')}",
        f"状态：{STATUS_TEXT.get(str(ticket.get('status')), str(ticket.get('status') or '未知'))}",
    ]
    if ticket.get("status") != STATUS_OPEN:
        lines.append(
            f"处理人：{ticket.get('handled_by') or '-'}　时间：{ticket.get('handled_at') or '-'}"
        )
    lines.append(f"内容：\n{ticket.get('content', '')}")
    if ticket.get("status") == STATUS_OPEN:
        lines.append("——")
        lines.append(f"管理员可回复 /处理工单 {ticket.get('id')} 标记已处理")
    return "\n".join(lines)


def build_report(
    tickets: Sequence[Mapping[str, Any]],
    *,
    scope: str = RANGE_ALL,
    operator: str = "",
    limit: int = 30,
    show_content: bool = True,
) -> str:
    """统计报告文本。原实现的 `_build_report`，逐项保留。

    顺序也是刻意的：先总数与处理率（一眼看到底），再来源平台与提交排行
    （看是谁在用），最后未处理明细（要动手的清单放最后）。
    """
    today = today_text()

    def _in_scope(t: Mapping[str, Any]) -> bool:
        if scope == RANGE_OPEN:
            return t.get("status") == STATUS_OPEN
        if scope == RANGE_TODAY:
            return str(t.get("created_at") or "").startswith(today)
        return True

    scoped = [dict(t) for t in tickets if _in_scope(t)]
    open_cnt = sum(1 for t in scoped if t.get("status") == STATUS_OPEN)
    done_cnt = sum(1 for t in scoped if t.get("status") == STATUS_DONE)
    cancel_cnt = sum(1 for t in scoped if t.get("status") == STATUS_CANCELLED)
    closed_cnt = done_cnt + cancel_cnt

    scope_text = {
        RANGE_OPEN: "仅未处理",
        RANGE_TODAY: f"今日（{today}）",
        RANGE_ALL: "全部",
    }.get(scope, "全部")

    lines = [
        f"【工单报告】{scope_text}",
        f"生成时间：{now_text()}" + (f"　生成人：{operator}" if operator else ""),
        f"总计 {len(scoped)} 条：未处理 {open_cnt}　已处理 {done_cnt}　已撤销 {cancel_cnt}",
    ]
    if closed_cnt:
        lines.append(f"处理率：{done_cnt / closed_cnt * 100:.1f}%（已处理 / 已结束）")
    if open_cnt:
        lines.append(f"积压：{open_cnt} 条待处理")

    if scoped:
        per_platform: dict[str, int] = {}
        for t in scoped:
            key = str(t.get("platform") or "未知平台")
            per_platform[key] = per_platform.get(key, 0) + 1
        ranked = sorted(per_platform.items(), key=lambda kv: (-kv[1], kv[0]))
        lines.append("来源平台：" + "　".join(f"{k} {v} 条" for k, v in ranked))

    if scoped:
        per_user: dict[str, int] = {}
        names: dict[str, str] = {}
        for t in scoped:
            uid = str(t.get("user_id") or "")
            per_user[uid] = per_user.get(uid, 0) + 1
            names.setdefault(uid, str(t.get("user_name") or uid))
        ranked_user = sorted(per_user.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
        if ranked_user:
            lines.append(
                "提交排行：" + "　".join(f"{names[uid]} {cnt} 条" for uid, cnt in ranked_user)
            )

    opened = [t for t in scoped if t.get("status") == STATUS_OPEN]
    if opened:
        lines.append("")
        lines.append(f"未处理明细（{len(opened)} 条）：")
        for t in opened[:limit]:
            head = (
                f"  #{t.get('id')}  {t.get('user_name')}({t.get('user_id')})  "
                f"{t.get('created_at')}"
            )
            if show_content:
                head += f"  {brief(t.get('content', ''))}"
            lines.append(head)
        if len(opened) > limit:
            lines.append(f"  …还有 {len(opened) - limit} 条未显示")
    elif scope != RANGE_OPEN:
        lines.append("")
        lines.append("当前没有未处理工单。")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 存储
# ---------------------------------------------------------------------------


class TicketStore:
    """工单表。``{next_id, tickets: [...]}``，原子写。

    为什么不用 async：宿主在**事件循环线程**里同步跑钩子，在线程池里跑工具。
    `threading.Lock` 对两者都成立；`asyncio.Lock` 在工具线程里没法用。
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self.tickets: list[dict[str, Any]] = []
        self.next_id: int = 1
        self.load_error = ""

    def load(self) -> "TicketStore":
        with self._lock:
            self._load_locked()
        return self

    def _load_locked(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_bytes().decode("utf-8"))
        except (OSError, ValueError) as exc:
            # 坏了就从空表起步，但**留一份 .bak** —— 工单是用户提交的东西，
            # 直接丢掉比留一份无法解析的备份更糟。
            self.load_error = f"工单表读不出来（已备份，从空表起步）：{exc}"
            try:
                self.path.replace(self.path.with_suffix(self.path.suffix + ".bak"))
            except OSError:
                pass
            return
        if not isinstance(raw, dict):
            self.load_error = "工单表结构异常（期望对象），从空表起步"
            return
        tickets = raw.get("tickets")
        if isinstance(tickets, list):
            self.tickets = [dict(t) for t in tickets if isinstance(t, dict)]
        try:
            self.next_id = max(1, int(raw.get("next_id") or 1))
        except (TypeError, ValueError):
            self.next_id = 1

    def _save_locked(self) -> None:
        payload = {"next_id": int(self.next_id), "tickets": self.tickets}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_bytes(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
        )
        tmp.replace(self.path)

    # -- 读写 ---------------------------------------------------------------

    def snapshot(self) -> tuple[list[dict[str, Any]], int]:
        with self._lock:
            return [dict(t) for t in self.tickets], int(self.next_id)

    def add(self, *, keep_done: int, **fields: Any) -> dict[str, Any]:
        """分配 id 并落盘，返回新工单。"""
        with self._lock:
            ticket = {
                "id": int(self.next_id),
                "status": STATUS_OPEN,
                "handled_by": "",
                "handled_at": "",
            }
            ticket.update(fields)
            ticket["created_at"] = ticket.get("created_at") or now_text()
            self.tickets.append(ticket)
            self.next_id += 1
            self.tickets = archive(self.tickets, keep_done)
            self._save_locked()
            return dict(ticket)

    def mutate(
        self,
        ticket_id: int,
        *,
        keep_done: int,
        **changes: Any,
    ) -> dict[str, Any] | None:
        """改一条工单。不存在返回 None。"""
        with self._lock:
            for ticket in self.tickets:
                if int(ticket.get("id") or 0) != int(ticket_id):
                    continue
                ticket.update(changes)
                self.tickets = archive(self.tickets, keep_done)
                self._save_locked()
                return dict(ticket)
            return None


# ---------------------------------------------------------------------------
# 投递（平台能力）
# ---------------------------------------------------------------------------


def run_coroutine(coro: Any) -> Any:
    """在同步上下文里跑完一个协程。

    为什么不直接 ``asyncio.run``：工具方法可能在宿主的**事件循环线程**里被调用
    （宿主用 ``run_blocking`` 跑钩子），此时 ``asyncio.run`` 会抛
    「already running event loop」。所以统一丢给一个独立线程 + 独立 loop，
    两种上下文都成立，也不依赖调用方是谁。
    """
    box: dict[str, Any] = {}

    def _target() -> None:
        try:
            box["value"] = asyncio.run(coro)
        except BaseException as exc:  # noqa: BLE001 - 原样带回调用线程
            box["error"] = exc

    thread = threading.Thread(target=_target, name="plugin-platform-call", daemon=True)
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
    return box.get("value")


class Delivery:
    """把一段文本送进某个会话。缺能力时如实说「差什么」，不吞。"""

    def __init__(self, plugin_id: str) -> None:
        self.plugin_id = plugin_id

    def can_deliver(self) -> bool:
        return platform_api.supports("message.send_text")

    def to(self, chat_id: str, text: str) -> tuple[bool, str]:
        """投递一条文本。返回 ``(是否送达, 说明)``。

        **返回而不是抛**：「提交成功但投递失败」是工单的正常状态 ——
        工单已经记账了，不该因为群发不出去就把这条记录回滚。但失败原因
        必须原样带出去，否则用户会以为提交没成功而重复提交。
        """
        target = str(chat_id or "").strip()
        if not target:
            return False, "没有配置投递目标（ticket_group_id 为空）"
        try:
            result = run_coroutine(
                platform_api.call(
                    "message.send_text", plugin_id=self.plugin_id, chat_id=target, text=text
                )
            )
        except platform_api.PlatformCapabilityMissing as exc:
            return False, f"平台能力缺失：{exc.action}（宿主未注入平台客户端）"
        except Exception as exc:  # noqa: BLE001 - 投递失败不该让工单流程崩
            return False, f"投递异常：{type(exc).__name__}: {exc}"
        return True, f"会话 {target}" if result is None else str(result)


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="工单系统：提交/我的/详情/撤销/处理/列表/报告（7 个工具，"
    "投递到群需平台能力 message.send_text）",
    capabilities=["tools"],
)
class TicketPlugin:
    """工单全生命周期。七个工具一一对应原插件的七条命令。"""

    def __init__(self) -> None:
        self.cfg = plugin_config.load_config(
            PLUGIN_ID,
            DEFAULTS,
            manifest_path=plugin_config.default_manifest_path(_MAIN_FILE),
        )
        raw_path = str(self.cfg.get("state_path") or "var/tickets.json")
        path = Path(raw_path)
        if not path.is_absolute():
            path = _PLUGIN_DIR / path
        self.store = TicketStore(path).load()
        self.delivery = Delivery(PLUGIN_ID)

    # -- 配置快捷读取 -------------------------------------------------------

    def max_open(self) -> int:
        return max(1, min(100, int(self.cfg.get("max_open_tickets") or 5)))

    def list_limit(self) -> int:
        return max(1, min(200, int(self.cfg.get("list_limit") or 30)))

    def max_content(self) -> int:
        return max(10, min(5000, int(self.cfg.get("max_content_chars") or 800)))

    def keep_done(self) -> int:
        return max(0, int(self.cfg.get("archive_keep_done") or 0))

    def _target(self) -> str:
        return str(self.cfg.get("ticket_group_id") or "").strip()

    # -- 工具：提交 ---------------------------------------------------------

    @tool(
        "ticket_submit",
        "提交一条工单给管理员。用户说「我要反馈 / 提个工单 / 报个问题 / 求助」时用它。"
        "内容必填；返回工单编号与是否已投递到管理员群。",
        {
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "工单正文，写清问题与期望"},
                "user_id": {"type": "string", "description": "提交人 id（缺省从会话上下文取）"},
                "user_name": {"type": "string", "description": "提交人展示名"},
                "chat_id": {"type": "string", "description": "提交发生的会话（回执用）"},
                "group_id": {"type": "string", "description": "提交发生的群（私聊留空）"},
                "platform": {"type": "string", "description": "平台名"},
            },
            "required": ["content"],
        },
    )
    def tool_submit(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        if not bool(self.cfg.get("enabled", True)):
            return {"ok": False, "reason": "disabled", "message": "工单系统未启用（enabled = false）"}

        content = str(data.get("content") or "").strip()
        limit = self.max_content()
        if not content:
            return {
                "ok": False,
                "reason": "empty_content",
                "message": f"工单内容不能为空。每人最多同时有 {self.max_open()} 条未处理工单。",
            }
        if len(content) > limit:
            return {
                "ok": False,
                "reason": "too_long",
                "message": f"工单内容过长（{len(content)} 字），请精简到 {limit} 字以内。",
            }

        user_id = str(data.get("user_id") or "").strip()
        if not user_id:
            return {
                "ok": False,
                "reason": "no_identity",
                "message": "无法确定提交人：钩子/工具没有拿到 sender_id，工单不能匿名提交。",
            }

        tickets, _next = self.store.snapshot()
        opened = count_open(tickets, user_id)
        if opened >= self.max_open():
            return {
                "ok": False,
                "reason": "quota_exceeded",
                "message": (
                    f"你当前有 {opened} 条未处理工单，已达到上限 {self.max_open()} 条。"
                    "请等管理员处理后再提交。"
                ),
                "open_count": opened,
            }

        ticket = self.store.add(
            keep_done=self.keep_done(),
            user_id=user_id,
            user_name=str(data.get("user_name") or user_id),
            group_id=str(data.get("group_id") or ""),
            platform=str(data.get("platform") or ""),
            origin_chat_id=str(data.get("chat_id") or ""),
            content=content,
        )

        delivered, where = self.delivery.to(self._target(), format_ticket(ticket))
        opened += 1
        if delivered:
            message = (
                f"工单 #{ticket['id']} 已提交到 {where}。\n"
                f"你当前未处理工单：{opened}/{self.max_open()}。"
            )
        else:
            message = (
                f"工单 #{ticket['id']} 已记录，但投递失败：{where}\n"
                "请联系管理员检查目标群配置（ticket_group_id / 平台能力）。"
            )
        return {
            "ok": True,
            "ticket_id": ticket["id"],
            "delivered": delivered,
            "delivery_note": where,
            "open_count": opened,
            "max_open": self.max_open(),
            "message": message,
        }

    # -- 工具：我的 ---------------------------------------------------------

    @tool(
        "ticket_mine",
        "查看当前用户未处理的工单与剩余额度。用户问「我提过什么 / 我的工单 / 还有几条额度」时用它。",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "用户 id（缺省从会话上下文取）"},
            },
        },
    )
    def tool_mine(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        user_id = str(data.get("user_id") or "").strip()
        if not user_id:
            return {"ok": False, "reason": "no_identity", "message": "无法确定用户身份。"}

        tickets, _next = self.store.snapshot()
        mine = [
            t for t in tickets
            if str(t.get("user_id")) == user_id and t.get("status") == STATUS_OPEN
        ]
        closed = count_closed(tickets, user_id)
        max_open = self.max_open()
        if not mine:
            message = f"你当前没有未处理的工单，可继续提交（上限 {max_open} 条）。"
            if closed:
                message += f"\n历史已完成/撤销：{closed} 条。"
            return {
                "ok": True,
                "open_count": 0,
                "closed_count": closed,
                "max_open": max_open,
                "tickets": [],
                "message": message,
            }

        lines = [f"你当前有 {len(mine)}/{max_open} 条未处理工单："]
        for t in mine:
            lines.append(f"  #{t['id']}  {t['created_at']}  {brief(t.get('content', ''))}")
        lines.append("发 /工单详情 <编号> 查看全文，/撤销工单 <编号> 可撤回。")
        if closed:
            lines.append(f"（另有 {closed} 条已完成或已撤销）")
        return {
            "ok": True,
            "open_count": len(mine),
            "closed_count": closed,
            "max_open": max_open,
            "tickets": [
                {
                    "id": t["id"],
                    "created_at": t.get("created_at"),
                    "brief": brief(t.get("content", "")),
                }
                for t in mine
            ],
            "message": "\n".join(lines),
        }

    # -- 工具：详情 ---------------------------------------------------------

    @tool(
        "ticket_detail",
        "查看某条工单的完整内容。只有提交人本人或管理员能看。",
        {
            "type": "object",
            "properties": {
                "ticket_id": {"type": "integer", "description": "工单编号"},
                "user_id": {"type": "string", "description": "请求者 id"},
                "is_admin": {"type": "boolean", "description": "请求者是否管理员"},
            },
            "required": ["ticket_id"],
        },
    )
    def tool_detail(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        tid = parse_id(data.get("ticket_id"))
        if tid is None:
            return {"ok": False, "reason": "bad_id", "message": "用法：/工单详情 <编号>"}

        tickets, _next = self.store.snapshot()
        target = find_ticket(tickets, tid)
        if target is None:
            return {"ok": False, "reason": "not_found", "message": f"未找到工单 #{tid}。"}

        user_id = str(data.get("user_id") or "").strip()
        is_admin = bool(data.get("is_admin"))
        if str(target.get("user_id")) != user_id and not is_admin:
            return {
                "ok": False,
                "reason": "forbidden",
                "message": "没有权限：只能查看自己提交的工单，或由管理员查看。",
            }
        return {
            "ok": True,
            "ticket": target,
            "status_text": STATUS_TEXT.get(str(target.get("status")), ""),
            "message": format_ticket(target, detail=True),
        }

    # -- 工具：撤销 ---------------------------------------------------------

    @tool(
        "ticket_cancel",
        "撤销自己还没被处理的工单，释放额度。已处理或已撤销的不能撤销。",
        {
            "type": "object",
            "properties": {
                "ticket_id": {"type": "integer", "description": "工单编号"},
                "user_id": {"type": "string", "description": "请求者 id"},
                "user_name": {"type": "string", "description": "请求者展示名"},
            },
            "required": ["ticket_id"],
        },
    )
    def tool_cancel(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        tid = parse_id(data.get("ticket_id"))
        if tid is None:
            return {"ok": False, "reason": "bad_id", "message": "用法：/撤销工单 <编号>"}

        user_id = str(data.get("user_id") or "").strip()
        tickets, _next = self.store.snapshot()
        target = find_ticket(tickets, tid)
        if target is None:
            return {"ok": False, "reason": "not_found", "message": f"未找到工单 #{tid}。"}
        if str(target.get("user_id")) != user_id:
            return {
                "ok": False,
                "reason": "forbidden",
                "message": "没有权限：只能撤销自己提交的工单。",
            }
        if target.get("status") != STATUS_OPEN:
            return {
                "ok": False,
                "reason": "not_open",
                "message": (
                    f"工单 #{tid} 当前状态为「"
                    f"{STATUS_TEXT.get(str(target.get('status')), target.get('status'))}」，无法撤销。"
                ),
            }

        updated = self.store.mutate(
            tid,
            keep_done=self.keep_done(),
            status=STATUS_CANCELLED,
            handled_by=str(data.get("user_name") or user_id),
            handled_at=now_text(),
        ) or target

        delivered = False
        where = ""
        if bool(self.cfg.get("notify_group_on_handle", True)):
            delivered, where = self.delivery.to(
                self._target(),
                f"【工单 #{tid} 已撤销】\n"
                f"提交人：{updated.get('user_name')}（{updated.get('user_id')}）\n"
                f"时间：{updated.get('handled_at')}",
            )
        return {
            "ok": True,
            "ticket_id": tid,
            "status": STATUS_CANCELLED,
            "notified": delivered,
            "delivery_note": where,
            "message": f"工单 #{tid} 已撤销，额度已释放。"
            + ("" if delivered else f"\n（撤销通知投递{'失败' if where else '跳过'}：{where}）" if where else ""),
        }

    # -- 工具：处理 ---------------------------------------------------------

    @tool(
        "ticket_handle",
        "把一条或多条工单标记为已处理（管理员）。支持批量：编号用空格/逗号/顿号分隔，"
        "也接受 #3 这种写法。一次最多 20 条。",
        {
            "type": "object",
            "properties": {
                "ticket_ids": {"type": "string", "description": "工单编号，如 \"3 4 5\" 或 \"#3，4\""},
                "user_id": {"type": "string", "description": "操作者 id"},
                "user_name": {"type": "string", "description": "操作者展示名"},
                "is_admin": {"type": "boolean", "description": "操作者是否管理员"},
            },
            "required": ["ticket_ids"],
        },
    )
    def tool_handle(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        if bool(self.cfg.get("manage_admin_only", True)) and not bool(data.get("is_admin")):
            return {
                "ok": False,
                "reason": "forbidden",
                "message": "没有权限：仅管理员可以处理工单。",
            }

        ids = parse_ids(data.get("ticket_ids"))
        if not ids:
            return {
                "ok": False,
                "reason": "bad_id",
                "message": "用法：/处理工单 <编号> [编号...]\n例如：/处理工单 3 或 /处理工单 3 4 5",
            }
        if len(ids) > BATCH_MAX:
            return {
                "ok": False,
                "reason": "too_many",
                "message": f"一次最多处理 {BATCH_MAX} 条，请分批操作。",
            }

        operator = str(data.get("user_name") or data.get("user_id") or "管理员")
        tickets, _next = self.store.snapshot()
        index = {int(t.get("id") or 0): t for t in tickets}
        done: list[dict[str, Any]] = []
        skipped: list[str] = []

        for tid in ids:
            target = index.get(tid)
            if target is None:
                skipped.append(f"#{tid} 不存在")
                continue
            if target.get("status") != STATUS_OPEN:
                skipped.append(
                    f"#{tid} 已是「{STATUS_TEXT.get(str(target.get('status')), target.get('status'))}」"
                )
                continue
            updated = self.store.mutate(
                tid,
                keep_done=self.keep_done(),
                status=STATUS_DONE,
                handled_by=operator,
                handled_at=now_text(),
            )
            if updated is not None:
                done.append(updated)

        if not done:
            return {
                "ok": False,
                "reason": "nothing_done",
                "message": "没有可处理的工单：" + "；".join(skipped),
                "skipped": skipped,
            }

        lines = [f"已处理 {len(done)} 条工单："]
        for t in done:
            lines.append(f"  #{t['id']}  提交人 {t.get('user_name')}（{t.get('user_id')}）")
        if skipped:
            lines.append("跳过：" + "；".join(skipped))
        message = "\n".join(lines)

        if bool(self.cfg.get("notify_group_on_handle", True)):
            body = "\n".join(
                f"#{t['id']} {t.get('user_name')}（{t.get('user_id')}）" for t in done
            )
            head = "【工单已处理】" + (f"共 {len(done)} 条\n" if len(done) > 1 else "\n")
            self.delivery.to(
                self._target(),
                head + f"处理人：{operator}\n时间：{done[0].get('handled_at')}\n{body}",
            )

        receipts: list[dict[str, Any]] = []
        if bool(self.cfg.get("notify_reporter_on_handle", True)):
            for t in done:
                chat_id = str(t.get("origin_chat_id") or "").strip()
                if not chat_id:
                    continue
                ok, where = self.delivery.to(
                    chat_id,
                    f"你的工单 #{t['id']} 已由 {operator} 处理完成。\n"
                    f"内容摘要：{brief(t.get('content', ''))}",
                )
                receipts.append({"ticket_id": t["id"], "chat_id": chat_id, "delivered": ok, "note": where})

        return {
            "ok": True,
            "handled": [t["id"] for t in done],
            "skipped": skipped,
            "receipts": receipts,
            "message": message,
        }

    # -- 工具：列表 ---------------------------------------------------------

    @tool(
        "ticket_list",
        "列出全部未处理工单（管理员）。用户说「工单列表 / 还有什么没处理」时用它。",
        {
            "type": "object",
            "properties": {
                "is_admin": {"type": "boolean", "description": "请求者是否管理员"},
            },
        },
    )
    def tool_list(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        if bool(self.cfg.get("manage_admin_only", True)) and not bool(data.get("is_admin")):
            return {
                "ok": False,
                "reason": "forbidden",
                "message": "没有权限：仅管理员可以查看工单列表。",
            }

        tickets, _next = self.store.snapshot()
        opened = [t for t in tickets if t.get("status") == STATUS_OPEN]
        if not opened:
            return {"ok": True, "count": 0, "tickets": [], "message": "当前没有未处理的工单。"}

        limit = self.list_limit()
        lines = [f"未处理工单共 {len(opened)} 条："]
        for t in opened[:limit]:
            lines.append(
                f"  #{t['id']}  {t.get('user_name')}({t.get('user_id')})  "
                f"{t.get('created_at')}  {brief(t.get('content', ''))}"
            )
        if len(opened) > limit:
            lines.append(f"  …还有 {len(opened) - limit} 条未显示（可用 /工单详情 <编号> 查看）")
        return {
            "ok": True,
            "count": len(opened),
            "shown": min(len(opened), limit),
            "tickets": [
                {
                    "id": t["id"],
                    "user_id": t.get("user_id"),
                    "user_name": t.get("user_name"),
                    "created_at": t.get("created_at"),
                    "brief": brief(t.get("content", "")),
                }
                for t in opened[:limit]
            ],
            "message": "\n".join(lines),
        }

    # -- 工具：报告 ---------------------------------------------------------

    @tool(
        "ticket_report",
        "生成工单统计报告（管理员）：总数、处理率、来源平台、提交排行、未处理明细。"
        "范围可选 all（全部）/ open（未处理）/ today（今日），缺省 all。",
        {
            "type": "object",
            "properties": {
                "scope": {"type": "string", "description": "all / open / today，也接受 全部/未处理/今日"},
                "is_admin": {"type": "boolean", "description": "请求者是否管理员"},
                "user_name": {"type": "string", "description": "生成人展示名"},
            },
        },
    )
    def tool_report(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        if bool(self.cfg.get("report_admin_only", True)) and not bool(data.get("is_admin")):
            return {
                "ok": False,
                "reason": "forbidden",
                "message": "没有权限：仅管理员可以生成工单报告。",
            }

        raw = str(data.get("scope") or "").strip()
        if not is_known_range(raw):
            return {
                "ok": False,
                "reason": "bad_scope",
                "message": f"未知的报告范围「{raw}」。\n可用范围：all（全部）/ open（未处理）/ today（今日）",
            }

        scope = normalize_range(raw)
        tickets, _next = self.store.snapshot()
        text = build_report(
            tickets,
            scope=scope,
            operator=str(data.get("user_name") or ""),
            limit=self.list_limit(),
            show_content=bool(self.cfg.get("report_show_content", True)),
        )
        delivered, where = self.delivery.to(self._target(), text)
        lines = text.splitlines()
        summary = f"报告已生成（范围 {scope}）。"
        if delivered:
            summary += f"已推送到 {where}。"
        else:
            summary += f"\n推送未完成：{where}"
        summary += "\n" + (lines[2] if len(lines) > 2 else "")
        return {
            "ok": True,
            "scope": scope,
            "delivered": delivered,
            "delivery_note": where,
            "report": text,
            "message": summary,
        }

    # -- 工具：状态 ---------------------------------------------------------

    @tool(
        "ticket_status",
        "查看工单系统的自身状态：开关、目标群、配额、工单总数、投递能力是否可用。"
        "排查「工单提交了没反应」时用它。",
        {"type": "object", "properties": {}},
    )
    def tool_status(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        tickets, next_id = self.store.snapshot()
        opened = sum(1 for t in tickets if t.get("status") == STATUS_OPEN)
        info: dict[str, Any] = {
            "ok": True,
            "enabled": bool(self.cfg.get("enabled", True)),
            "ticket_group_id": self._target(),
            "ticket_group_name": str(self.cfg.get("ticket_group_name") or ""),
            "max_open_tickets": self.max_open(),
            "manage_admin_only": bool(self.cfg.get("manage_admin_only", True)),
            "list_limit": self.list_limit(),
            "max_content_chars": self.max_content(),
            "archive_keep_done": self.keep_done(),
            "total": len(tickets),
            "open": opened,
            "next_id": next_id,
            "state_path": str(self.store.path),
            "state_path_exists": self.store.path.is_file(),
            "can_deliver": self.delivery.can_deliver(),
        }
        if self.store.load_error:
            info["load_error"] = self.store.load_error
        notes: list[str] = []
        if not self._target():
            notes.append("未配置 ticket_group_id：工单能记账但投不出去")
        if not info["can_deliver"]:
            notes.append("宿主未注入平台客户端：message.send_text 不可用")
        info["notes"] = notes
        info["message"] = "\n".join(
            [
                f"工单系统 {'已启用' if info['enabled'] else '已停用'}",
                f"目标群：{self._target() or '（未配置）'}",
                f"工单：{len(tickets)} 条（未处理 {opened}）",
                f"投递能力：{'可用' if info['can_deliver'] else '缺失'}",
            ]
            + [f"· {n}" for n in notes]
        )
        return info
