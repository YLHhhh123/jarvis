"""人际关系管理：好友申请 / 群邀请审批与关系图谱（由 `astrbot_plugin_relationship` v1.0.0 移植）。

# 原插件解决什么问题

机器人自己收到的**好友申请**与**群邀请**，先拦下来交给审批员，而不是默默通过：

- 申请/邀请到达 → 私聊或转发给审批员，附一个「确认卡」文本；
- 审批员**引用那张卡**发 `同意` / `拒绝` / `拉黑`，插件解析卡片文本、执行平台动作；
- 自动规则可覆盖人工：全局自动拒绝 / 黑名单直接拒 / 自动同意；
- 群通知（被设为管理员、被禁言、被踢、被拉进新群）也走一套判定：
  被禁言超过阈值就退群、被踢就把群拉黑、被拉进新群要过人数/容量/互斥成员检查；
- `/群列表` `/好友列表` `/退群` `/删好友` `/推荐` `/抽查` 这批运维命令。

# AstrBot 的什么机制迫使它那样实现

1. **申请信息靠「把结构化数据渲染成文本、再解析回来」。**
   `FriendRequest.to_display_text()` 输出

       【好友申请】同意/拒绝/拉黑：
       昵称：xxx
       QQ号：123
       flag：...
       验证信息：...

   审批员**引用这条消息**发指令，`BaseRequest.from_display_text()` 再把文本解析
   回对象。**这是最值得注意的一条**：AstrBot 的消息引用只带文本，不带结构化
   上下文，所以插件只好自己发明一套「文本即序列化格式」。
2. **`flag` 是 OneBot 的一次性凭据。** `set_friend_add_request(flag=..., approve=...)`
   必须原样回传收到申请时那个 flag —— 所以它必须被塞进那张卡里。
3. **通知是 `post_type=notice` 的入站事件。** `NoticeMessage.from_raw(raw)` 从
   `raw_message` 里读 `notice_type` / `sub_type` / `duration`，`is_self_notice()`
   判定「是不是针对我自己」。入站事件不是平台动作。
4. **审批员身份来自宿主配置。** `PluginConfig.__init__` 把
   `context.get_config()["admins_id"]` 的第一个塞进 `manage_users` ——
   所以在 AstrBot 里「审批员」= 平台管理员 + 手工加的名单。
5. **判「我已在该群」要查群列表。** `_decide_group_cmd` 里
   `get_group_list()` 查一遍，已在群里就提示「我已经在【x】里啦」并**不**再回
   `approve`（避免平台返回 1200）。
6. **退群要 `asyncio.sleep(5)`。** 先回一句话再等 5 秒退 —— 不退这么快的话
   用户看不到那句话（消息发不出去，因为已经不在群里了）。

# Jarvis 里换成什么

- **审批状态机、申请文本的序列化/反序列化、自动决策规则、通知判定、关系图谱、
  批量输入解析、权限判定 —— 全部是纯逻辑**，完整实现且有测试。
  「把文本当序列化格式」这个设计**保留**：它是宿主无关的，而且是原插件
  最核心的交互形态（引用卡片 → 发指令）。
- **关系图谱是新加的**（原插件只有列表命令，没有图谱）。`RelationshipGraph`
  存「用户 ↔ 用户（好友）」与「用户 ↔ 群（成员）」两类边，支持邻居、度数、
  共同好友、连通分量、统计。
- **平台动作走 `platform_api`**：加好友、同意/拒绝申请、删好友、退群、查群列表、
  查好友列表、查群成员 —— **一个都不在 `CATALOG` 里**，调用时抛
  `PlatformCapabilityMissing` 并写清缺哪个动作。
- **通知判定做成纯函数** `decide_notice(...)`：入参是「已经查好的事实」
  （群人数、我的群总数、是否黑名单、群里的互斥成员），出参是
  `NoticeResult`。查这些事实是平台动作，判定本身不用平台。

# 状态

partial —— 审批状态机、申请文本往返、自动决策、通知判定、关系图谱、批量输入、
权限判定全部完整；**七个平台动作全是缺口**（同意/拒绝申请、加好友、删好友、
退群、查群列表/好友列表/群成员），README 逐条列出。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

import platform_api
import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "relationship"
VERSION = "0.2.0"
PLUGIN_DIR = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 申请类型
REQ_FRIEND = "friend"
REQ_GROUP = "group"
REQ_KINDS: tuple[str, ...] = (REQ_FRIEND, REQ_GROUP)

#: 审批状态
STATE_PENDING = "pending"
STATE_APPROVED = "approved"
STATE_REJECTED = "rejected"
STATE_BLOCKED = "blocked"
STATES: tuple[str, ...] = (STATE_PENDING, STATE_APPROVED, STATE_REJECTED, STATE_BLOCKED)

#: 状态 → 中文（回执文案用）
STATE_CN = {
    STATE_PENDING: "待审批",
    STATE_APPROVED: "已同意",
    STATE_REJECTED: "已拒绝",
    STATE_BLOCKED: "已拉黑",
}

#: 卡片头（原实现 `_HEADER`）。**这两个字符串是序列化契约的一部分** ——
#: 审批员引用的是老卡片时，解析必须还能认出来。
FRIEND_HEADER = "【好友申请】同意/拒绝/拉黑："
GROUP_HEADER = "【群邀请】同意/拒绝/拉黑："

#: 卡片字段中文名 → 内部字段名
FRIEND_FIELDS: dict[str, str] = {
    "昵称": "nickname",
    "QQ号": "requester_id",
    "flag": "flag",
    "验证信息": "comment",
}
GROUP_FIELDS: dict[str, str] = {
    "邀请人昵称": "nickname",
    "邀请人QQ": "requester_id",
    "群名称": "group_name",
    "群号": "group_id",
    "flag": "flag",
    "验证信息": "comment",
}

#: 三个审批动作（原实现 `/同意` `/拒绝` `/拉黑`）
DECISION_APPROVE = "approve"
DECISION_REJECT = "reject"
DECISION_BLOCK = "block"
DECISIONS: tuple[str, ...] = (DECISION_APPROVE, DECISION_REJECT, DECISION_BLOCK)
DECISION_CN = {DECISION_APPROVE: "同意", DECISION_REJECT: "拒绝", DECISION_BLOCK: "拉黑"}

#: 通知类型（原实现 `NoticeDecision.decide` 的 match 分支）
NOTICE_ADMIN = "group_admin"
NOTICE_BAN = "group_ban"
NOTICE_DECREASE = "group_decrease"
NOTICE_INCREASE = "group_increase"

#: 平台动作 → 语义。**全都不在 CATALOG 里** —— 那就是缺口。
ACTION_SET_FRIEND = "qq.set_friend_add_request"
ACTION_SET_GROUP = "qq.set_group_add_request"
ACTION_DELETE_FRIEND = "qq.delete_friend"
ACTION_LEAVE_GROUP = "qq.set_group_leave"
ACTION_GROUP_LIST = "qq.get_group_list"
ACTION_FRIEND_LIST = "qq.get_friend_list"
ACTION_GROUP_MEMBERS = "qq.get_group_member_list"
ACTION_SEND_CARD = "qq.send_contact_card"

MISSING_ACTIONS: tuple[str, ...] = (
    ACTION_SET_FRIEND,
    ACTION_SET_GROUP,
    ACTION_DELETE_FRIEND,
    ACTION_LEAVE_GROUP,
    ACTION_GROUP_LIST,
    ACTION_FRIEND_LIST,
    ACTION_GROUP_MEMBERS,
    ACTION_SEND_CARD,
)

DEFAULTS: dict[str, Any] = {
    # 审批员（原实现把平台 admin 也塞进来；这里由调用方通过 is_admin 传入）
    "manage_users": [],
    # 审批群号（空 = 不支持审批群，只私聊审批员）
    "manage_group": "",
    # 申请/邀请的自动规则
    "auto_agree_friend": False,
    "auto_reject_friend": False,
    "auto_agree_group": False,
    "auto_reject_group": False,
    # 黑名单
    "user_blacklist": [],
    "group_blacklist": [],
    # 待审批多久自动过期（小时，0 = 不过期）
    "request_ttl_hours": 72.0,
    # 通知规则
    "max_ban_hours": 24.0,
    "block_small_group": False,
    "min_group_size": 5,
    "max_group_size": 0,
    "max_group_capacity": 200,
    "kick_block_user": False,
    "kick_block_group": False,
    "mutual_blacklist": [],
    # 数据目录
    "data_dir": "",
}


def _load_config() -> dict[str, Any]:
    try:
        raw = (PLUGIN_DIR / "plugin.toml").read_bytes()
    except OSError:
        return {}
    try:
        import tomllib

        data = tomllib.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001 - 清单坏了由 loader 报
        return {}
    section = data.get("config")
    if not isinstance(section, dict):
        return {}
    return {k: v for k, v in section.items() if not isinstance(v, dict)}


def _as_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "y")
    return default


def _as_str_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def data_dir(config: Mapping[str, Any] | None = None) -> Path:
    configured = str((config or {}).get("data_dir") or "").strip()
    if configured:
        candidate = Path(configured)
        return candidate if candidate.is_absolute() else PLUGIN_DIR / candidate
    root = os.environ.get("JARVIS_DATA_DIR")
    if root:
        return Path(root) / PLUGIN_ID
    return PLUGIN_DIR / "data"


# ---------------------------------------------------------------------------
# 时间格式化（原实现 utils.convert_duration_advanced）
# ---------------------------------------------------------------------------


def format_duration(seconds: Any) -> str:
    """秒 → `1天2小时3分钟4秒`。负数 → `未知时长`，0 → `0秒`。"""
    try:
        value = int(seconds)
    except (TypeError, ValueError):
        return "未知时长"
    if value < 0:
        return "未知时长"
    if value == 0:
        return "0秒"
    days, rest = divmod(value, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    parts = [
        (days, "天"),
        (hours, "小时"),
        (minutes, "分钟"),
        (secs, "秒"),
    ]
    non_zero = [(count, label) for count, label in parts if count > 0]
    return "".join(f"{count}{label}" for count, label in non_zero)


# ---------------------------------------------------------------------------
# 申请：数据模型与卡片文本往返
# ---------------------------------------------------------------------------


@dataclass
class Request:
    """一条待审批的申请/邀请。

    同时承担「解析出来的申请」与「已经走完状态机的记录」两种角色 ——
    原实现是分成 `FriendRequest` / `GroupRequest` 两个 dataclass + 一个
    `RequestResult`，这里合成一个。理由：审批状态（`state`）是两者的共同部分，
    拆开会逼着调用方写两套状态判断。
    """

    kind: str
    requester_id: str
    flag: str = ""
    comment: str = ""
    nickname: str = ""
    group_id: str = ""
    group_name: str = ""
    state: str = STATE_PENDING
    created_at: float = 0.0
    decided_at: float = 0.0
    decided_by: str = ""
    note: str = ""

    @property
    def header(self) -> str:
        return FRIEND_HEADER if self.kind == REQ_FRIEND else GROUP_HEADER

    @property
    def is_pending(self) -> bool:
        return self.state == STATE_PENDING

    def display(self) -> str:
        """渲染成审批卡（原实现 `to_display_text`）。

        字段顺序与原文一致 —— 审批员看惯了那个形状，改顺序没有收益。
        """
        lines = [self.header]
        fields = FRIEND_FIELDS if self.kind == REQ_FRIEND else GROUP_FIELDS
        for label, key in fields.items():
            lines.append(f"{label}：{self._value(key)}")
        return "\n".join(lines)

    def _value(self, key: str) -> str:
        raw = getattr(self, key, "")
        if key == "comment":
            return raw or "无"
        return str(raw or "")

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "requester_id": self.requester_id,
            "flag": self.flag,
            "comment": self.comment,
            "nickname": self.nickname,
            "group_id": self.group_id,
            "group_name": self.group_name,
            "state": self.state,
            "created_at": self.created_at,
            "decided_at": self.decided_at,
            "decided_by": self.decided_by,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "Request | None":
        kind = str(raw.get("kind") or "").strip().lower()
        if kind not in REQ_KINDS:
            return None
        requester = str(raw.get("requester_id") or "").strip()
        if not requester:
            return None
        state = str(raw.get("state") or STATE_PENDING).strip().lower()
        if state not in STATES:
            state = STATE_PENDING
        return cls(
            kind=kind,
            requester_id=requester,
            flag=str(raw.get("flag") or ""),
            comment=str(raw.get("comment") or ""),
            nickname=str(raw.get("nickname") or ""),
            group_id=str(raw.get("group_id") or ""),
            group_name=str(raw.get("group_name") or ""),
            state=state,
            created_at=_as_float(raw.get("created_at"), 0.0),
            decided_at=_as_float(raw.get("decided_at"), 0.0),
            decided_by=str(raw.get("decided_by") or ""),
            note=str(raw.get("note") or ""),
        )


def parse_request_text(text: str) -> Request | None:
    """把审批卡文本解析回 `Request`（原实现 `BaseRequest.from_display_text`）。

    **这是这套设计的关键环节**：审批员引用的是一条**消息**，插件只能拿到它的
    文本。所以「卡片 = 序列化格式」，解析必须容忍：
    - 前后有多余空行/引用前缀；
    - 字段顺序被打乱（按 `label：` 取，不按行号）；
    - 缺 `验证信息`（原实现用 `setdefault("comment", "无")`）。

    必需字段不全就返回 `None` —— 宁可提示「无法解析」也别用半条数据去审批。
    """
    if not isinstance(text, str) or not text.strip():
        return None
    if GROUP_HEADER in text:
        kind = REQ_GROUP
        fields = GROUP_FIELDS
    elif FRIEND_HEADER in text:
        kind = REQ_FRIEND
        fields = FRIEND_FIELDS
    else:
        return None

    found: dict[str, str] = {}
    for line in text.splitlines():
        # 全角与半角冒号都认：卡片是我们自己渲染的，但用户可能手打/转发时被改
        key, sep, value = line.partition("：")
        if not sep:
            key, sep, value = line.partition(":")
        if not sep:
            continue
        label = key.strip()
        if label in fields:
            found[fields[label]] = value.strip()

    required = set(fields.values()) - {"comment"}
    if not required <= found.keys():
        return None
    if not found.get("requester_id"):
        return None
    if kind == REQ_GROUP and not found.get("group_id"):
        return None

    return Request(
        kind=kind,
        requester_id=str(found.get("requester_id") or ""),
        flag=str(found.get("flag") or ""),
        comment=str(found.get("comment") or "无"),
        nickname=str(found.get("nickname") or ""),
        group_id=str(found.get("group_id") or ""),
        group_name=str(found.get("group_name") or ""),
    )


def parse_request_event(raw: Any) -> Request | None:
    """从 OneBot 的 `post_type=request` 事件体构造申请（原实现 `_from_raw`）。

    纯函数：只读 dict，不查平台。**昵称与群名会是空的** —— 原实现靠
    `get_stranger_info` / `get_group_info` 补，那是平台动作。这里留空，
    由调用方补齐（`fill_names`）。
    """
    if not isinstance(raw, Mapping):
        return None
    if raw.get("post_type") != "request":
        return None
    request_type = str(raw.get("request_type") or "")
    user_id = str(raw.get("user_id") or "").strip()
    if not user_id:
        return None
    if request_type == "friend":
        return Request(
            kind=REQ_FRIEND,
            requester_id=user_id,
            flag=str(raw.get("flag") or ""),
            comment=str(raw.get("comment") or "无"),
        )
    if request_type == "group" and str(raw.get("sub_type") or "") == "invite":
        group_id = str(raw.get("group_id") or "").strip()
        if not group_id:
            return None
        return Request(
            kind=REQ_GROUP,
            requester_id=user_id,
            flag=str(raw.get("flag") or ""),
            comment=str(raw.get("comment") or "无"),
            group_id=group_id,
            group_name=str(raw.get("group_name") or ""),
        )
    return None


def fill_names(
    request: Request, *, nickname: str = "", group_name: str = ""
) -> Request:
    """补齐昵称与群名（原实现的三级兜底逻辑收敛成一次赋值）。

    原实现的三级兜底是：API 直取 → 私聊邀请卡片缓存 → 事件里的 `group_name`。
    前两级都是平台动作或缓存，这里只接受调用方给的结果；拿不到就保持
    `未知昵称` / `未知群名` —— 与原文一致。
    """
    if nickname:
        request.nickname = str(nickname)
    elif not request.nickname:
        request.nickname = "未知昵称"
    if request.kind == REQ_GROUP:
        if group_name:
            request.group_name = str(group_name)
        elif not request.group_name:
            request.group_name = "未知群名"
    return request


# ---------------------------------------------------------------------------
# 自动决策（原实现 `_auto_decide`）
# ---------------------------------------------------------------------------


@dataclass
class AutoDecision:
    """自动决策的结果。`applied=False` 表示「交给人工」。"""

    applied: bool
    state: str = ""
    reason: str = ""
    block: bool = False


def auto_decide(
    request: Request,
    *,
    auto_agree_friend: bool = False,
    auto_reject_friend: bool = False,
    auto_agree_group: bool = False,
    auto_reject_group: bool = False,
    user_blacklist: Iterable[str] = (),
    group_blacklist: Iterable[str] = (),
) -> AutoDecision:
    """按配置决定能不能自动处理（原实现 `_auto_decide`）。

    **判定顺序照搬**：全局自动拒绝 → 黑名单（顺带拉黑）→ 自动同意。
    顺序有意义：黑名单必须优先于「自动同意」，否则被拉黑的人会被自动放进来。
    """
    users = {str(u).strip() for u in user_blacklist if str(u).strip()}
    groups = {str(g).strip() for g in group_blacklist if str(g).strip()}

    if request.kind == REQ_FRIEND:
        if auto_reject_friend:
            return AutoDecision(True, STATE_REJECTED, "已自动拒绝好友请求")
        if request.requester_id in users:
            return AutoDecision(True, STATE_BLOCKED, "你已被加入黑名单，无法添加好友", block=True)
        if auto_agree_friend:
            return AutoDecision(True, STATE_APPROVED, "已自动同意好友请求")
        return AutoDecision(False)

    if request.kind == REQ_GROUP:
        if auto_reject_group:
            return AutoDecision(True, STATE_REJECTED, "已自动拒绝群邀请")
        if request.group_id in groups:
            return AutoDecision(True, STATE_BLOCKED, "该群已被列入黑名单，自动拒绝", block=True)
        if auto_agree_group:
            return AutoDecision(True, STATE_APPROVED, "已自动同意群邀请")
        return AutoDecision(False)

    return AutoDecision(False)


# ---------------------------------------------------------------------------
# 人工决策（原实现 `_decide_friend_cmd` / `_decide_group_cmd`）
# ---------------------------------------------------------------------------


@dataclass
class DecisionOutcome:
    """一次审批的完整结论。

    `state` 为空表示「不需要做任何事」（例如已经在好友列表里了）——
    原实现把 `result.approve` 置 `None` 正是这个语义。
    """

    ok: bool
    state: str = ""
    message: str = ""
    block: bool = False
    need_action: bool = False
    already: bool = False


def decide_manual(
    request: Request,
    decision: str,
    *,
    extra: str = "",
    already_friend: bool = False,
    already_in_group: bool = False,
) -> DecisionOutcome:
    """审批员的 `/同意` `/拒绝` `/拉黑`（原实现两个 `_decide_*_cmd`）。

    「已经是好友 / 已经在群里」时**不做动作**（原实现把 `approve` 置 `None`），
    因为平台会返回 1200 之类的错误码，而用户看到「已同意」会以为多了一条记录。
    """
    action = str(decision or "").strip().lower()
    if action not in DECISIONS:
        return DecisionOutcome(False, message=f"未知审批动作 {decision!r}（同意/拒绝/拉黑）")

    if request.kind == REQ_FRIEND and already_friend:
        return DecisionOutcome(
            True,
            state="",
            message=f"【{request.nickname or request.requester_id}】已经是我的好友啦",
            already=True,
        )
    if request.kind == REQ_GROUP and already_in_group:
        return DecisionOutcome(
            True,
            state="",
            message=f"我已经在【{request.group_name or request.group_id}】里啦",
            already=True,
        )

    if action == DECISION_APPROVE:
        target = (
            request.nickname or request.requester_id
            if request.kind == REQ_FRIEND
            else request.group_name or request.group_id
        )
        message = f"已同意{'好友' if request.kind == REQ_FRIEND else '群邀请'}：{target}"
        if extra:
            message += f"\n备注：{extra}"
        return DecisionOutcome(
            True, state=STATE_APPROVED, message=message, need_action=True
        )

    block = action == DECISION_BLOCK
    if request.kind == REQ_FRIEND:
        message = (
            f"已拉黑好友申请人：{request.nickname or request.requester_id}"
            if block
            else f"已拒绝好友：{request.nickname or request.requester_id}"
        )
    else:
        message = (
            f"已拉黑群聊：{request.group_name or request.group_id}"
            if block
            else f"已拒绝群邀请：{request.group_name or request.group_id}"
        )
    if extra:
        message += f"\n理由：{extra}"
    return DecisionOutcome(
        True,
        state=STATE_BLOCKED if block else STATE_REJECTED,
        message=message,
        block=block,
        need_action=True,
    )


# ---------------------------------------------------------------------------
# 通知判定（原实现 `NoticeDecision`）
# ---------------------------------------------------------------------------


@dataclass
class Notice:
    """一条针对我自己的群通知（原实现 `NoticeMessage`）。"""

    notice_type: str
    sub_type: str = ""
    user_id: str = ""
    group_id: str = ""
    operator_id: str = ""
    duration: int = 0

    @classmethod
    def from_raw(cls, raw: Any) -> "Notice | None":
        if not isinstance(raw, Mapping):
            return None
        if raw.get("post_type") != "notice":
            return None
        self_id = str(raw.get("self_id") or "")
        user_id = str(raw.get("user_id") or "")
        operator_id = str(raw.get("operator_id") or "")
        # 只关心「针对我自己、且不是我自己的操作」的通知（原实现 `is_self_notice`）
        if not self_id or user_id != self_id or operator_id == self_id:
            return None
        return cls(
            notice_type=str(raw.get("notice_type") or ""),
            sub_type=str(raw.get("sub_type") or ""),
            user_id=user_id,
            group_id=str(raw.get("group_id") or ""),
            operator_id=operator_id,
            duration=_as_int(raw.get("duration"), 0),
        )


@dataclass
class NoticeResult:
    """通知的处置结论。全部是「该做什么」，不做动作。"""

    title: str = ""
    operator_reply: str = ""
    check_group: bool = False
    leave_group: bool = False
    black_group: bool = False
    black_user: bool = False


def decide_notice(
    notice: Notice,
    *,
    group_name: str = "",
    operator_name: str = "",
    max_ban_seconds: int = 0,
    is_black_group: bool = False,
    block_small_group: bool = False,
    min_group_size: int = 0,
    max_group_size: int = 0,
    group_member_count: int = 0,
    my_group_count: int = 0,
    max_group_capacity: int = 0,
    mutual_members: Sequence[str] = (),
    kick_block_group: bool = False,
    kick_block_user: bool = False,
    operator_is_approver: bool = False,
) -> NoticeResult:
    """决定一条通知该怎么处置（原实现 `NoticeDecision.decide`）。

    入参全是**已经查好的事实** —— 判定本身不需要平台。查群名、查群人数、
    查群成员列表是平台动作，由调用方先做。

    四种 `(notice_type, sub_type)` 分支照搬：

    | notice_type | sub_type | 处置 |
    | --- | --- | --- |
    | `group_admin` | `set` / 其它 | 我被设为/撤了管理员 |
    | `group_ban` | — | 被禁言；超过 `max_ban_hours` 就退群；`duration=0` 是解除 |
    | `group_decrease` | `kick_me` | 被踢；可选把群/人拉黑 |
    | `group_increase` | `invite` | 被拉进新群；过四道检查，审批员拉的直接放行 |
    """
    gid = notice.group_id
    gname = group_name or "未知群名"
    oname = operator_name or notice.operator_id or "某人"
    result = NoticeResult()

    if notice.notice_type == NOTICE_ADMIN:
        if notice.sub_type == "set":
            result.title = f"哇！我成为了 {gname}({gid}) 的管理员"
            result.operator_reply = "芜湖~拿到管理了"
        else:
            result.title = f"呜呜ww.. 我在 {gname}({gid}) 的管理员被撤了"
            result.operator_reply = "呜呜ww..干嘛撤掉我管理"
        return result

    if notice.notice_type == NOTICE_BAN:
        if notice.duration == 0:
            result.title = f"好耶！{oname} 在 {gname}({gid}) 解除了我的禁言"
            return result
        result.title = f"呜呜ww..我在 {gname}({gid}) 被 {oname} 禁言了{format_duration(notice.duration)}"
        if max_ban_seconds > 0 and notice.duration > max_ban_seconds:
            result.title += f"\n禁言时间超过{format_duration(max_ban_seconds)}，我退群了"
            result.leave_group = True
        return result

    if notice.notice_type == NOTICE_DECREASE and notice.sub_type == "kick_me":
        result.title = f"呜呜ww..我被 {oname} 踢出了 {gname}({gid})"
        if kick_block_group:
            result.black_group = True
            result.title += "，已将此群拉进黑名单"
        if kick_block_user:
            result.black_user = True
            result.title += "，已将此人拉进黑名单"
        return result

    if notice.notice_type == NOTICE_INCREASE and notice.sub_type == "invite":
        result.title = f"主人..我被 {oname} 拉进了 {gname}({gid})。"
        # 审批员拉群直接放行（原实现 `if self.msg.operator_id not in self.cfg.manage_users`）
        if operator_is_approver:
            result.check_group = True
            return result

        # 1. 黑名单群
        if is_black_group:
            result.title += f"\n群聊 {gname}({gid}) 在黑名单里，我退群了"
            result.operator_reply = "把我踢了还想要我回来？退了退了"
            result.leave_group = True
            return result

        # 2. 群人数（小群 / 大群）
        if block_small_group and group_member_count <= min_group_size:
            result.title += f"\n群人数 {group_member_count} ≤ {min_group_size}，小群我退了"
            result.operator_reply = f"小群不加，人数 {group_member_count} ≤ {min_group_size}"
            result.leave_group = True
            return result
        if max_group_size and group_member_count > max_group_size:
            result.title += f"\n群人数 {group_member_count} > {max_group_size}，大群我退了"
            result.operator_reply = f"大群不加，人数 {group_member_count} > {max_group_size}"
            result.leave_group = True
            return result

        # 3. 我自己的群容量
        if max_group_capacity and my_group_count > max_group_capacity:
            result.title += (
                f"\n我已经加了{my_group_count}个群（超过了{max_group_capacity}个），这群我退了"
            )
            result.operator_reply = (
                f"我最多只能加{max_group_capacity}个群，现在已经加了{my_group_count}个群，"
                "请不要拉我进群了"
            )
            result.leave_group = True
            return result

        # 4. 群里有互斥成员
        mutual = [str(m) for m in mutual_members if str(m)]
        if mutual:
            member_id = mutual[0]
            result.title += f"\n检测到群内存在互斥成员 {member_id}，这群我退了"
            result.operator_reply = f"我不想和{member_id}在同一个群里，退了"
            result.leave_group = True
            return result

        result.check_group = True
        return result

    return result


# ---------------------------------------------------------------------------
# 批量输入解析（原实现 utils.parse_multi_input）
# ---------------------------------------------------------------------------


def parse_multi_input(raw: str, total: int) -> tuple[set[int], set[str]]:
    """解析「序号 / 区间 / ID」混合输入。

    返回 `(indexes, ids)`：`indexes` 是 **0 基**下标集合，`ids` 是显式 ID。

    边界规则照搬：数字落在 `1..total` 内当序号，否则当 ID（群号 / QQ 号通常是
    6+ 位，所以「超出范围的数字」几乎必然是 ID 而不是打错的序号）。
    """
    indexes: set[int] = set()
    ids: set[str] = set()
    for token in str(raw or "").split():
        token = token.strip()
        if not token:
            continue
        match = re.fullmatch(r"(\d+)\s*[~\-]\s*(\d+)", token)
        if match:
            start, end = int(match.group(1)), int(match.group(2))
            if start > end:
                start, end = end, start
            for i in range(start, end + 1):
                if 1 <= i <= total:
                    indexes.add(i - 1)
            continue
        if token.isdigit():
            value = int(token)
            if 1 <= value <= total:
                indexes.add(value - 1)
            else:
                ids.add(token)
    return indexes, ids


# ---------------------------------------------------------------------------
# 关系图谱
# ---------------------------------------------------------------------------


def node_id(kind: str, raw_id: Any) -> str:
    """节点键 = `kind:id`（`user:123` / `group:456`）。"""
    return f"{str(kind).strip().lower()}:{str(raw_id).strip()}"


@dataclass
class RelationshipGraph:
    """用户 ↔ 用户（好友）、用户 ↔ 群（成员）两 类边。

    原插件只有 `/群列表` `/好友列表` 两个「拍平打印」的命令 —— 它能回答
    「我有哪些群」，回答不了「这两个群有几个共同成员」「谁跟谁通过群连得上」。
    图谱就是补这一层的。

    边是**无向**的：`friend` 边两端都是用户，`member` 边一端用户一端群。
    """

    #: `{node_key: {"kind", "id", "name"}}`
    nodes: dict[str, dict[str, str]] = field(default_factory=dict)
    #: `{(a, b): {"kind", "since"}}`，键内保证 `a < b`（无向去重）
    edges: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)

    # -- 写 ---------------------------------------------------------------

    def add_node(self, kind: str, raw_id: Any, name: str = "") -> str:
        key = node_id(kind, raw_id)
        record = self.nodes.get(key)
        if record is None:
            self.nodes[key] = {
                "kind": str(kind).strip().lower(),
                "id": str(raw_id).strip(),
                "name": str(name or ""),
            }
        elif name:
            record["name"] = str(name)
        return key

    @staticmethod
    def _pair(a: str, b: str) -> tuple[str, str]:
        return (a, b) if a <= b else (b, a)

    def add_friend(self, user_a: Any, user_b: Any, *, since: float = 0.0) -> bool:
        """加一条好友边。返回是否是新增（重复添加返回 False）。"""
        a = self.add_node("user", user_a)
        b = self.add_node("user", user_b)
        if a == b:
            return False
        pair = self._pair(a, b)
        if pair in self.edges:
            return False
        self.edges[pair] = {"kind": "friend", "since": float(since)}
        return True

    def add_member(
        self, user_id: Any, group_id: Any, *, group_name: str = "", since: float = 0.0
    ) -> bool:
        """加一条成员边。返回是否是新增。"""
        a = self.add_node("user", user_id)
        b = self.add_node("group", group_id, name=group_name)
        pair = self._pair(a, b)
        if pair in self.edges:
            return False
        self.edges[pair] = {"kind": "member", "since": float(since)}
        return True

    def remove_node(self, kind: str, raw_id: Any) -> int:
        """删节点并连带删它的边，返回删掉的边数。"""
        key = node_id(kind, raw_id)
        if key not in self.nodes:
            return 0
        self.nodes.pop(key, None)
        gone = [pair for pair in self.edges if key in pair]
        for pair in gone:
            self.edges.pop(pair, None)
        return len(gone)

    def remove_edge(self, a: str, b: str) -> bool:
        return self.edges.pop(self._pair(a, b), None) is not None

    # -- 读 ---------------------------------------------------------------

    def neighbors(self, key: str, *, kind: str | None = None) -> list[str]:
        """邻居节点键。`kind` 可过滤（`user` / `group`）。"""
        result: list[str] = []
        for (a, b) in self.edges:
            if a == key:
                other = b
            elif b == key:
                other = a
            else:
                continue
            if kind is None or self.nodes.get(other, {}).get("kind") == kind:
                result.append(other)
        return sorted(result)

    def degree(self, key: str, *, kind: str | None = None) -> int:
        return len(self.neighbors(key, kind=kind))

    def friends_of(self, user_id: Any) -> list[str]:
        return [
            self.nodes[key]["id"] for key in self.neighbors(node_id("user", user_id), kind="user")
        ]

    def groups_of(self, user_id: Any) -> list[str]:
        return [
            self.nodes[key]["id"] for key in self.neighbors(node_id("user", user_id), kind="group")
        ]

    def members_of(self, group_id: Any) -> list[str]:
        return [
            self.nodes[key]["id"] for key in self.neighbors(node_id("group", group_id), kind="user")
        ]

    def mutual_friends(self, user_a: Any, user_b: Any) -> list[str]:
        """共同好友（用户 id 列表，排序稳定）。"""
        left = set(self.friends_of(user_a))
        right = set(self.friends_of(user_b))
        return sorted(left & right)

    def shared_groups(self, user_a: Any, user_b: Any) -> list[str]:
        """共同群（用户 id 列表，排序稳定）。"""
        left = set(self.groups_of(user_a))
        right = set(self.groups_of(user_b))
        return sorted(left & right)

    def components(self) -> list[list[str]]:
        """好友关系的连通分量（按规模降序、同规模按键名排序）。

        只走 `friend` 边 —— 「通过同一个群连得上」不是好友关系，混进来会让
        「谁和谁是一伙的」这个问题失去意义。
        """
        adjacency: dict[str, set[str]] = {}
        for (a, b), meta in self.edges.items():
            if meta.get("kind") != "friend":
                continue
            adjacency.setdefault(a, set()).add(b)
            adjacency.setdefault(b, set()).add(a)
        seen: set[str] = set()
        groups: list[list[str]] = []
        for start in sorted(adjacency):
            if start in seen:
                continue
            stack = [start]
            bucket: list[str] = []
            while stack:
                current = stack.pop()
                if current in seen:
                    continue
                seen.add(current)
                bucket.append(current)
                stack.extend(sorted(adjacency.get(current, ())))
            groups.append(sorted(bucket))
        groups.sort(key=lambda item: (-len(item), item[0]))
        return groups

    def stats(self) -> dict[str, Any]:
        users = sum(1 for node in self.nodes.values() if node["kind"] == "user")
        groups = sum(1 for node in self.nodes.values() if node["kind"] == "group")
        friend_edges = sum(1 for meta in self.edges.values() if meta.get("kind") == "friend")
        member_edges = sum(1 for meta in self.edges.values() if meta.get("kind") == "member")
        return {
            "users": users,
            "groups": groups,
            "friend_edges": friend_edges,
            "member_edges": member_edges,
            "components": len(self.components()),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "nodes": dict(self.nodes),
            "edges": [{"a": a, "b": b, **meta} for (a, b), meta in self.edges.items()],
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "RelationshipGraph":
        graph = cls()
        if not isinstance(raw, Mapping):
            return graph
        nodes = raw.get("nodes")
        if isinstance(nodes, Mapping):
            for key, node in nodes.items():
                if not isinstance(node, Mapping):
                    continue
                kind = str(node.get("kind") or "").strip().lower()
                node_key = str(key)
                if kind not in ("user", "group") or ":" not in node_key:
                    continue
                graph.nodes[node_key] = {
                    "kind": kind,
                    "id": str(node.get("id") or node_key.split(":", 1)[1]),
                    "name": str(node.get("name") or ""),
                }
        edges = raw.get("edges")
        if not isinstance(edges, (list, tuple)):
            return graph
        for edge in edges:
            if not isinstance(edge, Mapping):
                continue
            a = str(edge.get("a") or "")
            b = str(edge.get("b") or "")
            if not a or not b or a == b:
                continue
            if a not in graph.nodes or b not in graph.nodes:
                continue
            kind = str(edge.get("kind") or "friend")
            if kind not in ("friend", "member"):
                continue
            graph.edges[graph._pair(a, b)] = {
                "kind": kind,
                "since": _as_float(edge.get("since"), 0.0),
            }
        return graph


# ---------------------------------------------------------------------------
# 持久化
# ---------------------------------------------------------------------------


class Store:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.warnings: list[str] = []

    def load(self, default: Any) -> Any:
        if not self.path.is_file():
            return default
        try:
            raw = self.path.read_bytes()
        except OSError as exc:
            self.warnings.append(f"读取 {self.path.name} 失败：{exc}")
            return default
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self.warnings.append(f"解析 {self.path.name} 失败（已留档 .bad）：{exc}")
            try:
                (self.path.with_suffix(self.path.suffix + ".bad")).write_bytes(raw)
            except OSError:
                pass
            return default

    def save(self, data: Any) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_bytes(json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))
            os.replace(tmp, self.path)
            return True
        except (OSError, TypeError, ValueError) as exc:
            self.warnings.append(f"保存 {self.path.name} 失败：{exc}")
            return False


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="人际关系管理：好友申请/群邀请审批状态机、通知判定、关系图谱、"
    "权限判定完整；同意申请/加好友/删好友/退群/查列表需平台动作",
    capabilities=[plugin_api.CAP_TOOLS],
)
class RelationshipPlugin:
    """审批 + 图谱。判定纯逻辑，平台动作全缺。"""

    def __init__(
        self,
        config: Mapping[str, Any] | None = None,
        *,
        now: Callable[[], float] | None = None,
        store_dir: Path | str | None = None,
    ) -> None:
        import time as _time

        merged = dict(DEFAULTS)
        merged.update(_load_config())
        if config:
            merged.update(dict(config))
        self.config = merged

        self.manage_users = _as_str_list(merged.get("manage_users"))
        self.manage_group = str(merged.get("manage_group") or "").strip()
        self.auto_agree_friend = _as_bool(merged.get("auto_agree_friend"), False)
        self.auto_reject_friend = _as_bool(merged.get("auto_reject_friend"), False)
        self.auto_agree_group = _as_bool(merged.get("auto_agree_group"), False)
        self.auto_reject_group = _as_bool(merged.get("auto_reject_group"), False)
        self.user_blacklist = _as_str_list(merged.get("user_blacklist"))
        self.group_blacklist = _as_str_list(merged.get("group_blacklist"))
        self.request_ttl_hours = max(0.0, _as_float(merged.get("request_ttl_hours"), 72.0))
        self.max_ban_seconds = int(
            max(0.0, _as_float(merged.get("max_ban_hours"), 24.0)) * 3600
        )
        self.block_small_group = _as_bool(merged.get("block_small_group"), False)
        self.min_group_size = max(0, _as_int(merged.get("min_group_size"), 5))
        self.max_group_size = max(0, _as_int(merged.get("max_group_size"), 0))
        self.max_group_capacity = max(0, _as_int(merged.get("max_group_capacity"), 200))
        self.kick_block_user = _as_bool(merged.get("kick_block_user"), False)
        self.kick_block_group = _as_bool(merged.get("kick_block_group"), False)
        self.mutual_blacklist = _as_str_list(merged.get("mutual_blacklist"))

        self._now = now or _time.time
        self.dir = Path(store_dir) if store_dir is not None else data_dir(merged)
        self.request_store = Store(self.dir / "requests.json")
        self.graph_store = Store(self.dir / "graph.json")

        #: `{flag: Request}`
        self.requests: dict[str, Request] = {}
        self.graph = RelationshipGraph()

        self.load()

    # -- 时钟 -------------------------------------------------------------

    def now(self) -> float:
        return float(self._now())

    # -- 载入 / 落盘 -------------------------------------------------------

    def load(self) -> dict[str, list[str]]:
        warnings: dict[str, list[str]] = {}

        raw_requests = self.request_store.load({})
        requests: dict[str, Request] = {}
        if isinstance(raw_requests, Mapping):
            for flag, value in (raw_requests.get("requests") or {}).items():
                request = Request.from_dict(value) if isinstance(value, Mapping) else None
                if request is None:
                    continue
                requests[str(flag)] = request
        self.requests = requests

        self.graph = RelationshipGraph.from_dict(self.graph_store.load({}))

        for store in (self.request_store, self.graph_store):
            if store.warnings:
                warnings[store.path.name] = list(store.warnings)
        return warnings

    def save_requests(self) -> bool:
        return self.request_store.save(
            {"requests": {flag: req.to_dict() for flag, req in self.requests.items()}}
        )

    def save_graph(self) -> bool:
        return self.graph_store.save(self.graph.to_dict())

    # -- 权限 -------------------------------------------------------------

    def is_approver(self, uid: str, *, is_admin: bool = False) -> bool:
        """审批员判定（原实现 `is_manage_user` + 「管理员自动进名单」）。

        `is_admin` 由宿主给（平台管理员身份是平台事实，插件不自己查）。
        """
        if is_admin:
            return True
        target = str(uid or "").strip()
        return bool(target) and target in self.manage_users

    def add_approver(self, uid: str) -> dict[str, Any]:
        target = str(uid or "").strip()
        if not target:
            return {"ok": False, "error": "user_id 不能为空"}
        if target in self.manage_users:
            return {"ok": False, "error": f"{target} 已经是审批员"}
        self.manage_users.append(target)
        return {"ok": True, "user_id": target, "approvers": list(self.manage_users)}

    def remove_approver(self, uid: str) -> dict[str, Any]:
        target = str(uid or "").strip()
        if target not in self.manage_users:
            return {"ok": False, "error": f"{target} 不是审批员"}
        self.manage_users.remove(target)
        return {"ok": True, "user_id": target, "approvers": list(self.manage_users)}

    def is_black_user(self, uid: str) -> bool:
        return str(uid or "") in self.user_blacklist

    def is_black_group(self, gid: str) -> bool:
        return str(gid or "") in self.group_blacklist

    def add_black_user(self, uid: str) -> dict[str, Any]:
        target = str(uid or "").strip()
        if not target:
            return {"ok": False, "error": "user_id 不能为空"}
        if target not in self.user_blacklist:
            self.user_blacklist.append(target)
        return {"ok": True, "user_id": target, "count": len(self.user_blacklist)}

    def remove_black_user(self, uid: str) -> dict[str, Any]:
        target = str(uid or "").strip()
        if target not in self.user_blacklist:
            return {"ok": False, "error": f"{target} 不在黑名单里"}
        self.user_blacklist.remove(target)
        return {"ok": True, "user_id": target, "count": len(self.user_blacklist)}

    def add_black_group(self, gid: str) -> dict[str, Any]:
        target = str(gid or "").strip()
        if not target:
            return {"ok": False, "error": "group_id 不能为空"}
        if target not in self.group_blacklist:
            self.group_blacklist.append(target)
        return {"ok": True, "group_id": target, "count": len(self.group_blacklist)}

    def remove_black_group(self, gid: str) -> dict[str, Any]:
        target = str(gid or "").strip()
        if target not in self.group_blacklist:
            return {"ok": False, "error": f"{target} 不在黑名单里"}
        self.group_blacklist.remove(target)
        return {"ok": True, "group_id": target, "count": len(self.group_blacklist)}

    # -- 申请登记 ---------------------------------------------------------

    def register(self, request: Request, *, persist: bool = True) -> dict[str, Any]:
        """登记一条申请：先跑自动规则，没被自动处理就进待审队列。

        `flag` 是幂等键（平台给的一次性凭据）；重复登记返回同一记录，
        不新增 —— 否则重复推送会让队列里堆出两条一样的申请。
        """
        if not request.flag:
            return {"ok": False, "error": "申请缺少 flag，无法回传平台"}
        if request.flag in self.requests:
            existing = self.requests[request.flag]
            return {
                "ok": True,
                "duplicate": True,
                "request": existing.to_dict(),
                "card": existing.display(),
            }

        fill_names(request)
        request.created_at = self.now()
        auto = auto_decide(
            request,
            auto_agree_friend=self.auto_agree_friend,
            auto_reject_friend=self.auto_reject_friend,
            auto_agree_group=self.auto_agree_group,
            auto_reject_group=self.auto_reject_group,
            user_blacklist=self.user_blacklist,
            group_blacklist=self.group_blacklist,
        )
        if auto.applied:
            request.state = auto.state
            request.decided_at = self.now()
            request.decided_by = "auto"
            request.note = auto.reason
            if auto.block:
                if request.kind == REQ_FRIEND:
                    self.add_black_user(request.requester_id)
                else:
                    self.add_black_group(request.group_id)

        self.requests[request.flag] = request
        if persist:
            self.save_requests()
        return {
            "ok": True,
            "duplicate": False,
            "auto": auto.applied,
            "state": request.state,
            "state_cn": STATE_CN.get(request.state, request.state),
            "reason": auto.reason,
            "request": request.to_dict(),
            "card": request.display(),
            "needs_action": request.is_pending,
        }

    def pending(self, *, include_expired: bool = False) -> list[Request]:
        """待审批队列（按登记时间升序）。默认过滤掉超时的。"""
        if not include_expired:
            self.expire()
        items = [req for req in self.requests.values() if req.is_pending]
        items.sort(key=lambda req: (req.created_at, req.flag))
        return items

    def expire(self) -> list[str]:
        """把超时的待审批标成 `rejected`，返回被处理的 flag 列表。

        原实现没有超时 —— 一条申请会永远躺在内存里。这里加了 TTL，
        理由是：`flag` 是平台的一次性凭据，过期后回传必然失败，
        留着只会让审批员点出一个错误。
        """
        if self.request_ttl_hours <= 0:
            return []
        deadline = self.now() - self.request_ttl_hours * 3600.0
        gone: list[str] = []
        for flag, request in self.requests.items():
            if not request.is_pending:
                continue
            if request.created_at and request.created_at < deadline:
                request.state = STATE_REJECTED
                request.decided_at = self.now()
                request.decided_by = "ttl"
                request.note = f"超过 {self.request_ttl_hours:g} 小时未审批，自动失效"
                gone.append(flag)
        if gone:
            self.save_requests()
        return gone

    def decide(
        self,
        flag: str,
        decision: str,
        *,
        approver_id: str = "",
        is_admin: bool = False,
        extra: str = "",
        already_friend: bool = False,
        already_in_group: bool = False,
        persist: bool = True,
    ) -> dict[str, Any]:
        """执行一次人工审批。**返回 `need_action` 让调用方去调平台动作。**"""
        if not self.is_approver(approver_id, is_admin=is_admin):
            return {"ok": False, "error": "你没权限", "denied": True}
        target = str(flag or "").strip()
        request = self.requests.get(target)
        if request is None:
            return {"ok": False, "error": f"没有 flag 为 {target!r} 的待审批记录"}
        if not request.is_pending:
            return {
                "ok": False,
                "error": f"这条申请已经是「{STATE_CN.get(request.state, request.state)}」",
                "state": request.state,
            }

        outcome = decide_manual(
            request,
            decision,
            extra=extra,
            already_friend=already_friend,
            already_in_group=already_in_group,
        )
        if not outcome.ok:
            return {"ok": False, "error": outcome.message}

        if not outcome.need_action:
            # 「已经是好友 / 已在群里」：不改状态，也不调平台动作
            return {
                "ok": True,
                "already": True,
                "message": outcome.message,
                "request": request.to_dict(),
                "need_action": False,
            }

        request.state = outcome.state
        request.decided_at = self.now()
        request.decided_by = str(approver_id or "")
        request.note = str(extra or "")
        if outcome.block:
            if request.kind == REQ_FRIEND:
                self.add_black_user(request.requester_id)
            else:
                self.add_black_group(request.group_id)
        elif outcome.state == STATE_APPROVED:
            # 同意即解除黑名单（原实现 `block_* is False` 时 remove）
            if request.kind == REQ_FRIEND:
                if self.is_black_user(request.requester_id):
                    self.remove_black_user(request.requester_id)
            elif self.is_black_group(request.group_id):
                self.remove_black_group(request.group_id)

        if persist:
            self.save_requests()
        return {
            "ok": True,
            "already": False,
            "state": request.state,
            "state_cn": STATE_CN.get(request.state, request.state),
            "message": outcome.message,
            "block": outcome.block,
            "action": ACTION_SET_FRIEND if request.kind == REQ_FRIEND else ACTION_SET_GROUP,
            "params": {
                "flag": request.flag,
                "approve": request.state == STATE_APPROVED,
            },
            "need_action": True,
        }

    # -- 通知 -------------------------------------------------------------

    def handle_notice(
        self,
        notice: Notice,
        *,
        group_name: str = "",
        operator_name: str = "",
        group_member_count: int = 0,
        my_group_count: int = 0,
        mutual_members: Sequence[str] = (),
    ) -> NoticeResult:
        """按配置判定一条通知，并**就地更新黑名单**（原实现同样在 handler 里改配置）。

        `mutual_members` 是调用方查群成员后**已经与互斥名单取过交集**的结果
        （查群成员是平台动作）。这里排除两种人：

        - **操作者自己**（把我拉进群的人）。原实现只 discard 了 `self`，
          但把我拉进群的人如果恰好也在互斥名单里，我就会立刻退群 ——
          那让「谁拉我」和「谁在群里」这两件事纠缠在一起。
        - **我自己**（原实现 `mutual.discard(self.msg.user_id)`）。
        """
        filtered = [
            str(m)
            for m in mutual_members
            if str(m) not in (notice.user_id, notice.operator_id)
        ]
        result = decide_notice(
            notice,
            group_name=group_name,
            operator_name=operator_name,
            max_ban_seconds=self.max_ban_seconds,
            is_black_group=self.is_black_group(notice.group_id),
            block_small_group=self.block_small_group,
            min_group_size=self.min_group_size,
            max_group_size=self.max_group_size,
            group_member_count=group_member_count,
            my_group_count=my_group_count,
            max_group_capacity=self.max_group_capacity,
            mutual_members=filtered,
            kick_block_group=self.kick_block_group,
            kick_block_user=self.kick_block_user,
            operator_is_approver=self.is_approver(notice.operator_id),
        )
        if result.black_group:
            self.add_black_group(notice.group_id)
        if result.black_user:
            self.add_black_user(notice.operator_id)
        return result

    # -- 工具 -------------------------------------------------------------

    @tool(
        "rel_request",
        "登记一条好友申请 / 群邀请并按自动规则处理。raw 是 OneBot 的 request 事件体"
        "（post_type=request）；也可直接给 kind + requester_id + flag。"
        "自动规则不命中时进待审队列，返回审批卡文本。",
        {
            "type": "object",
            "properties": {
                "raw": {"type": "object", "description": "OneBot request 事件体"},
                "kind": {"type": "string", "enum": list(REQ_KINDS)},
                "requester_id": {"type": "string"},
                "flag": {"type": "string"},
                "comment": {"type": "string"},
                "nickname": {"type": "string"},
                "group_id": {"type": "string"},
                "group_name": {"type": "string"},
            },
            "required": [],
        },
    )
    async def rel_request(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        request: Request | None = None
        raw = payload.get("raw")
        if isinstance(raw, Mapping):
            request = parse_request_event(raw)
            if request is None:
                return {"ok": False, "error": "raw 不是可识别的好友申请/群邀请事件"}
        else:
            kind = str(payload.get("kind") or "").strip().lower()
            if kind not in REQ_KINDS:
                return {"ok": False, "error": f"kind 必须是 {'/'.join(REQ_KINDS)}"}
            request = Request(
                kind=kind,
                requester_id=str(payload.get("requester_id") or ""),
                flag=str(payload.get("flag") or ""),
                comment=str(payload.get("comment") or "无"),
                nickname=str(payload.get("nickname") or ""),
                group_id=str(payload.get("group_id") or ""),
                group_name=str(payload.get("group_name") or ""),
            )
        return self.register(request)

    @tool(
        "rel_parse",
        "把一段审批卡文本解析回申请对象（试跑用，不登记）。"
        "用户引用了一张卡但你没认出内容时用它排查。",
        {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "引用的卡片文本"}},
            "required": ["text"],
        },
    )
    async def rel_parse(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        text = str(payload.get("text") or "")
        request = parse_request_text(text)
        if request is None:
            return {
                "ok": False,
                "error": "无法解析申请信息（要含【好友申请】或【群邀请】标题与必需字段）",
                "text": text,
            }
        return {"ok": True, "request": request.to_dict(), "card": request.display()}

    @tool(
        "rel_pending",
        "列出待审批的申请/邀请（含卡片文本与 flag）。审批员用它决定审谁。",
        {
            "type": "object",
            "properties": {
                "include_expired": {"type": "boolean", "description": "是否含已超时失效的"},
            },
            "required": [],
        },
    )
    async def rel_pending(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        items = self.pending(include_expired=_as_bool(payload.get("include_expired"), False))
        return {
            "ok": True,
            "count": len(items),
            "requests": [
                {"flag": req.flag, "kind": req.kind, "card": req.display(), **req.to_dict()}
                for req in items
            ],
            "ttl_hours": self.request_ttl_hours,
        }

    @tool(
        "rel_decide",
        "审批一条申请：decision=approve/reject/block。会给出发给平台的 action 与参数，"
        "但不会真的调用（那需要平台动作）。非审批员会被拒绝。",
        {
            "type": "object",
            "properties": {
                "flag": {"type": "string", "description": "申请的 flag，或那张卡的完整文本"},
                "decision": {"type": "string", "enum": list(DECISIONS)},
                "approver_id": {"type": "string", "description": "审批人 id"},
                "is_admin": {"type": "boolean", "description": "审批人是否平台管理员"},
                "extra": {"type": "string", "description": "备注/拒绝理由"},
                "already_friend": {"type": "boolean", "description": "对方已经是好友"},
                "already_in_group": {"type": "boolean", "description": "已经在那个群里"},
            },
            "required": ["flag", "decision"],
        },
    )
    async def rel_decide(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        raw_flag = str(payload.get("flag") or "").strip()
        if not raw_flag:
            return {"ok": False, "error": "flag 不能为空"}
        flag = raw_flag
        if "\n" in raw_flag or "【" in raw_flag:
            # 审批员引用的是卡片文本：先解析再取 flag
            parsed = parse_request_text(raw_flag)
            if parsed is None or not parsed.flag:
                return {"ok": False, "error": "这段文本里没有可用的 flag"}
            flag = parsed.flag
        return self.decide(
            flag,
            str(payload.get("decision") or ""),
            approver_id=str(payload.get("approver_id") or ""),
            is_admin=bool(payload.get("is_admin")),
            extra=str(payload.get("extra") or ""),
            already_friend=bool(payload.get("already_friend")),
            already_in_group=bool(payload.get("already_in_group")),
        )

    @tool(
        "rel_blacklist",
        "黑名单管理。action=list/add/remove，target=user/group。",
        {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "add", "remove"]},
                "target": {"type": "string", "enum": ["user", "group"]},
                "id": {"type": "string", "description": "QQ 号或群号"},
            },
            "required": ["action"],
        },
    )
    async def rel_blacklist(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        action = str(payload.get("action") or "list").strip().lower()
        target = str(payload.get("target") or "user").strip().lower()
        raw_id = str(payload.get("id") or "").strip()
        if action == "list":
            return {
                "ok": True,
                "users": list(self.user_blacklist),
                "groups": list(self.group_blacklist),
            }
        if target == "user":
            if action == "add":
                return self.add_black_user(raw_id)
            if action == "remove":
                return self.remove_black_user(raw_id)
        elif target == "group":
            if action == "add":
                return self.add_black_group(raw_id)
            if action == "remove":
                return self.remove_black_group(raw_id)
        else:
            return {"ok": False, "error": f"target 必须是 user/group，收到 {target!r}"}
        return {"ok": False, "error": f"未知 action {action!r}（list/add/remove）"}

    @tool(
        "rel_approver",
        "审批员名单管理。action=list/add/remove。",
        {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "add", "remove"]},
                "user_id": {"type": "string"},
            },
            "required": ["action"],
        },
    )
    async def rel_approver(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        action = str(payload.get("action") or "list").strip().lower()
        uid = str(payload.get("user_id") or "").strip()
        if action == "list":
            return {
                "ok": True,
                "approvers": list(self.manage_users),
                "manage_group": self.manage_group,
            }
        if action == "add":
            return self.add_approver(uid)
        if action == "remove":
            return self.remove_approver(uid)
        return {"ok": False, "error": f"未知 action {action!r}（list/add/remove）"}

    @tool(
        "rel_notice",
        "处理一条群通知（我被设为/撤了管理员、被禁言、被踢、被拉进新群）。"
        "raw 是 OneBot notice 事件体；人数/群名这类事实要另给。返回该做什么，不执行。",
        {
            "type": "object",
            "properties": {
                "raw": {"type": "object", "description": "OneBot notice 事件体"},
                "group_name": {"type": "string"},
                "operator_name": {"type": "string"},
                "group_member_count": {"type": "integer"},
                "my_group_count": {"type": "integer"},
                "mutual_members": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "该群成员里出现在互斥名单中的用户 id",
                },
            },
            "required": ["raw"],
        },
    )
    async def rel_notice(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        notice = Notice.from_raw(payload.get("raw"))
        if notice is None:
            return {
                "ok": False,
                "error": "raw 不是「针对我自己」的 notice 事件（post_type=notice 且 user_id=self_id 且 operator_id≠self_id）",
            }
        result = self.handle_notice(
            notice,
            group_name=str(payload.get("group_name") or ""),
            operator_name=str(payload.get("operator_name") or ""),
            group_member_count=_as_int(payload.get("group_member_count"), 0),
            my_group_count=_as_int(payload.get("my_group_count"), 0),
            mutual_members=payload.get("mutual_members") or (),
        )
        return {
            "ok": True,
            "title": result.title,
            "operator_reply": result.operator_reply,
            "check_group": result.check_group,
            "leave_group": result.leave_group,
            "black_group": result.black_group,
            "black_user": result.black_user,
            "leave_action": ACTION_LEAVE_GROUP if result.leave_group else "",
        }

    @tool(
        "rel_graph",
        "关系图谱。action=friend（加好友边）/ member（加成员边）/"
        " friends（谁的好友）/ groups（谁在哪些群）/ members（群成员）/"
        " mutual（共同好友）/ shared_groups（共同群）/ components（好友连通分量）/"
        " stats（统计）/ clear（清空）。",
        {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "friend",
                        "member",
                        "friends",
                        "groups",
                        "members",
                        "mutual",
                        "shared_groups",
                        "components",
                        "stats",
                        "clear",
                    ],
                },
                "user_id": {"type": "string"},
                "other_id": {"type": "string", "description": "friend/mutual 的第二个用户"},
                "group_id": {"type": "string"},
                "group_name": {"type": "string"},
            },
            "required": ["action"],
        },
    )
    async def rel_graph(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        action = str(payload.get("action") or "stats").strip().lower()
        uid = str(payload.get("user_id") or "").strip()
        other = str(payload.get("other_id") or "").strip()
        gid = str(payload.get("group_id") or "").strip()

        if action == "friend":
            if not uid or not other:
                return {"ok": False, "error": "friend 需要 user_id 与 other_id"}
            added = self.graph.add_friend(uid, other, since=self.now())
            self.save_graph()
            return {"ok": True, "added": added, "stats": self.graph.stats()}
        if action == "member":
            if not uid or not gid:
                return {"ok": False, "error": "member 需要 user_id 与 group_id"}
            added = self.graph.add_member(
                uid, gid, group_name=str(payload.get("group_name") or ""), since=self.now()
            )
            self.save_graph()
            return {"ok": True, "added": added, "stats": self.graph.stats()}
        if action == "friends":
            return {"ok": True, "user_id": uid, "friends": self.graph.friends_of(uid)}
        if action == "groups":
            return {"ok": True, "user_id": uid, "groups": self.graph.groups_of(uid)}
        if action == "members":
            return {"ok": True, "group_id": gid, "members": self.graph.members_of(gid)}
        if action == "mutual":
            return {
                "ok": True,
                "users": [uid, other],
                "mutual_friends": self.graph.mutual_friends(uid, other),
            }
        if action == "shared_groups":
            return {
                "ok": True,
                "users": [uid, other],
                "shared_groups": self.graph.shared_groups(uid, other),
            }
        if action == "components":
            return {"ok": True, "components": self.graph.components()}
        if action == "stats":
            return {"ok": True, **self.graph.stats()}
        if action == "clear":
            self.graph = RelationshipGraph()
            self.save_graph()
            return {"ok": True, "cleared": True}
        return {"ok": False, "error": f"未知 action {action!r}"}

    @tool(
        "rel_batch",
        "解析批量目标输入（`/退群 1 3-5 12345678` 这种）：返回序号集合与 ID 集合。"
        "纯解析，不发命令。",
        {
            "type": "object",
            "properties": {
                "raw": {"type": "string", "description": "用户输入，如 `1 3-5 12345678`"},
                "total": {"type": "integer", "description": "列表里一共有多少项"},
            },
            "required": ["raw", "total"],
        },
    )
    async def rel_batch(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        total = max(0, _as_int(payload.get("total"), 0))
        indexes, ids = parse_multi_input(str(payload.get("raw") or ""), total)
        return {
            "ok": True,
            "indexes": sorted(indexes),
            "ids": sorted(ids),
            "count": len(indexes) + len(ids),
            "total": total,
        }

    @tool(
        "rel_capabilities",
        "查人际关系插件的完整度：哪些判定逻辑完整、哪些平台动作缺失。"
        "用户问「为什么加不了好友 / 退不了群」时用它。",
        {"type": "object", "properties": {}},
    )
    async def rel_capabilities(self, args: Mapping[str, Any] | None = None):
        missing = platform_api.missing_actions(MISSING_ACTIONS)
        return {
            "plugin": PLUGIN_ID,
            "status": "partial",
            "complete_parts": [
                "审批状态机（pending / approved / rejected / blocked + TTL 失效）",
                "审批卡的序列化与解析（【好友申请】/【群邀请】标题 + 字段行往返）",
                "OneBot request 事件解析（friend / group+invite）",
                "自动决策（自动拒绝 → 黑名单 → 自动同意，顺序固定）",
                "人工决策（同意/拒绝/拉黑，「已在好友/群里」不做动作）",
                "OneBot notice 事件解析与四类处置判定（管理员变动/禁言/被踢/被拉进群）",
                "关系图谱（好友边 + 成员边、邻居、共同好友、共同群、连通分量）",
                "批量输入解析（序号 / 区间 / ID）",
                "权限判定（审批员名单 + 管理员直通）",
                "黑名单管理（用户 / 群）",
            ],
            "missing_parts": [
                {
                    "what": "同意/拒绝好友申请",
                    "action": ACTION_SET_FRIEND,
                    "reason": "flag 必须原样回传平台，需要平台动作；目录里没有",
                },
                {
                    "what": "同意/拒绝群邀请",
                    "action": ACTION_SET_GROUP,
                    "reason": "同上（sub_type=invite）",
                },
                {
                    "what": "加好友 / 删好友",
                    "action": ACTION_DELETE_FRIEND,
                    "reason": "目录里没有",
                },
                {
                    "what": "退群",
                    "action": ACTION_LEAVE_GROUP,
                    "reason": "目录里没有；通知判定给出 leave_group 后无处执行",
                },
                {
                    "what": "查群列表（判「我已经在群里」）",
                    "action": ACTION_GROUP_LIST,
                    "reason": "目录里没有；调用方需自己提供 already_in_group",
                },
                {
                    "what": "查好友列表（判「已经是好友」）",
                    "action": ACTION_FRIEND_LIST,
                    "reason": "目录里没有；调用方需自己提供 already_friend",
                },
                {
                    "what": "查群成员（互斥成员检查）",
                    "action": ACTION_GROUP_MEMBERS,
                    "reason": "目录里没有；调用方需自己提供 mutual_members",
                },
                {
                    "what": "发联系人卡片（/推荐）",
                    "action": ACTION_SEND_CARD,
                    "reason": "目录里没有 OneBot contact 段",
                },
            ],
            "required_actions": list(MISSING_ACTIONS),
            "missing_actions": missing,
            "manage_group": self.manage_group,
            "approvers": list(self.manage_users),
            "pending": len(self.pending()),
        }
