"""言而有信：记下群友的承诺，到点/过半提醒。

# 原插件解决什么问题

群里有人说「明天下午三点我把文档发你」。说过就忘，事后没人记得。
`astrbot_plugin_promise_keeper` 干两件事：

1. **检测**：判断一句话是不是承诺，抽出「承诺内容」与「提醒时间」；
2. **提醒**：到点提醒本人，行程过半再提醒一次。

# AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 | 代价 |
|---|---|---|
| 本地训了一个小模型（`PromiseDetector`，BERT 类） | `@filter.event_message_type(ALL)` 拦**每条**群消息，先过 NN 粗筛（`confidence > 0.85` 才进下一步） | 模型文件是插件的一部分，`models/` 缺失就整个功能不可用 |
| `context.get_using_provider()` | NN 过了再调 LLM **二次确认**（JSON 输出） | AstrBot 自己管 LLM 路由，插件白拿 |
| `dateparser` | `_parse_time_to_timestamp()` 一行解析中文时间 | 第三方依赖 |
| `asyncio.create_task` + `while True: await asyncio.sleep(60)` | 自建 60 秒轮询循环发提醒 | 需要进程常驻 + 消息发送通道 |
| `context.send_message(umo, chain)` | 提醒靠 `unified_msg_origin` 回到原会话 | umo 是 AstrBot 的会话地址 |
| `self.html_render(tmpl, data)` + `event.image_result()` | 排行榜/承诺列表渲染成图片 | 依赖内核的模板渲染 |
| `Comp.At` / qq_official 的 `<@openid>` 双形态 | 提醒消息要兼容两种 @ 表达 | 平台差异 |

# 在 Jarvis 里换成什么做法

| 原实现 | Jarvis | 差在哪 |
|---|---|---|
| 本地 NN 检测 | **规则检测**（`detect_promise`）：时间表达 + 承诺动词 + 第一人称 | 规则召回不如模型，但零依赖、可解释、能测 |
| LLM 二次确认 | 保留为**可选**：宿主目前没有「插件主动调 LLM」的通道，`llm_confirm` 只影响是否记录"想要 LLM 确认"的标记 | 真正接上要等宿主补 LLM 能力位 |
| `dateparser` | 自带 `timeparse.parse_due()`，覆盖「3天后/明天下午3点/下周五/今晚8点半/3月15日」 | 模糊表达（「过两天」「月底」）解析不了 → 当没定时间 |
| 60 秒轮询 | **由内核 cron 调 `promise_check_due`** | 宿主没有常驻调度器；工具式检查天然幂等 |
| `context.send_message` | **不发消息**：把待发提醒返回给调用方（内核决定怎么送） | 宿主没有主动出站通道 |
| `html_render` 出图 | **纯文本**（`format_ranking` / `format_user_promises`） | 宿主没有模板渲染与图片发送 |
| 两种 @ 形态 | 提醒文案里写 `@昵称`（纯文本） | 没有 At 组件 |

# 状态

`partial`。**检测 + 存储 + 到点判定 + 文案** 都是完整可用的；
缺的是三样「主动出站」能力：

1. 定时触发（要内核 cron 调工具）
2. 主动发消息（工具只能把要发的内容返回给调用方）
3. 图片渲染（改成纯文本）

这三样都不影响"承诺有没有被记下来、该不该提醒"的正确性 —— 判断逻辑是真的。
"""

from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

