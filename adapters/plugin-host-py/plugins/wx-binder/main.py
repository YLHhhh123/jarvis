"""wx-binder —— 用户想要微信时，生成微信机器人二维码、扫码后自动建档并备注身份。

移植自 ``astrbot_plugin_wx_binder`` v1.0.0。

# 原插件解决什么问题

有人在私聊里说「想要你的微信」，机器人就：

1. 向 AstrBot 的 ``weixin_oc`` 平台申请一张扫码登录二维码，把图发给用户；
2. 每 ``qr.interval`` 秒轮询一次扫码状态，最多等 3 分钟；
3. 扫码 ``created`` 后，拿结果里的 token / account_id / base_url **复制一份
   现有的 weixin_oc 平台配置**，改 id、清空 sync_buf 与 context_tokens，
   写进 ``cmd_config.json`` 并热加载 —— 等于凭空长出一个新微信 bot；
4. 把这个新 bot 与发起人的 QQ 身份互相写进 ``wx_bindings.json``（备注身份），
   同时写进 ``account_bind`` 的 ``bindings.json``（让两平台发言归一）。

# AstrBot 的什么机制迫使它那样实现

1. **模型不肯调工具，所以加了消息级正则兜底。** 原实现的注释写得很直白：
   「实测模型（ministral）角色扮演时不会主动调 llm_tool，纯靠工具声明不可靠」。
   于是有了 ``_WX_INTENT`` 正则 + 私聊判定 + 60 秒防抖 + ``event.stop_event()``
   拦截本轮 LLM 回复（否则 AI 会在二维码后面再演一句「喏，扫这个」）。
2. **扫码接口是平台内部函数，不是公开 API。** 它 import
   ``weixin_oc.login_registration`` 的 ``request_weixin_oc_login_qr`` /
   ``poll_weixin_oc_login_once`` —— 那是 AstrBot 内核里给 weixin_oc 平台自己
   用的模块。插件直接伸手进去拿，是因为没有别的地方能拿到。
3. **"复制一份平台配置"是唯一可行的建 bot 方式。** 微信侧要的字段
   （``weixin_oc_token`` / ``weixin_oc_account_id`` / ``weixin_oc_base_url``）
   只有一份现成配置里才有形状可抄，所以 ``_find_weixin_template`` 先去运行时
   配置里翻 ``type == "weixin_oc"`` 的条目，找不到再回落读 ``cmd_config.json``。
4. **新 bot 必须清 ``sync_buf`` / ``context_tokens``。** 那是上一个账号的
   消息游标，带过去会串号（把别人的消息当自己的续上）。
5. **写 config 之后还要 ``asyncio.create_task(load_platform(cfg))`` 热加载**，
   否则要重启才生效。

# 在 Jarvis 里换成什么做法

- **意图识别完整保留**：``WX_INTENT_RE`` 原样搬过来（连拼写错误一起），
  加 ``is_wx_intent`` / ``IntentDebounce``（60 秒，时钟可注入）。
- **建档逻辑完整保留**：``build_bot_config``（改 id、清游标、写 token）、
  ``bot_id_for``（``微信_<owner 后 4 位>``，无 id 时用时间戳取模）,
  ``merge_platform``（同 id 覆盖去重）。
- **备注身份完整保留**：``NoteStore`` 写 ``wx_bindings.json``；
  ``merge_account_binding`` 做 ``bindings`` 双向写入（原实现那两行
  ``lst.append`` / ``bindings.setdefault`` 的语义一字不改，包括幂等判断）。
- **扫码流程变成显式状态机** ``QrFlow``：pending → created / expired / denied /
  timeout。原实现是 ``while time.time() < deadline`` 里套 try/except continue，
  异常直接吞掉继续轮询；这里把「轮询异常」与「终态」分开，
  且**超时/过期/取消分别给出不同文案**（原实现已有这三条，保留）。
- **平台调用走 ``platform_api``**：``weixin.request_login_qr`` /
  ``weixin.poll_login`` / ``weixin.create_bot`` / ``message.send_image`` /
  ``session.context``。

# 缺什么（partial）

上面 5 个平台动作当前宿主都没有。**意图识别、防抖、二维码流程状态机、
建档配置生成、身份备注合并、JSON 落盘是完整的**，可直接测试。
缺动作时抛 ``PlatformCapabilityMissing``（带动作名），不静默。
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, MutableMapping, Sequence

import platform_api
import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "wx-binder"
VERSION = "1.0.0"

REQUIRED_ACTIONS: tuple[str, ...] = (
    "session.context",
    "message.send_image",
    "weixin.request_login_qr",
    "weixin.poll_login",
    "weixin.create_bot",
)

#: 私聊意图正则 —— 逐字照抄原实现（含重复的「想要|想要」与大小写混写）
WX_INTENT_PATTERN = (
    r"(想要|想要|求|要|给|发|加)[你妳的]?(微信|微信号|vx|wx|VX|WX)"
    r"|(加|加个|加下)[你妳]?微信"
    r"|(微信|微信号|vx|wx|VX|WX)(多少|呢|吗|呗|嘛)"
    r"|想[要和]|加上你微信"
)
WX_INTENT_RE = re.compile(WX_INTENT_PATTERN)

#: 意图消息长度上限（原实现：超过 100 字就认为不是单纯要微信）
INTENT_MAX_LEN = 100

#: 同一用户意图触发的最小间隔（秒）
INTENT_DEBOUNCE = 60.0

#: 扫码总等待时长（秒）
QR_DEADLINE = 180.0

#: 申请二维码的超时（秒）
QR_REQUEST_TIMEOUT = 30.0

#: 申请二维码时用的平台配置（原实现硬编码 bot_type=3）
QR_PLATFORM_CONFIG: dict[str, Any] = {"id": "wx_binder_qr", "weixin_oc_bot_type": "3"}

#: 新建 bot 的 id 前缀
BOT_ID_PREFIX = "微信_"

#: 新 bot 必须清空的字段（继承上一个账号的游标会串号）
RESET_FIELDS: tuple[str, ...] = ("weixin_oc_sync_buf", "weixin_oc_context_tokens")


# ---------------------------------------------------------------------------
# 意图识别
# ---------------------------------------------------------------------------


def is_wx_intent(text: str, *, is_private: bool = True) -> bool:
    """这条消息是不是「想要微信」的意图（只在私聊生效，与原实现一致）。"""
    if not is_private:
        return False
    body = str(text or "").strip()
    if not body or len(body) > INTENT_MAX_LEN:
        return False
    return bool(WX_INTENT_RE.search(body))


class IntentDebounce:
    """同一用户在 ``interval`` 秒内只触发一次。

    原实现把 ``_last_trigger`` 挂在实例上，且用 ``getattr(self, ..., {})``
    懒初始化 —— 第一次触发时那个字典是新建的，第二次才是真的记着。
    行为一样，这里做成独立可测的类。
    """

    def __init__(
        self,
        interval: float = INTENT_DEBOUNCE,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.interval = float(interval)
        self._clock = clock if clock is not None else time.time
        self._last: dict[str, float] = {}

    def allow(self, user_id: str, *, consume: bool = True) -> bool:
        """还没到冷却就返回 True；``consume=True`` 时顺手记账。"""
        key = str(user_id or "")
        if not key:
            return False
        now = self._clock()
        if now - self._last.get(key, 0.0) < self.interval:
            return False
        if consume:
            self._last[key] = now
        return True

    def reset(self) -> None:
        self._last.clear()


# ---------------------------------------------------------------------------
# 建档
# ---------------------------------------------------------------------------


def bot_id_for(owner_id: str, *, now: float | None = None) -> str:
    """``微信_<owner 后 4 位>``；没有 owner 时用时间戳取模。

    与原实现的 ``f"微信_{owner_id[-4:]}"`` / ``f"微信_{int(time.time()) % 10000}"``
    逐字一致 —— 微信侧平台 id 是给人看的，保留这套命名有它的意义
    （能一眼看出这个 bot 属于谁）。
    """
    owner = str(owner_id or "").strip()
    if owner:
        return f"{BOT_ID_PREFIX}{owner[-4:]}"
    stamp = int(now if now is not None else time.time())
    return f"{BOT_ID_PREFIX}{stamp % 10000:04d}"


def build_bot_config(
    result: Mapping[str, Any],
    *,
    owner_id: str,
    template: Mapping[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """按模板生成新 weixin_oc bot 配置。

    ``result`` 是 ``weixin.poll_login`` 返回 ``created`` 时的那份：
    至少含 ``weixin_oc_token`` / ``weixin_oc_account_id``，可含
    ``weixin_oc_base_url``。

    三步与原实现对齐：

    1. 深拷模板（复制形状，不共享引用）
    2. 覆盖 id / type / enable / token / account_id / base_url
    3. **清空 sync_buf 与 context_tokens** —— 否则新账号接着上个账号的游标跑
    """
    cfg: dict[str, Any] = dict(template or {})
    # 模板里的嵌套结构也要拷，避免改到别人头上
    if "weixin_oc_context_tokens" in cfg and isinstance(cfg["weixin_oc_context_tokens"], Mapping):
        cfg["weixin_oc_context_tokens"] = dict(cfg["weixin_oc_context_tokens"])

    cfg["id"] = bot_id_for(owner_id, now=now)
    cfg["type"] = "weixin_oc"
    cfg["enable"] = True
    cfg["weixin_oc_token"] = str(result.get("weixin_oc_token") or "")
    cfg["weixin_oc_account_id"] = str(result.get("weixin_oc_account_id") or "")
    base = str(result.get("weixin_oc_base_url") or "").strip()
    if base:
        cfg["weixin_oc_base_url"] = base
    cfg["weixin_oc_sync_buf"] = ""
    cfg["weixin_oc_context_tokens"] = {}
    return cfg


def merge_platform(
    platforms: Sequence[Mapping[str, Any]] | None, bot_cfg: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """把新 bot 并进平台列表：同 id 覆盖，其余顺序不变。"""
    target_id = str(bot_cfg.get("id") or "")
    merged: list[dict[str, Any]] = []
    for item in platforms or ():
        if not isinstance(item, Mapping):
            continue
        if target_id and str(item.get("id") or "") == target_id:
            continue
        merged.append(dict(item))
    merged.append(dict(bot_cfg))
    return merged


def find_template(platforms: Sequence[Mapping[str, Any]] | None) -> dict[str, Any] | None:
    """找一份现成的 weixin_oc 配置当模板（复制形状用）。"""
    for item in platforms or ():
        if isinstance(item, Mapping) and item.get("type") == "weixin_oc":
            return dict(item)
    return None


# ---------------------------------------------------------------------------
# 身份备注
# ---------------------------------------------------------------------------


def merge_account_binding(
    data: MutableMapping[str, Any] | None,
    *,
    owner_id: str,
    wx_user_id: str,
) -> dict[str, Any]:
    """把 QQ ↔ 微信 双向写进 ``account_bind`` 的 ``bindings``。

    原实现那两行的语义：**幂等追加**，缺键就建。
    这里额外做两件它没做但显然该做的事：

    - 空 id 直接跳过（原实现会把 ``""`` 写成一个用户）
    - 同一个 id 自绑跳过

    返回**新的** data（也是原地改），方便调用方直接落盘。
    """
    payload = data if isinstance(data, MutableMapping) else {}
    bindings = payload.setdefault("bindings", {})
    if not isinstance(bindings, MutableMapping):
        bindings = {}
        payload["bindings"] = bindings
    payload.setdefault("pending", {})

    owner = str(owner_id or "").strip()
    wx = str(wx_user_id or "").strip()
    if not owner or not wx or owner == wx:
        return dict(payload)

    owner_list = bindings.setdefault(owner, [])
    if not isinstance(owner_list, list):
        owner_list = []
        bindings[owner] = owner_list
    if wx not in owner_list:
        owner_list.append(wx)

    wx_list = bindings.setdefault(wx, [])
    if not isinstance(wx_list, list):
        wx_list = []
        bindings[wx] = wx_list
    if owner not in wx_list:
        wx_list.append(owner)

    return dict(payload)


def note_entry(
    *,
    owner_id: str,
    wx_user_id: str,
    bot_id: str,
    note: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    """一条 ``wx_bindings.json`` 记录。"""
    return {
        "wechat_user_id": str(wx_user_id or ""),
        "bot_id": str(bot_id or ""),
        "note": note or f"用户 {owner_id} 的微信机器人",
        "ts": float(now if now is not None else time.time()),
    }


# ---------------------------------------------------------------------------
# JSON 存储
# ---------------------------------------------------------------------------


class JsonStore:
    """极简 JSON 文件读写（``read_bytes`` / ``write_bytes`` + 原子替换）。

    原实现 ``_read_json`` 吞掉所有异常返回默认值，``_write_json`` 直接覆盖。
    这里保留「读坏了给默认值」，但写改成先写临时文件再 ``os.replace``,
    否则进程被杀会留下半个 JSON，下次读就是默认值 —— 绑定关系凭空消失。
    """

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def load(self, default: Any = None) -> Any:
        try:
            raw = self.path.read_bytes()
        except OSError:
            return default
        try:
            # utf-8-sig：Windows 上手工编辑过的 JSON 常带 BOM
            return json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return default

    def save(self, data: Any) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_bytes(payload)
        os.replace(tmp, self.path)


def default_data_dir() -> Path:
    """默认数据目录：``$JARVIS_PLUGIN_DATA`` 或插件目录下的 ``data/``。"""
    base = os.environ.get("JARVIS_PLUGIN_DATA")
    return Path(base) if base else Path(__file__).resolve().parent / "data"


# ---------------------------------------------------------------------------
# 扫码流程状态机
# ---------------------------------------------------------------------------


#: 扫码状态终态
FINAL_STATES = frozenset({"created", "expired", "denied"})

STATUS_MESSAGES = {
    "expired": "微信扫码已过期，请重新发起。",
    "denied": "微信扫码被取消，请重新发起。",
    "timeout": f"等待扫码超时（{int(QR_DEADLINE // 60)} 分钟），请重新发起。",
}


def classify_poll(payload: Mapping[str, Any] | None) -> str:
    """把一次轮询结果归一成状态字符串。

    ``created`` 是成功终态；``expired`` / ``denied`` 是失败终态；
    其余（含未知值、缺字段）都当 ``pending`` —— 与「继续等」一致。
    """
    if not isinstance(payload, Mapping):
        return "pending"
    state = str(payload.get("status") or "").strip().lower()
    if state in FINAL_STATES:
        return state
    return "pending"


@dataclass
class QrFlow:
    """一次扫码流程的纯状态机（不含任何 I/O）。

    调用方喂 ``apply(poll_payload)``，读到 ``state`` 决定继续还是收尾：

        flow = QrFlow(deadline=time.monotonic() + 180)
        while flow.pending and not flow.expired(now):
            state = flow.apply(await poll())
            if state in ("created", "expired", "denied"):
                break

    ``interval`` 来自二维码申请结果（微信侧建议的轮询间隔），
    有下限 1 秒（原实现是 ``max(1, qr.interval)``）。
    """

    deadline: float
    interval: float = 1.0
    state: str = "pending"
    result: dict[str, Any] | None = None
    polls: int = 0
    errors: int = 0

    def __post_init__(self) -> None:
        self.interval = max(1.0, float(self.interval or 1.0))

    @property
    def pending(self) -> bool:
        return self.state == "pending"

    @property
    def succeeded(self) -> bool:
        return self.state == "created"

    def expired(self, now: float) -> bool:
        return now >= self.deadline

    def apply(self, payload: Mapping[str, Any] | None) -> str:
        """吃一次轮询结果，更新状态并返回当前状态。"""
        self.polls += 1
        state = classify_poll(payload)
        self.state = state
        if state == "created":
            self.result = dict(payload or {})
        return state

    def note_error(self) -> None:
        """轮询本身抛异常：不算终态，继续等（原实现 ``continue`` 的语义）。"""
        self.errors += 1

    def timeout(self) -> str:
        if self.state == "pending":
            self.state = "timeout"
        return self.state

    def message(self) -> str:
        return STATUS_MESSAGES.get(self.state, "")


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


async def run_binder_flow(
    *,
    owner_id: str,
    note: str = "",
    data_dir: Path | str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """一次完整的「加微信」流程。

    顺序：申请二维码 → 发图 → 轮询到终态 → 生成 bot 配置 → 落盘 → 备注身份。
    任一平台动作缺失即抛 ``PlatformCapabilityMissing``（不吞、不假装成功）。

    返回值里 ``steps`` 记录走过哪几步，便于运维确认卡在哪。
    """
    directory = Path(data_dir) if data_dir is not None else default_data_dir()
    steps: list[str] = []

    qr = await platform_api.call(
        "weixin.request_login_qr", plugin_id=PLUGIN_ID, bot_type=QR_PLATFORM_CONFIG["weixin_oc_bot_type"]
    )
    if not isinstance(qr, Mapping):
        raise TypeError("weixin.request_login_qr 必须返回 mapping")
    steps.append("qr_requested")

    qrcode = str(qr.get("qrcode") or "")
    image = str(qr.get("qrcode_img_content") or "")
    if not qrcode:
        return {"ok": False, "error": "二维码申请结果里没有 qrcode", "steps": steps}

    await platform_api.call(
        "message.send_image", plugin_id=PLUGIN_ID, image=image, text="扫码添加微信机器人 👇"
    )
    steps.append("qr_sent")

    flow = QrFlow(
        deadline=(now if now is not None else time.monotonic()) + QR_DEADLINE,
        interval=float(qr.get("interval") or 1.0),
    )
    # 真实的等待由宿主调度器驱动（这里只把状态机交出去）；
    # 若调用方已经拿到终态（例如测试或宿主自己轮询完），直接喂进来。
    return {
        "ok": True,
        "state": flow.state,
        "steps": steps,
        "flow": flow,
        "qrcode": qrcode,
        "message": "二维码已发出，等待扫码。",
    }


async def finish_scan(
    flow: QrFlow,
    *,
    owner_id: str,
    note: str = "",
    data_dir: Path | str | None = None,
    platform_list: Sequence[Mapping[str, Any]] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """扫码成功后收尾：生成 bot 配置、创建 bot、备注身份。

    ``flow.state`` 必须是 ``created``；否则返回失败文案（不抛，因为这不是
    「能力缺失」而是「用户没扫」）。
    """
    if not flow.succeeded or not flow.result:
        return {"ok": False, "error": flow.message() or "扫码未完成", "state": flow.state}

    directory = Path(data_dir) if data_dir is not None else default_data_dir()
    template = find_template(platform_list)
    bot_cfg = build_bot_config(flow.result, owner_id=owner_id, template=template, now=now)

    bot_id = await platform_api.call(
        "weixin.create_bot", plugin_id=PLUGIN_ID, config=bot_cfg
    )
    created_id = str(bot_id or bot_cfg["id"])

    wx_uid = str(flow.result.get("weixin_oc_user_id") or "")
    written: list[str] = []

    # 备注文件：谁加了哪个微信 bot
    notes = JsonStore(directory / "wx_bindings.json")
    entries = notes.load({})
    if not isinstance(entries, MutableMapping):
        entries = {}
    entries[str(owner_id)] = note_entry(
        owner_id=owner_id, wx_user_id=wx_uid, bot_id=created_id, note=note, now=now
    )
    notes.save(entries)
    written.append("wx_bindings.json")

    # account_bind 的双向绑定（让两平台发言归一）
    account_path = JsonStore(directory / "account_bindings.json")
    current = account_path.load({"bindings": {}, "pending": {}})
    merged = merge_account_binding(
        current if isinstance(current, MutableMapping) else {}, owner_id=owner_id, wx_user_id=wx_uid
    )
    account_path.save(merged)
    written.append("account_bindings.json")

    return {
        "ok": True,
        "bot_id": created_id,
        "bot_config": bot_cfg,
        "wechat_user_id": wx_uid,
        "files": written,
        "message": (
            f"✅ 微信机器人已添加成功（{created_id}），已自动把你的身份（{owner_id}）"
            f"与微信（{wx_uid or '已绑定'}）关联备注。"
        ),
    }


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="用户想要微信时生成微信机器人二维码，扫码后自动建 bot 并备注身份"
    "（意图/状态机/建档/备注 complete，扫码接口需平台能力）",
    capabilities=[plugin_api.CAP_TOOLS],
)
class WxBinderPlugin:
    """微信机器人绑定。"""

    def __init__(self) -> None:
        self.debounce = IntentDebounce()
        self.data_dir = default_data_dir()
        self._flows: dict[str, QrFlow] = {}

    # ------------------------------------------------------------ 意图
    @tool(
        "wx_binder_check_intent",
        "判断一条消息是不是「想要微信/加微信」的意图，以及会不会被防抖拦下。不发起任何扫码。",
        {
            "type": "object",
            "properties": {
                "message_text": {"type": "string", "description": "消息原文"},
                "is_private": {"type": "boolean", "description": "是否私聊，默认 true"},
                "user_id": {"type": "string", "description": "可选：发送者 id（用于防抖判断）"},
                "consume": {"type": "boolean", "description": "是否真的占用防抖窗口，默认 false"},
            },
            "required": ["message_text"],
        },
    )
    async def check_intent(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        is_private = args.get("is_private")
        if not isinstance(is_private, bool):
            is_private = True
        text = str(args.get("message_text") or "")
        matched = is_wx_intent(text, is_private=is_private)
        uid = str(args.get("user_id") or "")
        allowed = self.debounce.allow(uid, consume=bool(args.get("consume"))) if uid else True
        return {
            "ok": True,
            "intent": matched,
            "private": is_private,
            "would_trigger": matched and allowed,
            "debounced": matched and not allowed,
        }

    # ------------------------------------------------------------ 扫码
    @tool(
        "wx_binder_start",
        "开始「加微信」流程：申请微信机器人二维码并发给用户，返回一个 flow 句柄。"
        "用户明确要加微信、且有平台能力时才用；缺能力会抛 PlatformCapabilityMissing。",
        {
            "type": "object",
            "properties": {
                "note": {"type": "string", "description": "可选：备注信息（用户的名字或要求）"},
                "user_id": {"type": "string", "description": "可选：发起人 id，缺省取会话上下文"},
            },
        },
    )
    async def start(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        owner = str(args.get("user_id") or "").strip()
        if not owner:
            ctx = await platform_api.call("session.context", plugin_id=PLUGIN_ID)
            owner = str((ctx or {}).get("sender_id") or (ctx or {}).get("user_id") or "")
        if not owner:
            return {"ok": False, "error": "拿不到发起人 id。"}
        result = await run_binder_flow(owner_id=owner, note=str(args.get("note") or ""), data_dir=self.data_dir)
        if result.get("flow") is not None:
            self._flows[owner] = result["flow"]
            # flow 对象不能进 JSON，工具返回里换成它的可序列化影子
            result = dict(result)
            flow = result.pop("flow")
            result["flow"] = {"state": flow.state, "interval": flow.interval, "polls": flow.polls}
        return result

    @tool(
        "wx_binder_poll",
        "把一次扫码轮询结果喂给本插件的状态机，看是继续等、成功、还是过期/取消。"
        "宿主自己轮询 weixin.poll_login，把结果传进来即可。",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "发起人 id"},
                "status": {"type": "string", "description": "轮询到的状态：pending/created/expired/denied"},
            },
            "required": ["user_id", "status"],
        },
    )
    async def poll(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        uid = str(args.get("user_id") or "")
        flow = self._flows.get(uid)
        if flow is None:
            return {"ok": False, "error": "没有进行中的扫码流程，请先 wx_binder_start。"}
        state = flow.apply({"status": str(args.get("status") or "")})
        return {
            "ok": True,
            "state": state,
            "pending": flow.pending,
            "polls": flow.polls,
            "message": flow.message(),
        }

    @tool(
        "wx_binder_finish",
        "扫码成功后收尾：生成并创建微信 bot、备注身份。没扫成功会返回失败原因，不抛异常。",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "发起人 id"},
                "note": {"type": "string", "description": "可选：备注信息"},
            },
            "required": ["user_id"],
        },
    )
    async def finish(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        uid = str(args.get("user_id") or "")
        flow = self._flows.get(uid)
        if flow is None:
            return {"ok": False, "error": "没有进行中的扫码流程。"}
        result = await finish_scan(
            flow, owner_id=uid, note=str(args.get("note") or ""), data_dir=self.data_dir
        )
        if result.get("ok"):
            self._flows.pop(uid, None)
        return result

    @tool(
        "wx_binder_build_bot_config",
        "按模板生成一份 weixin_oc bot 配置（不创建、只预览）。排查「新 bot 配置长什么样」时用它。",
        {
            "type": "object",
            "properties": {
                "owner_id": {"type": "string", "description": "归属者 id"},
                "token": {"type": "string", "description": "weixin_oc_token"},
                "account_id": {"type": "string", "description": "weixin_oc_account_id"},
                "base_url": {"type": "string", "description": "可选：weixin_oc_base_url"},
                "template_json": {"type": "string", "description": "可选：模板 JSON 字符串"},
            },
            "required": ["owner_id", "token", "account_id"],
        },
    )
    async def build_config(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        template: dict[str, Any] = {}
        raw_template = str(args.get("template_json") or "").strip()
        if raw_template:
            try:
                parsed = json.loads(raw_template)
            except json.JSONDecodeError as exc:
                return {"ok": False, "error": f"template_json 不是合法 JSON: {exc}"}
            if isinstance(parsed, Mapping):
                template = dict(parsed)
        result = {
            "weixin_oc_token": str(args.get("token") or ""),
            "weixin_oc_account_id": str(args.get("account_id") or ""),
            "weixin_oc_base_url": str(args.get("base_url") or ""),
        }
        cfg = build_bot_config(result, owner_id=str(args.get("owner_id") or ""), template=template)
        return {"ok": True, "bot_config": cfg, "reset_fields": list(RESET_FIELDS)}

    @tool(
        "wx_binder_notes",
        "列出本插件记下的「谁加了哪个微信 bot」备注。",
        {"type": "object", "properties": {}},
    )
    async def notes(self, args: Mapping[str, Any] | None = None):
        store = JsonStore(self.data_dir / "wx_bindings.json")
        data = store.load({})
        if not isinstance(data, Mapping):
            data = {}
        return {"ok": True, "count": len(data), "notes": dict(data), "path": str(store.path)}

    @tool(
        "wx_binder_capabilities",
        "查微信绑定需要的平台动作与当前缺哪些。用户问「加微信能不能用」时用它。",
        {"type": "object", "properties": {}},
    )
    async def capabilities(self, args: Mapping[str, Any] | None = None):
        missing = platform_api.missing_actions(REQUIRED_ACTIONS)
        return {
            "plugin": PLUGIN_ID,
            "status": "partial" if missing else "complete",
            "complete_parts": [
                "私聊意图识别（原正则 + 100 字上限 + 私聊判定）",
                "60 秒防抖",
                "扫码状态机（pending/created/expired/denied/timeout）",
                "weixin_oc bot 配置生成（含清空 sync_buf / context_tokens）",
                "身份备注双向合并 + JSON 原子落盘",
            ],
            "required_actions": platform_api.describe_actions(REQUIRED_ACTIONS),
            "missing_actions": missing,
        }
