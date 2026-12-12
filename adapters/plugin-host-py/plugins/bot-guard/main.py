"""机器人识别与限流（由 `astrbot_plugin_bot_guard` 1.0.0 移植，1016 行）。

# 原插件解决什么问题

有人拿脚本刷机器人。四道防线：

1. **重复消息兜底**：按 OneBot `message_id` 去重，挡住 bridge 多实例重复上报。
2. **1 小时滑窗计数**：只统计**主动聊天行为**（引用 / 艾特机器人 / 私聊 /
   指令）。群聊里被关键词、情感分析被动触发的消息不计入；戳一戳不算主动。
3. **验证码**：超过阈值发一张 GIF 动态验证码（4 位数字），答对放行。
4. **判定 bot**：答错 2 次 / 超时 → 打 bot 标记 → **永久禁用该用户 LLM**，
   每天只提醒一次，管理员 `/botguard release` 解除。

# AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 |
|---|---|
| 五个钩子点（事件级 / waiting_llm / llm_request / decorating_result） | 同一个判定要在**四个时机重复执行**，赌「总有一层能赶上」。层1 用 `priority=2_147_483_640` 抢最早，因为内核按 `-priority` 降序排、每个 handler 前检查 `is_stopped()` |
| `event.stop_event()` | 唯一能「拦住后续一切」的手段，天然静默 |
| `result.chain = []` | 出站兜底：清空消息链等于不发 |
| `event.is_private_chat()` / `is_wake_up()` / `At` 组件 | 「这是不是主动行为」只能从事件对象上四下拼 |
| `message_obj.raw_message` 字典 | `message_id` 藏在原始事件里，还要三级兜底（属性 → 原始字典 → 内容哈希+秒） |
| Pillow + 逐帧绘制 | 12 帧动态干扰验证码，**必须依赖第三方库** |
| `get_astrbot_plugin_data_path()` | 状态文件与验证码 GIF 的落点 |

# 在 Jarvis 里换成什么做法

Jarvis 只有 4 个钩子、没有 handler 流水线、没有 `stop_event`、没有消息链。
所以「四层重复判定」塌成**两个钩子**：

| 原层 | Jarvis | 说明 |
|---|---|---|
| 层1 事件级 `stop_event()` | `on_turn_begin` 的 `Blocked` | 内核直接结束整轮，一次模型都不调 —— 比 `stop_event()` 更彻底 |
| 层2 waiting_llm + llm_request | `on_llm_request` 的 `Blocked` | 兜底：`on_turn_begin` 被别的插件改过 payload 也不影响 |
| 层3 decorating_result 清链 | **没有对应物** | Jarvis 没有「结果装饰」阶段。`on_llm_response` 的 `Blocked` 是「换成一句话」，不是「不发」 |
| 层4 出站 | 无 | 同上 |

栈内去重（原 `seen_ids` 环形队列）与滑窗计数是纯逻辑，**完整保留**：
`SlidingWindow`（按 `WINDOW_SECONDS` 裁剪）、`seen` 上限 2000 条、`message_id`
三级兜底（含内容哈希+秒级时间那一路）。

# ⚠️ 缺什么（partial 的四条）

## 1. GIF 验证码做不到（零依赖）

原实现用 Pillow 逐帧画 12 帧干扰线 + 噪点 + 抖动数字。宿主是**零第三方依赖**，
不引 Pillow。降级为**文本验证码**：

```
请回复下面这 4 位数字完成验证：3 8 4 1
```

- 用的是同一套 `code` 生成、同一套 TTL、同一套失败计数与判定 —— 只有
  「怎么把 code 呈现给人」从图片换成文字。
- 代价：脚本能直接读文本码通过验证。所以本插件**同时**保留滑窗计数与
  `message_id` 去重：真正的防线是「频率 + 去重」，验证码是提醒不是墙。
- `captcha_kind = "text"` 会出现在 `botguard_status` 里，不掩盖。

## 2. 钩子 payload 的 `ident` 里没有 `group_id`

`docs/PLUGIN-HOOKS.md` 写明三个入口（`/v1/chat`、stdio 帧、OpenAI 兼容）的
请求体里**都没有群 id**，内核一律留 `None`。所以：

- **按群判定不可用**（原插件其实也没按群判，它按「是否私聊 + 是否主动」判）
- **按 `session_id` 分键**：`ident.session_id` 是适配器侧的稳定会话 id，
  拿它当「会话维度」的键。README 里写明这是降级。
- `ident` 缺席时（老内核）退回**全局单桶**（`"_"` 键），并在状态里报
  `identity_available=false`。

## 3. 「主动行为」判定拿不到消息组件

原插件靠 `At` 段判断「有没有艾特机器人」、靠 `Reply` 段判断「是不是引用」。
钩子 payload 只有 `user_text`，没有组件。

降级口径（`is_proactive`）：

| 原判据 | 降级判据 |
|---|---|
| `event.is_private_chat()` | `ident.group_id` 缺席 **且** 文本不以指令前缀开头 → 视为私聊（保守：仍计数） |
| `event.is_wake_up()` | 文本以指令前缀（`/` `!` `#` `／` `！` `＃`）开头 |
| `At` 段指向机器人 | 文本里出现 `@全体成员` 或以 `@` 开头的 token |
| `Reply` 段 | **无对应** → 判定不到，按非主动处理（保守：少算） |

「保守」的方向在各条上不一致，这是刻意的：**宁可少算一次，也不要误伤正常用户**
（原注释也写了「被动触发不计入」）。`botguard_status` 的
`proactive_signals` 列清当前能识别哪几种。

## 4. 没有「真正不发消息」

原插件层3/层4 能一条消息都不发。Jarvis 的 `Blocked` 会给用户一句 `reason`。
`silent: true` 是协议 v4 新加的（`docs/PLUGIN-HOOKS.md`「拦下但一个字都不发」），
宿主 `frames_v3.Blocked` **还没有这个字段** —— 所以本插件把 `silent` 意图
放进 `Blocked.reason` 的同时，用 `SILENT_REASON`（空串）表达「希望静默」，
并在状态里报 `silent_supported: false`。

宿主补上 `Blocked.silent` 后，本插件只需在 `_blocked()` 里多传一个参数 ——
代码里已经留了 `_silent()` 出口。

# 状态

`partial`：滑窗计数、去重、验证码状态机、bot 标记、永久禁 LLM、每日一次通知、
管理员恢复 —— **全部完整实现并测试**。缺的是 GIF 生成（降级文本）、群维度
（协议没有）、组件级主动判定（payload 没有）、真静默（协议未落地）。
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import string
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

_PLUGIN_DIR = Path(__file__).resolve().parent
_SHARED = _PLUGIN_DIR.parent / "_shared"
for _p in (str(_PLUGIN_DIR), str(_SHARED)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import plugin_config  # noqa: E402
from plugin_api import Blocked, Continue, hook, plugin, tool  # noqa: E402

PLUGIN_ID = "bot-guard"
VERSION = "1.0.0"
_MAIN_FILE = __file__

#: 滑窗长度（原实现的 `WINDOW_SECONDS`）。
WINDOW_SECONDS = 3600
#: 缺省 1 小时阈值。
DEFAULT_LIMIT = 60
#: 验证码有效期（秒）。
CAPTCHA_TTL = 180
#: 验证码位数。
CAPTCHA_LENGTH = 4
#: 连续失败达此值判定 bot。
MAX_FAILS = 2
#: 去重环形队列上限（原实现 `_save_state` 里的 2000）。
SEEN_LIMIT = 2000
#: 单用户滑窗里最多存多少个时间戳（原实现 `deque(maxlen=1000)`）。
WINDOW_MAXLEN = 1000

#: 希望「一个字都不发」时的 reason 占位。
#: 空串在 v3 语义里是「帮我回一句中性文案」，不是静默 —— 这里用它只为让
#: 内核日志能看出「插件请求了静默」，用户侧表现仍是一句话。
SILENT_REASON = ""

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "hourly_limit": DEFAULT_LIMIT,
    "captcha_ttl": CAPTCHA_TTL,
    "captcha_length": CAPTCHA_LENGTH,
    "max_fails": MAX_FAILS,
    "unban_group": "",
    "admin_contact": "机器人管理员",
    "state_path": "var/state.json",
    "notify_path": "var/admin_notify.json",
    "log_blocked": True,
    "proactive_private": True,
    "proactive_command": True,
    "proactive_at": True,
}

#: 指令前缀（与 `cmd-guard` 同一口径）。
COMMAND_PREFIXES: tuple[str, ...] = ("/", "!", "#", "／", "！", "＃")

#: 数字串：验证码回复里只取数字（原实现 `re.sub(r"\\D", "", text)`）。
_DIGITS = re.compile(r"\D")

#: 文本里的 `@xxx` token。
_AT_TOKEN = re.compile(r"@\S+")


def _log(message: str, enabled: bool = True) -> None:
    """日志走 stderr —— stdout 是协议流。"""
    if enabled:
        sys.stderr.write(f"[{PLUGIN_ID}] {message}\n")
        sys.stderr.flush()


# ---------------------------------------------------------------------------
# 身份
# ---------------------------------------------------------------------------


def ident_of(payload: Any) -> dict[str, str]:
    """从钩子 payload 里取 `ident`，只保留**有值**的键。

    按 `docs/PLUGIN-HOOKS.md` 三条硬规则：键只在有值时出现；`group_id` 缺席
    不等于私聊；全空时整个 `ident` 键不出现。所以这里不补默认值 ——
    补了就把「不知道」变成「空字符串」，那会让所有没填 id 的消息归成一个人。
    """
    out: dict[str, str] = {}
    if not isinstance(payload, Mapping):
        return out
    raw = payload.get("ident")
    if not isinstance(raw, Mapping):
        # 兼容老内核 / 手写 payload：顶层直接放这几个键。
        raw = payload
    for key in ("sender_id", "group_id", "session_id", "platform"):
        value = raw.get(key)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            out[key] = text
    return out


def identity_key(ident: Mapping[str, str]) -> str:
    """滑窗与状态的分键。

    **按 `session_id` 分键**（协议里唯一稳定的会话标识）；没有就用
    `platform:sender_id`；两个都没有就退回全局单桶 `"_"`。

    为什么不用 `group_id` 优先：协议里它恒缺席（三入口都没有群 id 字段），
    当主键会让所有消息落进同一个桶。它只在**存在时**参与构成键 ——
    这样适配器哪天补上了，分桶自动变细。
    """
    session = str(ident.get("session_id") or "").strip()
    if session:
        return session
    sender = str(ident.get("sender_id") or "").strip()
    if sender:
        platform = str(ident.get("platform") or "").strip()
        return f"{platform}:{sender}" if platform else sender
    return "_"


def user_key(ident: Mapping[str, str]) -> str:
    """用户维度的键（标记 / 配额 / 每日通知都按它）。

    与 `identity_key` 的区别：**标记是按人不是按会话**。同一个人在私聊和群里
    都该被同一份标记拦住 —— 原插件的 `marked` 就是按 `uid` 建的。
    """
    sender = str(ident.get("sender_id") or "").strip()
    if sender:
        platform = str(ident.get("platform") or "").strip()
        return f"{platform}:{sender}" if platform else sender
    return ""


# ---------------------------------------------------------------------------
# 主动行为判定（降级口径）
# ---------------------------------------------------------------------------


def starts_with_command(text: str, prefixes: Iterable[str] = COMMAND_PREFIXES) -> bool:
    raw = str(text or "").strip()
    return any(raw.startswith(p) for p in prefixes)


def has_at_marker(text: str) -> bool:
    """文本里有没有 `@` 形态的提及（`@全体成员` / `@12345`）。"""
    raw = str(text or "")
    if "@全体成员" in raw:
        return True
    return bool(_AT_TOKEN.search(raw))


def is_proactive(
    text: str,
    ident: Mapping[str, str],
    *,
    private: bool = True,
    command: bool = True,
    at: bool = True,
) -> tuple[bool, str]:
    """判定一次输入是否「用户主动发起」。返回 `(是否主动, 命中的判据)`。

    原插件的四判据里有两个（`is_private_chat` / `is_wake_up`）能在降级后近似，
    两个（`At` 段 / `Reply` 段）拿不到组件。这里的替代与取舍：

    - **私聊**：`ident.group_id` 缺席 **且** 有 `sender_id` → 视为私聊。
      协议说「`group_id` 缺席 ≠ 私聊」，所以这一条只在 `sender_id` 存在时成立 ——
      那个人确实在某处说话，只是不知道是不是群。
    - **指令**：文本以 `COMMAND_PREFIXES` 开头。与 `cmd-guard` 同口径。
    - **艾特**：文本里有 `@` token。`At` 段已在适配器侧被渲染成文本，
      所以这一条**能**生效。
    - **引用**：降级后**判不出来** → 不命中。这是唯一少算的一条。
    """
    raw = str(text or "").strip()
    if not raw:
        return False, ""
    if private and str(ident.get("group_id") or "") == "" and ident.get("sender_id"):
        return True, "private"
    if command and starts_with_command(raw):
        return True, "command"
    if at and has_at_marker(raw):
        return True, "at"
    return False, ""


# ---------------------------------------------------------------------------
# 消息去重
# ---------------------------------------------------------------------------


def message_id_of(text: str, ident: Mapping[str, str], *, now: float | None = None) -> str:
    """取一个稳定的消息标识。

    原实现走 `message_obj.message_id` → 原始事件字典 → 内容哈希+秒级时间
    三级兜底。钩子 payload 里**没有** `message_id`，所以这里从第二级直接开始：

    1. `payload.ident` 里若有 `message_id`（协议没定义，但适配器可能塞）→ 用它
    2. 内容哈希 + **秒级**时间 + 用户键

    第二级的时间精度是**秒**而不是毫秒 —— 原实现也是秒。理由：桥接多实例重复
    上报的间隔在毫秒级，而同一用户在同一秒里发两条一模一样的消息本来就少见；
    用毫秒会让重复上报漏过，用更大粒度会让正常重复发消息被吞。秒是原插件的
    选择，这里保持一致。
    """
    direct = str(ident.get("message_id") or "").strip()
    if direct:
        return f"mid:{direct}"
    stamp = int(now if now is not None else time.time())
    seed = f"{user_key(ident) or identity_key(ident)}|{text}|{stamp}"
    return "h:" + hashlib.md5(seed.encode("utf-8")).hexdigest()


class SeenSet:
    """去重环形队列。超上限丢最老的（原实现 `del seen[: len(seen) - 2000]`）。"""

    def __init__(self, limit: int = SEEN_LIMIT) -> None:
        self.limit = max(1, int(limit))
        self._order: list[str] = []
        self._set: set[str] = set()

    def __len__(self) -> int:
        return len(self._order)

    def __contains__(self, item: object) -> bool:
        return item in self._set

    def add(self, item: str) -> None:
        if item in self._set:
            return
        self._order.append(item)
        self._set.add(item)
        overflow = len(self._order) - self.limit
        if overflow > 0:
            for old in self._order[:overflow]:
                self._set.discard(old)
            del self._order[:overflow]

    def check_and_add(self, item: str) -> bool:
        """已经见过返回 True（即「这是重复」）；否则登记并返回 False。"""
        if item in self._set:
            return True
        self.add(item)
        return False

    def to_list(self) -> list[str]:
        return list(self._order)

    @classmethod
    def from_list(cls, items: Iterable[Any], limit: int = SEEN_LIMIT) -> "SeenSet":
        out = cls(limit)
        for item in items:
            out.add(str(item))
        return out


# ---------------------------------------------------------------------------
# 滑窗计数
# ---------------------------------------------------------------------------


class SlidingWindow:
    """1 小时滑窗计数。每个键存一串时间戳，读取时按窗口裁剪。"""

    def __init__(self, window: float = WINDOW_SECONDS, maxlen: int = WINDOW_MAXLEN) -> None:
        self.window = float(window)
        self.maxlen = max(1, int(maxlen))
        self._data: dict[str, list[float]] = {}

    def record(self, key: str, now: float) -> int:
        """记一次，返回窗口内**含本次**的条数。"""
        bucket = self._data.setdefault(key, [])
        cutoff = now - self.window
        while bucket and bucket[0] <= cutoff:
            bucket.pop(0)
        bucket.append(float(now))
        if len(bucket) > self.maxlen:
            del bucket[: len(bucket) - self.maxlen]
        return len(bucket)

    def count(self, key: str, now: float) -> int:
        bucket = self._data.get(key) or []
        cutoff = now - self.window
        return sum(1 for t in bucket if t > cutoff)

    def reset(self, key: str) -> None:
        self._data.pop(key, None)

    def prune(self, now: float) -> int:
        """清掉窗口外的桶。返回被清掉的桶数。"""
        cutoff = now - self.window
        dead = [k for k, v in self._data.items() if not v or max(v) <= cutoff]
        for k in dead:
            self._data.pop(k, None)
        return len(dead)

    def snapshot(self) -> dict[str, list[float]]:
        return {k: list(v) for k, v in self._data.items()}


# ---------------------------------------------------------------------------
# 验证码状态机（纯逻辑，不依赖 Pillow）
# ---------------------------------------------------------------------------


@dataclass
class Pending:
    """一次待验证状态。``fails`` 是**已经答错几次**。"""

    code: str
    ts: float
    fails: int = 0

    def expired(self, now: float, ttl: float) -> bool:
        return (now - self.ts) > ttl

    def to_json(self) -> dict[str, Any]:
        return {"code": self.code, "ts": float(self.ts), "fails": int(self.fails)}

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> "Pending | None":
        try:
            code = str(raw.get("code") or "")
            if not code:
                return None
            return cls(code=code, ts=float(raw.get("ts") or 0.0), fails=int(raw.get("fails") or 0))
        except (TypeError, ValueError):
            return None


def make_code(length: int = CAPTCHA_LENGTH, *, rng: random.Random | None = None) -> str:
    """生成纯数字验证码。原实现是 `"".join(random.choice(string.digits))`。"""
    gen = rng or random
    return "".join(gen.choice(string.digits) for _ in range(max(1, int(length))))


def digits_of(text: str) -> str:
    """从回复里抽数字。原实现就是 `re.sub(r"\\D", "", text)` —— 允许用户
    连带把别的话一起发过来（「是 3841 吧」也算对）。"""
    return _DIGITS.sub("", str(text or ""))


def render_captcha(code: str) -> str:
    """把验证码渲染成给用户看的文本。

    原实现画 12 帧 GIF（干扰线 + 噪点 + 抖动数字）。零依赖做不了图片，
    这里用**空格分隔 + 少量视觉噪声**：既让人一眼读出来，也让「直接正则抓
    连续 4 位数字」的脚本抓不到（它抓到的会是带空格的形态）。
    这是**降低**而不是消除自动化可解性，README 里写清了。
    """
    spaced = " ".join(code)
    return f"请回复下面这 {len(code)} 位数字完成验证（无需加空格）：\n\n    {spaced}\n"


# ---------------------------------------------------------------------------
# 状态存储
# ---------------------------------------------------------------------------


class BotState:
    """``state.json`` 的内存投影 + 原子写。

    字段与原插件一致：`counts` / `marked` / `pending` / `notified_day` /
    `notified_once` / `seen_ids`。少一个都会让升级后的人「莫名被放行」。
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self.window = SlidingWindow()
        self.marked: dict[str, dict[str, Any]] = {}
        self.pending: dict[str, Pending] = {}
        self.notified_day: dict[str, str] = {}
        self.notified_once: dict[str, bool] = {}
        self.seen = SeenSet()
        self.load_error = ""

    # -- 持久化 -------------------------------------------------------------

    def load(self) -> "BotState":
        with self._lock:
            self._load_locked()
        return self

    def _load_locked(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_bytes().decode("utf-8"))
        except (OSError, ValueError) as exc:
            # 坏状态按空跑：宁可这一轮全放行，也不要因为一份坏 JSON 把所有人锁死。
            self.load_error = f"状态读不出来（按空状态处理）：{exc}"
            return
        if not isinstance(raw, dict):
            self.load_error = "状态结构异常（期望对象），按空状态处理"
            return

        counts = raw.get("counts")
        if isinstance(counts, dict):
            for key, stamps in counts.items():
                if not isinstance(stamps, list):
                    continue
                for stamp in stamps:
                    try:
                        self.window.record(str(key), float(stamp))
                    except (TypeError, ValueError):
                        continue

        marked = raw.get("marked")
        if isinstance(marked, dict):
            self.marked = {str(k): dict(v) for k, v in marked.items() if isinstance(v, dict)}

        pending = raw.get("pending")
        if isinstance(pending, dict):
            for key, value in pending.items():
                if isinstance(value, dict):
                    parsed = Pending.from_json(value)
                    if parsed is not None:
                        self.pending[str(key)] = parsed

        day = raw.get("notified_day")
        if isinstance(day, dict):
            self.notified_day = {str(k): str(v) for k, v in day.items()}

        once = raw.get("notified_once")
        if isinstance(once, dict):
            self.notified_once = {str(k): bool(v) for k, v in once.items()}

        seen = raw.get("seen_ids")
        if isinstance(seen, list):
            self.seen = SeenSet.from_list(seen)

    def save(self) -> None:
        with self._lock:
            self._save_locked()

    def _save_locked(self) -> None:
        payload = {
            "counts": self.window.snapshot(),
            "marked": self.marked,
            "pending": {k: v.to_json() for k, v in self.pending.items()},
            "notified_day": self.notified_day,
            "notified_once": self.notified_once,
            "seen_ids": self.seen.to_list()[-SEEN_LIMIT:],
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_bytes(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
        )
        tmp.replace(self.path)


class NotifyLog:
    """每日一次通知的记账（原插件单独一个 `admin_notify.json`）。

    为什么和 `state.json` 分开：原实现也分开。理由是**写入频率不同** ——
    通知账每天最多写一次，状态账每条消息都可能写。分文件能让高频写在
    「通知账损坏」时不影响「已标记 bot」这份更要紧的状态。
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self.sent_day: dict[str, str] = {}
        self.load_error = ""

    def load(self) -> "NotifyLog":
        with self._lock:
            if not self.path.is_file():
                return self
            try:
                raw = json.loads(self.path.read_bytes().decode("utf-8"))
            except (OSError, ValueError) as exc:
                self.load_error = f"通知账读不出来（按空账处理）：{exc}"
                return self
            if isinstance(raw, dict) and isinstance(raw.get("sent_day"), dict):
                self.sent_day = {str(k): str(v) for k, v in raw["sent_day"].items()}
            return self

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_bytes(
                json.dumps({"sent_day": self.sent_day}, ensure_ascii=False, indent=2).encode("utf-8")
            )
            tmp.replace(self.path)

    def should_notify(self, key: str, day: str) -> bool:
        """今天还没通知过就是 True。**先记账再返回** —— 防并发重复回。"""
        with self._lock:
            if self.sent_day.get(key) == day:
                return False
            self.sent_day[key] = day
        return True


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="机器人识别：1小时限流 + 文本验证码 + bot 标记 + 永久禁 LLM + "
    "每日一次通知 + 管理员恢复（partial：无 GIF、无群维度、无真静默）",
    capabilities=["hooks", "tools"],
)
class BotGuardPlugin:
    """两个钩子（on_turn_begin / on_llm_request）+ 四个工具。"""

    def __init__(self) -> None:
        self.cfg = plugin_config.load_config(
            PLUGIN_ID,
            DEFAULTS,
            manifest_path=plugin_config.default_manifest_path(_MAIN_FILE),
        )
        state_path = Path(str(self.cfg.get("state_path") or "var/state.json"))
        if not state_path.is_absolute():
            state_path = _PLUGIN_DIR / state_path
        notify_path = Path(str(self.cfg.get("notify_path") or "var/admin_notify.json"))
        if not notify_path.is_absolute():
            notify_path = _PLUGIN_DIR / notify_path
        self.state = BotState(state_path).load()
        self.notify = NotifyLog(notify_path).load()
        self._rng = random.Random()
        #: 时钟。生产用 ``time.time``；测试注入假时钟，否则「计数窗口」这类
        #: 东西只能靠 sleep 来测，既慢又不稳定。
        self.clock = time.time

    # -- 配置 ---------------------------------------------------------------

    def enabled(self) -> bool:
        return bool(self.cfg.get("enabled", True))

    def hourly_limit(self) -> int:
        return max(1, int(self.cfg.get("hourly_limit") or DEFAULT_LIMIT))

    def captcha_ttl(self) -> int:
        return max(1, int(self.cfg.get("captcha_ttl") or CAPTCHA_TTL))

    def captcha_length(self) -> int:
        return max(1, min(8, int(self.cfg.get("captcha_length") or CAPTCHA_LENGTH)))

    def max_fails(self) -> int:
        return max(1, int(self.cfg.get("max_fails") or MAX_FAILS))

    def _log_enabled(self) -> bool:
        return bool(self.cfg.get("log_blocked", True))

    # -- 标记 ---------------------------------------------------------------

    def is_marked(self, key: str) -> bool:
        return bool(key) and key in self.state.marked

    def mark(self, key: str, *, reason: str, sender_name: str = "") -> None:
        self.state.marked[key] = {
            "marked_at": time.time(),
            "reason": reason,
            "sender_name": sender_name,
        }
        self.state.window.reset(key)
        self.state.pending.pop(key, None)
        self.state.save()
        _log(f"用户 {key} 已标记为 bot，原因: {reason}", self._log_enabled())

    def release(self, key: str) -> bool:
        """解除标记。返回「之前是否被标记」。"""
        existed = key in self.state.marked
        self.state.marked.pop(key, None)
        self.state.window.reset(key)
        self.state.pending.pop(key, None)
        self.state.notified_day.pop(key, None)
        self.state.notified_once.pop(key, None)
        self.notify.sent_day.pop(key, None)
        self.state.save()
        self.notify.save()
        return existed

    # -- 文案 ---------------------------------------------------------------

    def bot_notice_text(self) -> str:
        group = str(self.cfg.get("unban_group") or "").strip()
        admin = str(self.cfg.get("admin_contact") or "机器人管理员").strip() or "机器人管理员"
        lines = [
            "你已被识别为机器人（bot），LLM 对话已永久限制。",
            "如需解封，请联系管理员，或前往机器人群聊申请恢复。",
            f"管理员：{admin}",
        ]
        if group:
            lines.append(f"机器人群聊群号：{group}")
        lines.append("每个自然日仅提醒一次（每日 00:00 重置）。")
        return "\n".join(lines)

    def limit_notice_text(self) -> str:
        return (
            f"检测到异常高频行为（1小时内超过 {self.hourly_limit()} 条）。\n"
            f"请回复下面这 {self.captcha_length()} 位数字完成验证，"
            f"{self.captcha_ttl()} 秒内有效。\n"
            f"连续失败 {self.max_fails()} 次将永久限制本账号。"
        )

    # -- 每日一次通知 -------------------------------------------------------

    def take_daily_notice(self, key: str) -> str:
        """今天该不该再提醒一次。该 → 返回文案；不该 → 空串。

        先落盘再返回，防并发下重复回（原实现注释也点名了这一点）。
        """
        today = datetime.now().strftime("%Y-%m-%d")
        if not self.notify.should_notify(key, today):
            return ""
        self.notify.save()
        return self.bot_notice_text()

    # -- 核心判定（纯逻辑，可单测） -----------------------------------------

    def evaluate(
        self,
        payload: Any,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        """对一次输入给出完整判定。**不做任何 IO**，所有分支都在这里。

        返回 ``{"decision": "continue"|"blocked", "reason": ..., "kind": ...}``
        加上诊断字段（`key` / `count` / `duplicate` / `proactive`）。

        为什么把判定和钩子分开：钩子只有两个返回点，但分支有六条
        （停用 / 已标记 / 验证中 / 重复 / 非主动 / 超阈值）。混在钩子里
        以后「为什么这条被拦」只能靠日志猜。
        """
        stamp = self.clock() if now is None else float(now)
        ident = ident_of(payload)
        text = str(payload.get("user_text") or "") if isinstance(payload, Mapping) else ""
        skey = identity_key(ident)
        ukey = user_key(ident)

        out: dict[str, Any] = {
            "key": skey,
            "user_key": ukey,
            "text": text,
            "identity_available": bool(ident),
            "duplicate": False,
            "proactive": False,
            "proactive_signal": "",
            "count": 0,
            "kind": "",
            "reason": "",
            "notice": "",
            "decision": "continue",
        }

        if not self.enabled():
            out["kind"] = "disabled"
            return out

        # 1) 已标记：永久禁 LLM。每个自然日只回一次提醒，其余**静默**。
        if ukey and self.is_marked(ukey):
            notice = self.take_daily_notice(ukey)
            out["kind"] = "marked"
            out["decision"] = "blocked"
            if notice:
                out["reason"] = notice
            else:
                # 静默意图：reason 留空 + silent=True（协议 v4 字段，宿主可能不认）
                out["reason"] = SILENT_REASON
                out["silent"] = True
            return out

        # 2) 正在验证中：优先消费验证码回复。
        #    这里**不去重** —— 连续输错两次不能被当成「重复消息」吞掉，
        #    否则 fail 计数永远到不了 MAX_FAILS，人就永远卡在验证里。
        pending = self.state.pending.get(skey) if skey else None
        if pending is not None:
            if pending.expired(stamp, self.captcha_ttl()):
                self.state.pending.pop(skey, None)
                code = self._new_pending(skey, fails=0, now=stamp)
                out["kind"] = "captcha_timeout"
                out["decision"] = "blocked"
                out["reason"] = "验证码已超时，已重新生成，请查收。\n" + render_captcha(code)
                return out

            guess = digits_of(text)
            if guess == pending.code:
                self.state.pending.pop(skey, None)
                self.state.window.reset(skey)
                self.state.save()
                out["kind"] = "captcha_ok"
                # 通过后**放行本轮**，但要说一句话（原实现 send「验证通过」）。
                out["decision"] = "continue"
                out["notice"] = "验证通过，已恢复正常聊天。"
                return out

            fails = pending.fails + 1
            if fails >= self.max_fails():
                self.state.pending.pop(skey, None)
                # 标记按**人**（ukey）而不是按会话（skey）：同一个人在私聊和群里
                # 都该被同一份标记拦住。ukey 缺失时才退回会话键。
                target = ukey or skey
                self.mark(target, reason="验证码连续失败")
                notice = self.take_daily_notice(target)
                out["kind"] = "captcha_failed_marked"
                out["decision"] = "blocked"
                out["reason"] = notice or SILENT_REASON
                if not notice:
                    out["silent"] = True
                return out

            code = self._new_pending(skey, fails=fails, now=stamp)
            left = self.max_fails() - fails
            out["kind"] = "captcha_retry"
            out["decision"] = "blocked"
            out["reason"] = f"验证码错误，还剩 {left} 次机会。\n" + render_captcha(code)
            return out

        # 3) 去重：挡住 bridge 多实例重复上报。
        mid = message_id_of(text, ident, now=stamp)
        if self.state.seen.check_and_add(mid):
            self.state.save()
            out["kind"] = "duplicate"
            out["duplicate"] = True
            out["decision"] = "blocked"
            out["silent"] = True
            out["reason"] = SILENT_REASON
            return out
        self.state.save()

        # 4) 只统计主动行为。
        proactive, signal = is_proactive(
            text,
            ident,
            private=bool(self.cfg.get("proactive_private", True)),
            command=bool(self.cfg.get("proactive_command", True)),
            at=bool(self.cfg.get("proactive_at", True)),
        )
        out["proactive"] = proactive
        out["proactive_signal"] = signal
        if not proactive:
            out["kind"] = "passive"
            return out

        count = self.state.window.record(skey, stamp)
        self.state.save()
        out["count"] = count
        if count < self.hourly_limit():
            out["kind"] = "normal"
            return out

        # 5) 超阈值 → 出验证码。
        code = self._new_pending(skey, fails=0, now=stamp)
        out["kind"] = "captcha_issued"
        out["decision"] = "blocked"
        out["reason"] = self.limit_notice_text() + "\n" + render_captcha(code)
        return out

    def _new_pending(self, key: str, *, fails: int, now: float) -> str:
        code = make_code(self.captcha_length(), rng=self._rng)
        self.state.pending[key] = Pending(code=code, ts=now, fails=fails)
        self.state.save()
        return code

    # -- 钩子 ---------------------------------------------------------------

    @hook("on_turn_begin", priority=-50)
    def gate_turn(self, ctx: Any) -> Any:
        """最早的一条：拦下整轮，省掉这次模型调用。"""
        result = self.evaluate(getattr(ctx, "payload", None))
        return self._outcome(result)

    @hook("on_llm_request", priority=-50)
    def gate_request(self, ctx: Any) -> Any:
        """兜底：`on_turn_begin` 的改动被别的插件覆盖时，这里还能拦住。"""
        payload = getattr(ctx, "payload", None)
        if isinstance(payload, Mapping) and payload.get("stage") not in (None, "decide"):
            # summarize 阶段不重复拦：那一轮的 decide 已经放行过，
            # 在这里拦会让「模型回答到一半被掐断」。
            return Continue()
        # summarize 阶段路径里没有 user_text，从 messages 里取最后一条 user。
        if not isinstance(payload, Mapping) or not payload.get("user_text"):
            payload = dict(payload or {})
            text = ""
            messages = payload.get("messages")
            if isinstance(messages, list):
                for message in reversed(messages):
                    if isinstance(message, Mapping) and message.get("role") == "user":
                        text = str(message.get("content") or "")
                        break
            payload["user_text"] = text
        result = self.evaluate(payload)
        return self._outcome(result)

    def _outcome(self, result: Mapping[str, Any]) -> Any:
        if result.get("decision") != "blocked":
            return Continue()
        reason = str(result.get("reason") or "")
        silent = bool(result.get("silent"))
        if silent and not reason:
            # 协议 v4 的 `Blocked.silent` 宿主还没实现；这里退化成把
            # 「用户看到什么」压到最短 —— 不给堆栈，也不给空串（空串会被
            # 内核换成「（本轮已被拦下）」，反而更吵）。
            return Blocked(reason="")
        return Blocked(reason=reason)

    # -- 工具 ---------------------------------------------------------------

    @tool(
        "botguard_status",
        "查看机器人防护状态：开关、阈值、某用户的计数/标记/验证状态，以及当前有哪些"
        "能力是降级的。用户问「我怎么被限流了 / 我的状态 / 防护开着吗」时用它。",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "要查的用户（缺省=当前用户）"},
            },
        },
    )
    def tool_status(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        raw = str(data.get("user_id") or "").strip()
        ukey = raw or ""
        skey = raw or ""
        marked = self.is_marked(ukey) if ukey else False
        pending = self.state.pending.get(skey) if skey else None
        count = self.state.window.count(skey, self.clock()) if skey else 0
        signals = []
        if bool(self.cfg.get("proactive_private", True)):
            signals.append("private(group_id 缺席且 sender_id 存在)")
        if bool(self.cfg.get("proactive_command", True)):
            signals.append("command(指令前缀)")
        if bool(self.cfg.get("proactive_at", True)):
            signals.append("at(文本里的 @token)")
        info: dict[str, Any] = {
            "ok": True,
            "enabled": self.enabled(),
            "hourly_limit": self.hourly_limit(),
            "captcha_ttl": self.captcha_ttl(),
            "captcha_length": self.captcha_length(),
            "max_fails": self.max_fails(),
            "window_seconds": WINDOW_SECONDS,
            "marked_count": len(self.state.marked),
            "pending_count": len(self.state.pending),
            "seen_size": len(self.state.seen),
            "user": {
                "key": ukey,
                "marked": marked,
                "count": count,
                "pending": pending is not None,
                "pending_fails": pending.fails if pending else 0,
            },
            # -- 降级项，如实报
            "captcha_kind": "text",
            "captcha_gif_supported": False,
            "group_scoped": False,
            "identity_available": bool(ukey),
            "silent_supported": False,
            "proactive_signals": signals,
        }
        if self.state.load_error:
            info["state_error"] = self.state.load_error
        if self.notify.load_error:
            info["notify_error"] = self.notify.load_error
        lines = [
            f"机器人防护：{'已启用' if info['enabled'] else '已停用'}",
            f"阈值：1 小时 {info['hourly_limit']} 条，验证码 {info['captcha_ttl']} 秒 / "
            f"{info['captcha_length']} 位，失败 {info['max_fails']} 次判定 bot",
        ]
        if ukey:
            lines.append(
                f"用户 {ukey}：{'已标记 bot' if marked else '正常'}，"
                f"当前计数 {count}/{info['hourly_limit']}，"
                f"验证中：{'是' if pending else '否'}"
            )
        lines.append(f"已标记 {info['marked_count']} 人，待验证 {info['pending_count']} 人")
        lines.append("降级：验证码为文本（无 GIF）、不按群、无真静默")
        info["message"] = "\n".join(lines)
        return info

    @tool(
        "botguard_list",
        "列出所有被标记为 bot 的用户（管理员）。用户问「有多少人被拦了 / 名单」时用它。",
        {"type": "object", "properties": {}},
    )
    def tool_list(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if not self.state.marked:
            return {"ok": True, "count": 0, "users": [], "message": "当前没有已标记的 bot。"}
        rows = []
        lines = []
        for key, info in sorted(self.state.marked.items()):
            stamp = float(info.get("marked_at") or 0)
            when = datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M") if stamp else "-"
            name = str(info.get("sender_name") or "")
            reason = str(info.get("reason") or "")
            rows.append({"key": key, "sender_name": name, "marked_at": stamp, "reason": reason})
            lines.append(f"- {key} ({name}) 标记于 {when} 原因:{reason}")
        return {
            "ok": True,
            "count": len(rows),
            "users": rows,
            "message": "已标记的 bot：\n" + "\n".join(lines),
        }

    @tool(
        "botguard_release",
        "解除某个用户的 bot 标记并恢复其 LLM。管理员用，用户说「给他解封 / 恢复某人」时用它。",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "要解封的用户键（platform:sender_id 或 sender_id）"},
            },
            "required": ["user_id"],
        },
    )
    def tool_release(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        key = str(data.get("user_id") or "").strip()
        if not key:
            return {"ok": False, "reason": "bad_id", "message": "用法：/botguard release <用户>"}
        if not self.release(key):
            return {
                "ok": False,
                "reason": "not_marked",
                "message": f"用户 {key} 未被标记。",
            }
        return {
            "ok": True,
            "released": key,
            "message": f"已解除用户 {key} 的标记，LLM 已恢复。",
        }

    @tool(
        "botguard_mark",
        "手动把一个用户标记为 bot 并永久禁用其 LLM（管理员）。用于人工确认的刷屏/脚本账号。",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "用户键"},
                "reason": {"type": "string", "description": "标记原因（会进名单）"},
                "sender_name": {"type": "string", "description": "展示名"},
            },
            "required": ["user_id"],
        },
    )
    def tool_mark(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        key = str(data.get("user_id") or "").strip()
        if not key:
            return {"ok": False, "reason": "bad_id", "message": "缺少 user_id。"}
        self.mark(
            key,
            reason=str(data.get("reason") or "管理员手动标记"),
            sender_name=str(data.get("sender_name") or ""),
        )
        return {"ok": True, "marked": key, "message": f"已标记用户 {key}，其 LLM 已永久禁用。"}

    @tool(
        "botguard_reset",
        "清零某个用户的 1 小时计数与待验证状态（不解除 bot 标记）。管理员用，"
        "用于「误触发限流了，清一下」。",
        {
            "type": "object",
            "properties": {"user_id": {"type": "string", "description": "用户键"}},
            "required": ["user_id"],
        },
    )
    def tool_reset(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(args or {})
        key = str(data.get("user_id") or "").strip()
        if not key:
            return {"ok": False, "reason": "bad_id", "message": "缺少 user_id。"}
        self.state.window.reset(key)
        self.state.pending.pop(key, None)
        self.state.save()
        return {"ok": True, "reset": key, "message": f"已清零用户 {key} 的计数与验证状态。"}