_PLUGIN_DIR = Path(__file__).resolve().parent
_SHARED = _PLUGIN_DIR.parent / "_shared"
for _p in (str(_PLUGIN_DIR), str(_SHARED)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import plugin_config  # noqa: E402
import timeparse  # noqa: E402
from plugin_api import Continue, Modified, hook, plugin, tool  # noqa: E402

PLUGIN_ID = "promise-keeper"
VERSION = "1.0.0"
_MAIN_FILE = __file__

DEFAULTS: dict[str, Any] = {
    "state_dir": "",
    "max_due_days": 365,
    "halfway_min_seconds": 120,
    "min_confidence": 0.6,
    "llm_confirm": True,
    "remind_cooldown_seconds": 30,
    "kb_base_url": "http://127.0.0.1:8787",
    "kb_api_key": "",
    "request_timeout": 15.0,
}

#: 承诺动词。必须是**第一人称会做出的动作**，不含「应该/可能」这类模糊词。
COMMIT_VERBS: tuple[str, ...] = (
    "答应", "保证", "承诺", "说好", "约好", "发誓",
    "一定会", "肯定", "务必", "尽量", "争取",
    "发你", "给你", "帮你", "带你", "请你", "教你",
    "交", "还", "补", "做完", "搞完", "写完", "弄完",
)

#: 明确「这不是承诺」的信号：玩笑、疑问、否定、转述。
_NOT_PROMISE = re.compile(
    r"开玩笑|逗你|假的|骗你|才不|绝不|不可能|不会|"
    r"吗？|吗\?|么？|是不是|要不要|能不能|可不可以|"
    r"他说|她说|他说过|据说|听说"
)

#: 第一人称承诺的标志。「我」或自称。
_FIRST_PERSON = re.compile(r"我|俺|咱|本人|老子|爷")

#: 强承诺（几乎不需要时间也值得记）；弱承诺（必须带时间才记，否则天天刷）。
_STRONG = re.compile(r"答应|保证|承诺|发誓|一定会|说好|约好")

#: 询问式（"我明天给你"是承诺，"我能明天给你吗"是提问）。
_QUESTION_TAIL = re.compile(r"[?？]\s*$|吗\s*$|呢\s*$|吧\s*$")


# ---------------------------------------------------------------------------
# 检测（纯函数，可单测）
# ---------------------------------------------------------------------------


def detect_promise(
    text: str,
    *,
    now: datetime | None = None,
    min_confidence: float = 0.6,
    max_due_days: int = 365,
) -> dict[str, Any]:
    """判断一句话是不是承诺，抽出内容与时间。

    返回 ``{is_promise, confidence, content, due, reason, signals}``。
    ``confidence`` 是**规则打分**，不是模型概率 —— 它的用途是给
    ``min_confidence`` 一个门槛，不是假装精确。

    打分口径（累加，上限 1.0）：

    | 信号 | 分 | 为什么 |
    |---|---|---|
    | 命中承诺动词 | +0.35 | 「会做某事」的词汇证据 |
    | 第一人称 | +0.20 | 承诺必须是"我"做的，不是"他应该" |
    | 解析出明确时间 | +0.25 | 有 deadline 才是可提醒的承诺 |
    | 强承诺词（答应/保证/发誓…） | +0.20 | 这类词几乎不用于玩笑 |
    | 否定/疑问/转述 | **直接判否** | 「我才不」不是承诺 |
    | 疑问句尾（吗/呢/吧/问号） | 直接判否 | 「我明天给你吗」是提问 |
    """
    raw = (text or "").strip()
    signals: list[str] = []
    if not raw:
        return _no("空消息")

    if _NOT_PROMISE.search(raw):
        return _no("含否定/疑问/转述信号", signals=["negation"])

    if _QUESTION_TAIL.search(raw):
        return _no("疑问句尾", signals=["question"])

    verb_hits = [verb for verb in COMMIT_VERBS if verb in raw]
    strong = _STRONG.search(raw) is not None
    first_person = _FIRST_PERSON.search(raw) is not None
    due = timeparse.parse_due(raw, now=now, max_days=max_due_days)

    score = 0.0
    if verb_hits:
        score += 0.35
        signals.append(f"verb:{verb_hits[0]}")
    if first_person:
        score += 0.20
        signals.append("first_person")
    if due:
        score += 0.25
        signals.append(f"due:{due['kind']}")
    if strong:
        score += 0.20
        signals.append("strong_commitment")

    if not verb_hits and not strong:
        return _no("没有承诺动词", signals=signals)
    if not first_person:
        # 「他答应明天交」是转述别人的承诺，不该算发言人的。
        return _no("没有第一人称（可能是转述）", signals=signals)
    if not due and not strong:
        # 弱承诺 + 没时间 = 「我帮你看看」。记下来只会天天提醒一堆废话。
        return _no("弱承诺且没有明确时间", signals=signals)

    content = extract_content(raw)
    if not content:
        return _no("抽不出可读的承诺内容", signals=signals)

    confidence = round(min(score, 1.0), 2)
    return {
        "is_promise": confidence >= float(min_confidence),
        "confidence": confidence,
        "content": content,
        "due": due,
        "reason": "规则命中" if confidence >= min_confidence else "置信度低于门槛",
        "signals": signals,
    }


def _no(reason: str, *, signals: Sequence[str] = ()) -> dict[str, Any]:
    return {
        "is_promise": False,
        "confidence": 0.0,
        "content": "",
        "due": None,
        "reason": reason,
        "signals": list(signals),
    }


def strip_time_expressions(text: str) -> str:
    """把文本里所有可识别的时间片段删掉，并清掉留下的方位词。

    为什么不能只删 ``parse_due()["matched"]``：日词分支只会匹配到「明天」，
    而「明天**下午三点**」里的时刻部分留在原处，读起来像话但不是承诺内容。
    逐类清一遍更彻底。
    """
    raw = text or ""
    for pattern in (
        timeparse._RELATIVE,
        timeparse._MONTH_DAY,
        timeparse._WEEKDAY,
        timeparse._DAY_WORD,
        timeparse._CLOCK,
        timeparse._ISO,
    ):
        raw = pattern.sub("", raw)
    # 时间被拿走后会留下孤立的方位词：「周五之前」→「之前」，「3天后」→「后」。
    raw = re.sub(r"\s*(之前|以前|之内|以内)\s*", " ", raw)
    raw = re.sub(r"(^|\s)(前|后|内)(\s|$)", " ", raw)
    raw = re.sub(r"\s+", " ", raw)
    return raw.strip()


def extract_content(text: str) -> str:
    """从原话里抽「承诺内容」。

    原文比复述更可信：模型改写过的承诺，本人会说"我没这么讲"。
    这里只做两件事：去掉时间表达（时间单独存），压掉多余空白与语气词。
    """
    raw = (text or "").strip()
    if not raw:
        return ""
    # 去掉常见的开头语气词
    raw = re.sub(r"^(那个|就是|嗯|呃|啊|诶|那啥)[，,、\s]*", "", raw)
    raw = strip_time_expressions(raw)
    raw = re.sub(r"[，,。！!；;]\s*$", "", raw.strip())
    # 时间被摘掉后可能剩下孤立标点或连词
    raw = re.sub(r"^[，,。、；;\s]+|[，,。、；;\s]+$", "", raw)
    raw = re.sub(r"([，,。；;])\s*(?=[，,。；;])", "", raw)
    raw = " ".join(raw.split())
    return raw[:200]


# ---------------------------------------------------------------------------
# 存储
# ---------------------------------------------------------------------------


def _empty_state() -> dict[str, Any]:
    return {"version": 1, "promises": {}}


class PromiseStore:
    """``{user_id: [promise, ...]}`` 落一份 JSON。

    与原插件同构（`promises_data[user_id] = [record, ...]`），但加了 ``id`` ——
    原插件靠"内容相同就不重复记"去重，那样两条内容一样的提前/延后承诺
    会被误判为重复。有了 id 就能单独标记某一条已提醒。
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, Any] = _empty_state()
        self.load_error = ""

    def load(self) -> "PromiseStore":
        if not self.path.is_file():
            return self
        try:
            raw = json.loads(self.path.read_bytes().decode("utf-8"))
        except (OSError, ValueError) as exc:
            # 坏了按空表跑：宁可丢历史，也别让插件永久起不来。
            self.load_error = f"承诺库读不出来（按空表处理）：{exc}"
            return self
        if isinstance(raw, dict) and isinstance(raw.get("promises"), dict):
            self.data = {"version": int(raw.get("version") or 1), "promises": raw["promises"]}
        return self

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(
            json.dumps(self.data, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
        )

    # -- 查询 ------------------------------------------------------------

    @property
    def promises(self) -> dict[str, list[dict[str, Any]]]:
        return self.data["promises"]

    def all_records(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for records in self.promises.values():
            out.extend(r for r in records if isinstance(r, dict))
        return out

    def of_user(self, user_id: str) -> list[dict[str, Any]]:
        return [r for r in self.promises.get(str(user_id), []) if isinstance(r, dict)]

    # -- 写入 ------------------------------------------------------------

    def add(
        self,
        *,
        user_id: str,
        user_name: str,
        content: str,
        due_ts: float = 0.0,
        session_id: str = "",
        confidence: float = 0.0,
        made_ts: float | None = None,
        promise_id: str = "",
    ) -> dict[str, Any]:
        record = {
            "id": promise_id or f"p{int(time.time() * 1000)}-{len(self.all_records()) + 1}",
            "content": content,
            "user_id": str(user_id),
            "user_name": str(user_name or ""),
            "session_id": str(session_id or ""),
            "due_timestamp": float(due_ts or 0.0),
            "made_timestamp": float(made_ts if made_ts is not None else time.time()),
            "confidence": float(confidence or 0.0),
            "reminded": False,
            "halfway_reminded": False,
        }
        self.promises.setdefault(str(user_id), []).append(record)
        return record

    def find(self, promise_id: str) -> dict[str, Any] | None:
        for record in self.all_records():
            if str(record.get("id") or "") == str(promise_id):
                return record
        return None

    def remove(self, promise_id: str) -> bool:
        for user_id, records in list(self.promises.items()):
            kept = [r for r in records if str(r.get("id") or "") != str(promise_id)]
            if len(kept) != len(records):
                if kept:
                    self.promises[user_id] = kept
                else:
                    self.promises.pop(user_id, None)
                return True
        return False


# ---------------------------------------------------------------------------
# 到期判定（纯函数）
# ---------------------------------------------------------------------------


def due_reminders(
    records: Iterable[Mapping[str, Any]],
    *,
    now: float | None = None,
    halfway_min_seconds: int = 120,
) -> list[dict[str, Any]]:
    """算出这一轮该发哪些提醒。**不改输入** —— 标记由调用方在发送成功后做。

    两类提醒（与原插件一致）：

    - ``due``：到点了
    - ``halfway``：中途过半（总时长 > ``halfway_min_seconds`` 才有意义，
      否则一个 2 分钟的承诺会在 1 分钟时被提醒一次，然后 1 分钟后再提醒一次）

    为什么不在这里标记 ``reminded``：**发送可能失败**。先标记再发送，
    一条消息失败就永久丢失提醒。所以判定只读，标记在发送成功之后。
    """
    current = float(now if now is not None else time.time())
    out: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, Mapping):
            continue
        due_ts = float(record.get("due_timestamp") or 0.0)
        if due_ts <= 0:
            continue  # 「没定时间」的承诺只记不提醒
        made_ts = float(record.get("made_timestamp") or 0.0)

        if not record.get("reminded") and due_ts <= current:
            out.append({"kind": "due", "record": dict(record)})
            continue

        if record.get("reminded"):
            continue

        total = due_ts - made_ts
        if total < float(halfway_min_seconds):
            continue
        halfway_ts = made_ts + total / 2.0
        if not record.get("halfway_reminded") and current >= halfway_ts:
            out.append({"kind": "halfway", "record": dict(record)})
    return out


def build_reminder_text(reminder: Mapping[str, Any], *, now: float | None = None) -> str:
    """把一条提醒渲染成可直接发出去的文本。

    qq_official 的 At 会被静默丢弃，所以这里**一律**用 ``@昵称 文本`` 的纯文本形态：
    一个能看到的 @昵称 比一个被吞掉的 At 组件有用。
    """
    record = reminder.get("record") or {}
    kind = str(reminder.get("kind") or "")
    content = str(record.get("content") or "")
    name = str(record.get("user_name") or record.get("user_id") or "")
    who = f"@{name} " if name else ""
    due_ts = float(record.get("due_timestamp") or 0)

    if kind == "due":
        extra = timeparse.describe_remaining(due_ts, now=now)
        return f"{who}喂！你之前承诺的「{content}」时间到啦！" + (
            f"（{extra}）" if extra else ""
        )
    if kind == "halfway":
        deadline = timeparse.format_ts(due_ts)
        return f"{who}提醒一下，你承诺的「{content}」时间已经过半咯" + (
            f"（截止 {deadline}）" if deadline else ""
        )
    return f"{who}{content}"


def mark_reminded(store: PromiseStore, reminders: Sequence[Mapping[str, Any]]) -> int:
    """发送成功后标记。返回标记条数。

    只标 ``reminded``，不改 ``halfway_reminded`` —— 到点了不该再发过半提醒，
    ``due_reminders`` 里已经用 ``continue`` 把这类排除了。
    """
    marked = 0
    for reminder in reminders:
        record = reminder.get("record") or {}
        live = store.find(str(record.get("id") or ""))
        if live is None:
            continue
        if str(reminder.get("kind") or "") == "due":
            live["reminded"] = True
        elif str(reminder.get("kind") or "") == "halfway":
            live["halfway_reminded"] = True
        marked += 1
    if marked:
        store.save()
    return marked


# ---------------------------------------------------------------------------
# 文案（替代 html_render）
# ---------------------------------------------------------------------------


def format_ranking(records: Sequence[Mapping[str, Any]], *, top: int = 10) -> str:
    """承诺排行榜。原来是 HTML → 图片，这里纯文本。

    按**条数**排（与原插件一致），同数按名字排 —— 不稳定排序会让同一份数据
    两次渲染顺序不同。
    """
    counts: dict[str, int] = {}
    for record in records:
        name = str(record.get("user_name") or record.get("user_id") or "未知")
        counts[name] = counts.get(name, 0) + 1
    if not counts:
        return "目前还没有任何人的承诺记录哦。"
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    lines = ["🏆 【言而有信】承诺排行榜"]
    for index, (name, count) in enumerate(ordered[: max(1, top)], start=1):
        lines.append(f"{index}. {name} — {count} 次")
    return "\n".join(lines)


def format_user_promises(
    records: Sequence[Mapping[str, Any]],
    *,
    user_name: str = "",
    now: float | None = None,
) -> str:
    """某个人的承诺列表。原来也是出图，这里纯文本。

    状态口径与原插件一致：``✅(已提醒)`` / ``⏳(截止于 …)`` / ``📝(已记录)``。
    """
    if not records:
        return f"没有找到 {user_name or '该用户'} 的承诺记录。"
    lines = [f"【{user_name or '用户'}】的承诺列表"]
    for record in records:
        done = bool(record.get("reminded"))
        due_ts = float(record.get("due_timestamp") or 0)
        content = str(record.get("content") or "")
        if done:
            status = "✅(已提醒)"
        elif due_ts:
            status = f"⏳(截止于 {timeparse.format_ts(due_ts)}，{timeparse.describe_remaining(due_ts, now=now)})"
        else:
            status = "📝(已记录)"
        lines.append(f"- {status} {content}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="记录群友的承诺并在到点/过半时提醒（检测用规则，提醒由内核 cron 触发）",
    capabilities=["tools", "hooks"],
)
class PromiseKeeper:
    """工具负责记录/查询/取待发提醒；钩子负责自动检测。"""

    def __init__(self) -> None:
        self.cfg = plugin_config.load_config(
            PLUGIN_ID,
            DEFAULTS,
            manifest_path=plugin_config.default_manifest_path(_MAIN_FILE),
        )
        base = str(self.cfg.get("state_dir") or "").strip()
        self.var_dir = Path(base) if base else (_PLUGIN_DIR / "var")
        self.var_dir.mkdir(parents=True, exist_ok=True)
        self.store = PromiseStore(self.var_dir / "promises.json").load()
        self._last_remind_at: float = 0.0

    # -- 记录 ------------------------------------------------------------

    def observe(
        self,
        text: str,
        *,
        user_id: str,
        user_name: str = "",
        session_id: str = "",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """看一句话，是承诺就记下。返回 ``{recorded, detection, promise}``。"""
        detection = detect_promise(
            text,
            min_confidence=float(self.cfg.get("min_confidence") or 0.6),
            max_due_days=int(self.cfg.get("max_due_days") or 365),
        )
        if not detection["is_promise"]:
            return {"recorded": False, "detection": detection, "promise": None}

        due_ts = float((detection.get("due") or {}).get("timestamp") or 0.0)
        if dry_run:
            return {
                "recorded": False,
                "detection": detection,
                "promise": {"content": detection["content"], "due_timestamp": due_ts},
                "note": "dry_run：没有写入",
            }

        record = self.store.add(
            user_id=str(user_id),
            user_name=user_name,
            content=str(detection["content"]),
            due_ts=due_ts,
            session_id=session_id,
            confidence=float(detection["confidence"]),
        )
        self.store.save()
        return {"recorded": True, "detection": detection, "promise": record}

    # -- 提醒 ------------------------------------------------------------

    def pending(self, *, limit: int = 20) -> dict[str, Any]:
        """取当前该发的提醒（**不发**，把要发的内容交出去）。

        ``cooldown`` 生效：距上次调用不足 ``remind_cooldown_seconds`` 就回空，
        防止内核 cron 设得密时同一批承诺被反复催。
        """
        now = time.time()
        cooldown = float(self.cfg.get("remind_cooldown_seconds") or 0)
        if cooldown > 0 and (now - self._last_remind_at) < cooldown:
            return {
                "ok": True,
                "reminders": [],
                "count": 0,
                "note": f"冷却中（距上次 {int(now - self._last_remind_at)}s < {int(cooldown)}s）",
            }

        reminders = due_reminders(
            self.store.all_records(),
            now=now,
            halfway_min_seconds=int(self.cfg.get("halfway_min_seconds") or 120),
        )
        items = [
            {
                "kind": item["kind"],
                "promise_id": str((item.get("record") or {}).get("id") or ""),
                "content": str((item.get("record") or {}).get("content") or ""),
                "user_id": str((item.get("record") or {}).get("user_id") or ""),
                "user_name": str((item.get("record") or {}).get("user_name") or ""),
                "session_id": str((item.get("record") or {}).get("session_id") or ""),
                "due_timestamp": float((item.get("record") or {}).get("due_timestamp") or 0),
                "text": build_reminder_text(item, now=now),
            }
            for item in reminders[: max(1, int(limit))]
        ]
        self._last_remind_at = now
        return {
            "ok": True,
            "reminders": items,
            "count": len(items),
            "note": "这些提醒**还没发**：宿主没有主动出站通道，请由内核发送后再调 promise_ack_reminder。",
        }

    def ack(self, promise_ids: Sequence[str], *, kind: str = "due") -> dict[str, Any]:
        """确认「已经发出去了」。标记为非待提醒。"""
        marked = 0
        for promise_id in promise_ids:
            record = self.store.find(str(promise_id))
            if record is None:
                continue
            if kind == "due":
                record["reminded"] = True
            elif kind == "halfway":
                record["halfway_reminded"] = True
            marked += 1
        if marked:
            self.store.save()
        return {"ok": True, "marked": marked, "requested": len(promise_ids)}

    # -- 查询 ------------------------------------------------------------

    def ranking(self, *, top: int = 10) -> dict[str, Any]:
        records = self.store.all_records()
        return {
            "ok": True,
            "total": len(records),
            "text": format_ranking(records, top=top),
            "counts": _counts(records)[: max(1, int(top))],
        }

    def user_promises(self, user_id: str, *, user_name: str = "") -> dict[str, Any]:
        records = self.store.of_user(user_id)
        return {
            "ok": True,
            "user_id": str(user_id),
            "total": len(records),
            "text": format_user_promises(records, user_name=user_name or str(user_id)),
            "promises": [
                {
                    "id": str(r.get("id") or ""),
                    "content": str(r.get("content") or ""),
                    "due_timestamp": float(r.get("due_timestamp") or 0),
                    "reminded": bool(r.get("reminded")),
                }
                for r in records
            ],
        }

    def status(self) -> dict[str, Any]:
        records = self.store.all_records()
        now = time.time()
        pending = [
            r
            for r in records
            if not r.get("reminded") and float(r.get("due_timestamp") or 0) > now
        ]
        return {
            "status": "partial",
            "records": len(records),
            "users": len(self.store.promises),
            "pending": len(pending),
            "overdue_unreminded": len(
                [
                    r
                    for r in records
                    if not r.get("reminded")
                    and 0 < float(r.get("due_timestamp") or 0) <= now
                ]
            ),
            "store_path": str(self.store.path),
            "store_error": self.store.load_error or None,
            "missing": [
                "定时触发（要内核 cron 调 promise_check_due）",
                "主动发消息（工具只把文案交出去，不自己发）",
                "图片渲染（排行榜/列表改为纯文本）",
                "本地小模型检测（改成规则打分，召回不如模型）",
            ],
        }

    # -- 钩子 ------------------------------------------------------------

    @hook("on_turn_begin", priority=60)
    def on_turn_begin(self, ctx: Any = None) -> Any:
        """在每轮开始前看一眼用户说了什么，是承诺就静默记下来。

        为什么挂 ``on_turn_begin`` 而不是原插件的 ``event_message_type(ALL)``：
        Jarvis 只在"这一轮真被处理"的时候给钩子，所以**没有** AstrBot 那种
        "每条群消息都要过一次模型"的开销问题 —— 也就没必要先粗筛再复核。

        返回 ``Continue()`` 永远是放行：记录承诺不该改变对话走向。
        记录失败也不拦 —— 承诺库写不进去是我们的问题，不该让用户背。
        """
        if ctx is None:
            return Continue()
        payload = ctx.payload if hasattr(ctx, "payload") else ctx
        if not isinstance(payload, Mapping):
            return Continue()
        text = str(payload.get("user_text") or "").strip()
        user_id = str(payload.get("user_id") or payload.get("sender_id") or "").strip()
        if not text or not user_id:
            # 没有 user_id 就不记：记下来也没法 @ 人，只会变成一条无人认领的记录。
            return Continue()
        try:
            self.observe(
                text,
                user_id=user_id,
                user_name=str(payload.get("user_name") or payload.get("sender_name") or ""),
                session_id=str(payload.get("session_id") or ""),
            )
        except Exception:  # noqa: BLE001 - 记录失败不能影响对话
            return Continue()
        return Continue()

    # -- 工具 ------------------------------------------------------------

    @tool(
        "promise_observe",
        "看一句话是不是承诺，是就记下来（内容 + 提醒时间）。"
        "用户说「记一下我答应的事」「我明天三点交文档」时用它。"
        "返回 recorded 表示有没有落库，detection 里的 signals 说明为什么这么判。",
        {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "原话"},
                "user_id": {"type": "string", "description": "说话人 id"},
                "user_name": {"type": "string", "description": "说话人昵称（提醒时 @ 它）"},
                "session_id": {"type": "string", "description": "会话 id，提醒回哪里"},
                "dry_run": {"type": "boolean", "description": "只判不记"},
            },
            "required": ["text", "user_id"],
        },
    )
    def tool_observe(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        spec = args or {}
        text = str(spec.get("text") or "")
        user_id = str(spec.get("user_id") or "")
        if not text.strip():
            return {"recorded": False, "error": "text 不能为空"}
        if not user_id.strip():
            return {"recorded": False, "error": "user_id 不能为空"}
        return self.observe(
            text,
            user_id=user_id,
            user_name=str(spec.get("user_name") or ""),
            session_id=str(spec.get("session_id") or ""),
            dry_run=bool(spec.get("dry_run")),
        )

    @tool(
        "promise_check_due",
        "取出当前该发的承诺提醒（到点的 + 中途过半的）。"
        "**它不发送**，只返回 [{kind, user_name, text, session_id}]，由调用方决定怎么发；"
        "发完调 promise_ack_reminder 标记。内核 cron 应该周期性调它。",
        {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "最多取几条（缺省 20）"}
            },
        },
    )
    def tool_check_due(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        spec = args or {}
        try:
            limit = int(spec.get("limit") or 20)
        except (TypeError, ValueError):
            limit = 20
        return self.pending(limit=limit)

    @tool(
        "promise_ack_reminder",
        "确认提醒已经发出去了（标记为非待提醒）。"
        "必须在真的发送成功之后调 —— 先标记再发送会让一条失败的消息永久丢失提醒。",
        {
            "type": "object",
            "properties": {
                "promise_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "要标记的承诺 id",
                },
                "kind": {
                    "type": "string",
                    "enum": ["due", "halfway"],
                    "description": "提醒类型（缺省 due）",
                },
            },
            "required": ["promise_ids"],
        },
    )
    def tool_ack(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        spec = args or {}
        ids = spec.get("promise_ids")
        if not isinstance(ids, list):
            return {"ok": False, "error": "promise_ids 必须是数组"}
        kind = str(spec.get("kind") or "due")
        if kind not in ("due", "halfway"):
            return {"ok": False, "error": f"kind 只能是 due / halfway，收到 {kind!r}"}
        return self.ack([str(x) for x in ids], kind=kind)

    @tool(
        "promise_ranking",
        "承诺排行榜（谁许下的承诺最多）。用户问「谁最不靠谱」「承诺排行」时用它。",
        {"type": "object", "properties": {"top": {"type": "integer", "description": "取前几名（缺省 10）"}}},
    )
    def tool_ranking(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        spec = args or {}
        try:
            top = int(spec.get("top") or 10)
        except (TypeError, ValueError):
            top = 10
        return self.ranking(top=max(1, min(top, 50)))

    @tool(
        "promise_list",
        "看某个人的承诺列表（含状态与截止时间）。用户问「我答应过什么」「他还欠我什么」时用它。",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "要查的人"},
                "user_name": {"type": "string", "description": "展示用昵称"},
            },
            "required": ["user_id"],
        },
    )
    def tool_list(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        spec = args or {}
        user_id = str(spec.get("user_id") or "")
        if not user_id.strip():
            return {"ok": False, "error": "user_id 不能为空"}
        return self.user_promises(user_id, user_name=str(spec.get("user_name") or ""))

    @tool(
        "promise_status",
        "承诺库状态：记录数、待提醒数、缺哪些能力。用户问「言而有信在跑吗」时用它。",
        {"type": "object", "properties": {}},
    )
    def tool_status(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return self.status()


def _counts(records: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    counts: dict[str, int] = {}
    for record in records:
        name = str(record.get("user_name") or record.get("user_id") or "未知")
        counts[name] = counts.get(name, 0) + 1
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return [{"name": name, "count": count} for name, count in ordered]
