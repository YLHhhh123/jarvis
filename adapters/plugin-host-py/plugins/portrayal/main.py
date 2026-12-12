"""人物画像 / 克隆人格（移植自 `astrbot_plugin_portrayal` v1.0.0）。

# 原插件解决什么问题

管理员 @ 一个群友发 `/画像 @某人 3`，插件用 OneBot `get_group_msg_history` 往前
翻若干页群消息、按发送者过滤出该人的发言，连同资料一起拼成 prompt 丢给 LLM，
让模型写一段画像；`/克隆人格` 写的是「可当人格用的 system prompt」；
`/切换人格` 把这段 prompt 装进 AstrBot 的 persona 系统并同步 bot 昵称/头像；
`/恢复人格` 还原。另外 `on_llm_request` 会把当前说话人的画像注入 system prompt。

# AstrBot 的什么机制迫使它那样实现

1. **画像本身没有存储层。** 它自己算 `StarTools.get_data_dir()`，往
   `portrayal.json` 里写 `UserProfile` dataclass。
2. **翻历史要自己去重与续扫。** `MessageManager` 维护「群级游标」与
   「用户级缓存」：同一群多人查画像时共用扫描进度，每翻一页把**所有**人的
   发言都缓存起来，下次别人查就命中。缓存有 TTL，过期整群清掉。
3. **人格写在宿主里。** `/切换人格` 调的是
   `context.persona_manager.update_persona/create_persona` +
   `conversation_manager.update_conversation_persona_id`，还要
   `sp.put_async` 存一份「原始 bot 昵称/头像」，因为切人格会把 bot 资料一起改掉。
4. **反查群友资料靠平台。** `event.bot.get_stranger_info(user_id=...)`。

# Jarvis 里换成什么

- **统计与人格生成是纯逻辑，完整实现**：`analyze_messages()` 算发言数、
  词频、活跃时段、平均长度、常用表情/口头禅；`build_persona_prompt()`
  把统计 + 发言样本拼成 prompt；`parse_persona_result()` 清洗模型输出。
- **群级游标 + 用户缓存保留**，但收成 `MessageCache` 对象（TTL、命中判定、
  续扫多少页全可测），不再和插件实例纠缠。
- **画像存档是 `ProfileStore`**：查找/写入/JSON 往返/坏数据容错。
- **人格切换走平台抽象**：`host.list_personas`（已有）+ 昵称/头像写入
  （`qq.set_qq_profile` / `qq.set_qq_avatar`，已有）。**但「把 system prompt
  装进某个会话的人格」这个动作宿主没有**，记在缺口里。

# 缺什么（partial）

| 需要的能力 | 原实现 | 现状 |
|---|---|---|
| 翻群历史 | `get_group_msg_history` | 缺 → 消息由调用方传进来（`messages` 参数） |
| 查群友资料 | `get_stranger_info` | ✅ `qq.get_stranger_info` 有 |
| 装人格到会话 | `persona_manager` + `conversation_manager` | ❌ 宿主没有「按会话设人格」的动作 |
| 同步 bot 昵称/头像 | `set_qq_profile` / `set_qq_avatar` | ✅ 有 |
| 调 LLM | `provider.text_chat` | ❌ 宿主没有「插件主动调模型」的工具，只能返回 prompt 给内核 |

最后一条决定了 `portrait_analyze` 的定位：它返回**拼好的 prompt 与统计**，
由内核/调用方去调模型。这是刻意的 —— 编一个假分析结果比不返回更糟。
"""

from __future__ import annotations

import json
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

import platform_api
import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "portrayal"
VERSION = "1.0.0"

REQUIRED_ACTIONS: tuple[str, ...] = (
    "session.context",
    "qq.get_stranger_info",
)

MISSING_ACTIONS: tuple[str, ...] = (
    "qq.get_group_msg_history",   # 翻群历史（画像的素材来源）
    "host.set_session_persona",   # 把 system prompt 装进某个会话的人格
    "llm.generate",               # 插件主动调模型
)

#: 画像 / 克隆人格的默认提示词（原插件 `builtin_prompts.yaml` 的意图，这里保留两份）。
DEFAULT_PORTRAIT_PROMPT = (
    "你是群聊行为分析员。请根据下面这位群友的资料与历史发言，写一份画像。\n"
    "要求：\n"
    "1. 只用材料里能支撑的结论，不要编造经历、职业、所在地。\n"
    "2. 分四段写：说话风格、关注话题、互动习惯、与人相处的方式。\n"
    "3. 每段 2–4 句，用「他/她」指代，不要出现「根据聊天记录」这类元叙述。\n"
    "4. 总长 300–600 字。\n"
    "目标昵称：{nickname}"
)

DEFAULT_CLONE_PROMPT = (
    "你现在要扮演群友「{nickname}」。\n"
    "下面是他的资料与历史发言。请提炼成一段可以直接当 system prompt 用的角色设定：\n"
    "1. 用第一人称写「我是……」的口吻设定，不要写分析。\n"
    "2. 保留他的口头禅、标点习惯、句长偏好、常用表情。\n"
    "3. 写清他会关心什么、对什么不耐烦、怎么跟人开玩笑。\n"
    "4. 不要提及这是模仿，不要提及 AI。\n"
    "5. 总长 400–800 字。\n"
    "目标昵称：{nickname}"
)

#: 常见中文停用词（做词频时剔掉，避免「的/了/是」霸榜）。
STOPWORDS: frozenset[str] = frozenset(
    """
    的 了 是 我 你 他 她 它 们 这 那 有 在 就 都 也 和 与 及 或 而 但 如果 因为
    所以 一个 一下 什么 怎么 这样 那样 我们 你们 他们 自己 不是 没有 可以 应该
    现在 时候 已经 还是 就是 真的 其实 然后 但是 而且 或者 如果 虽然 不过 只是
    啊 吧 呢 吗 哦 嗯 哈 呀 哇 诶 唉 哎 咦 嘿 咯 啦 嘛 呗 囖
    """.split()
)

#: 词频里保留的最短长度。
MIN_TOKEN_LEN = 2
#: 默认取多少条发言做素材。
DEFAULT_MAX_MSG_COUNT = 400
#: 缓存在多久后失效（秒），原插件 `cache_ttl_min` 默认 30 分钟。
DEFAULT_CACHE_TTL = 30 * 60
#: 每页取多少条（原插件 `per_query_count`）。
DEFAULT_PER_PAGE = 200


# ---------------------------------------------------------------------------
# 用户资料（原插件 `model.py` 的 UserProfile）
# ---------------------------------------------------------------------------


@dataclass
class UserProfile:
    """一个群友的资料 + 画像 + 克隆人格。"""

    user_id: str
    nickname: str = ""
    remark: str = ""
    sex: str = ""
    birthday: str = ""
    phone: str = ""
    email: str = ""
    address: str = ""
    long_nick: str = ""
    portrait: str = ""
    timestamp: int = 0
    clone_prompt: str = ""

    #: 展示用的字段顺序（原插件 `to_text` 的 meta 表）。
    FIELDS: tuple[tuple[str, str], ...] = (
        ("user_id", "QQ号"),
        ("nickname", "昵称"),
        ("remark", "备注"),
        ("sex", "性别"),
        ("birthday", "生日"),
        ("phone", "电话"),
        ("email", "邮箱"),
        ("address", "现居"),
        ("long_nick", "签名"),
    )

    @property
    def persona_id(self) -> str:
        """人格 id：``昵称_QQ号``。原插件同形。"""
        return f"{self.nickname}_{self.user_id}"

    def to_text(self) -> str:
        """多行资料文本，空的字段不出现。"""
        lines = [
            f"{label}：{value}"
            for key, label in self.FIELDS
            if (value := getattr(self, key)) not in ("", None, 0)
        ]
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "nickname": self.nickname,
            "remark": self.remark,
            "sex": self.sex,
            "birthday": self.birthday,
            "phone": self.phone,
            "email": self.email,
            "address": self.address,
            "long_nick": self.long_nick,
            "portrait": self.portrait,
            "timestamp": self.timestamp,
            "clone_prompt": self.clone_prompt,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "UserProfile | None":
        if not isinstance(data, Mapping):
            return None
        user_id = str(data.get("user_id") or "").strip()
        if not user_id:
            return None
        known = {f for f, _ in cls.FIELDS} | {"portrait", "timestamp", "clone_prompt"}
        payload: dict[str, Any] = {"user_id": user_id}
        for key in known - {"user_id"}:
            if key not in data:
                continue
            value = data[key]
            if key == "timestamp":
                try:
                    payload[key] = int(value or 0)
                except (TypeError, ValueError):
                    payload[key] = 0
            else:
                payload[key] = str(value or "")
        return cls(**payload)

    @classmethod
    def from_qq_data(cls, user_id: str, data: Mapping[str, Any] | None) -> "UserProfile":
        """从 `get_stranger_info` 的返回组装。字段名映射与原插件一致。"""
        source = data if isinstance(data, Mapping) else {}
        return cls(
            user_id=str(user_id),
            nickname=str(source.get("nickname") or ""),
            remark=str(source.get("remark") or ""),
            sex=str(source.get("sex") or ""),
            birthday=str(source.get("birthday") or ""),
            phone=str(source.get("phone") or ""),
            email=str(source.get("email") or ""),
            address=str(source.get("address") or ""),
            long_nick=str(source.get("long_nick") or ""),
        )


# ---------------------------------------------------------------------------
# 发言统计（原插件没有这一层，但画像是靠它支撑的；这里做成纯函数）
# ---------------------------------------------------------------------------


#: 中文分词：连续汉字取 2 字滑窗（无第三方分词器），英文/数字按词。
_RE_HAN_RUN = re.compile(r"[\u4e00-\u9fff]+")
_RE_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_']+")
_RE_EMOJI = re.compile(r"\[[^\]\[]{1,6}\]")
_RE_PUNCT_TAIL = re.compile(r"([。！？!?~～…]+)\s*$")


def tokenize(text: str) -> list[str]:
    """把一段话切成词。

    没有第三方分词器，所以：汉字按 2 字滑窗（「今天天气」→ 今天/天天/天气），
    英文/数字按词，其余丢弃。这比按字切更有信息量，比引 jieba 更轻。
    """
    body = str(text or "")
    tokens: list[str] = []
    for run in _RE_HAN_RUN.findall(body):
        if len(run) < MIN_TOKEN_LEN:
            continue
        if len(run) == MIN_TOKEN_LEN:
            tokens.append(run)
            continue
        tokens.extend(run[i:i + MIN_TOKEN_LEN] for i in range(len(run) - 1))
    tokens.extend(match.group(0).lower() for match in _RE_WORD.finditer(body))
    return [token for token in tokens if token not in STOPWORDS]


def top_tokens(texts: Iterable[str], *, limit: int = 20) -> list[tuple[str, int]]:
    """词频前 N（剔停用词）。"""
    counter: Counter[str] = Counter()
    for text in texts:
        counter.update(tokenize(text))
    return counter.most_common(max(0, int(limit)))


def hour_bucket(timestamp: Any, *, tz_offset_hours: int = 8) -> int | None:
    """把一个时间戳落到 0–23 的小时桶。非法输入返回 ``None``。"""
    try:
        value = float(timestamp)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return int(((value + tz_offset_hours * 3600) % 86400) // 3600)


def peak_hours(hours: Counter[int], *, limit: int = 3) -> list[int]:
    """最活跃的几个小时（按次数降序，次数相同按小时升序）。"""
    ordered = sorted(hours.items(), key=lambda item: (-item[1], item[0]))
    return [hour for hour, _count in ordered[: max(0, int(limit))]]


def catchphrases(texts: Sequence[str], *, limit: int = 5, min_count: int = 2) -> list[str]:
    """口头禅：出现 ≥ ``min_count`` 次的**整句**（去重后按次数排序）。

    比词频更贴近「这个人怎么说话」—— 原插件的画像 prompt 里就有「口头禅」这一项。
    """
    counter: Counter[str] = Counter()
    for text in texts:
        body = str(text or "").strip()
        if body:
            counter[body] += 1
    return [body for body, count in counter.most_common() if count >= min_count][:limit]


def punctuation_style(texts: Sequence[str]) -> dict[str, int]:
    """句尾标点偏好：``{"！": 12, "~": 3}``。"""
    counter: Counter[str] = Counter()
    for text in texts:
        match = _RE_PUNCT_TAIL.search(str(text or ""))
        if match:
            counter[match.group(1)] += 1
    return dict(counter.most_common())


@dataclass
class MessageStats:
    """一个人的发言统计。"""

    user_id: str
    nickname: str = ""
    count: int = 0
    chars: int = 0
    avg_length: float = 0.0
    hours: dict[int, int] = field(default_factory=dict)
    peak_hours: list[int] = field(default_factory=list)
    top_words: list[tuple[str, int]] = field(default_factory=list)
    catchphrases: list[str] = field(default_factory=list)
    punctuation: dict[str, int] = field(default_factory=dict)
    emoji: list[tuple[str, int]] = field(default_factory=list)
    symbols: list[tuple[str, int]] = field(default_factory=list)
    first_seen: int = 0
    last_seen: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "nickname": self.nickname,
            "count": self.count,
            "chars": self.chars,
            "avg_length": round(self.avg_length, 2),
            "hours": {str(k): v for k, v in sorted(self.hours.items())},
            "peak_hours": list(self.peak_hours),
            "top_words": [{"word": w, "count": c} for w, c in self.top_words],
            "catchphrases": list(self.catchphrases),
            "punctuation": dict(self.punctuation),
            "emoji": [{"mark": m, "count": c} for m, c in self.emoji],
            "symbols": [{"mark": m, "count": c} for m, c in self.symbols],
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
        }

    def render(self) -> str:
        """给人看的一段统计。"""
        lines = [f"发言 {self.count} 条，共 {self.chars} 字，平均 {self.avg_length:.1f} 字/条"]
        if self.peak_hours:
            lines.append("活跃时段：" + "、".join(f"{h}点" for h in self.peak_hours))
        if self.top_words:
            lines.append(
                "高频词：" + "、".join(f"{w}×{c}" for w, c in self.top_words[:10])
            )
        if self.catchphrases:
            lines.append("常出现整句：" + "；".join(self.catchphrases[:3]))
        if self.emoji:
            lines.append("常用表情：" + "、".join(f"{m}×{c}" for m, c in self.emoji[:5]))
        if self.punctuation:
            lines.append("句尾标点：" + "、".join(f"{p}×{c}" for p, c in list(self.punctuation.items())[:3]))
        return "\n".join(lines)


def message_text(message: Mapping[str, Any]) -> str:
    """从一条 OneBot 消息里抽出纯文本。"""
    segments = message.get("message")
    if isinstance(segments, str):
        return segments.strip()
    if not isinstance(segments, list):
        return ""
    parts: list[str] = []
    for segment in segments:
        if not isinstance(segment, Mapping):
            continue
        if str(segment.get("type") or "") != "text":
            continue
        data = segment.get("data")
        if isinstance(data, Mapping):
            parts.append(str(data.get("text") or ""))
    return "".join(parts).strip()


def sender_id_of(message: Mapping[str, Any]) -> str:
    sender = message.get("sender")
    if isinstance(sender, Mapping) and sender.get("user_id") is not None:
        return str(sender["user_id"])
    return ""


def sender_name_of(message: Mapping[str, Any]) -> str:
    sender = message.get("sender")
    if not isinstance(sender, Mapping):
        return ""
    return str(sender.get("card") or sender.get("nickname") or "").strip()


def analyze_messages(
    messages: Sequence[Mapping[str, Any]],
    *,
    user_id: str,
    nickname: str = "",
    tz_offset_hours: int = 8,
) -> MessageStats:
    """把一串群消息里**某个人**的发言统计出来。

    这就是原插件画像部分真正需要的素材（它当时直接把这些原文塞给 LLM）。
    非本人发言、无文本发言（纯图片/表情）都跳过。
    """
    target = str(user_id)
    texts: list[str] = []
    hours: Counter[int] = Counter()
    stamps: list[int] = []
    chars = 0

    for message in messages:
        if not isinstance(message, Mapping):
            continue
        if sender_id_of(message) != target:
            continue
        text = message_text(message)
        if not text:
            continue
        texts.append(text)
        chars += len(text)
        bucket = hour_bucket(message.get("time"), tz_offset_hours=tz_offset_hours)
        if bucket is not None:
            hours[bucket] += 1
        try:
            stamp = int(message.get("time") or 0)
        except (TypeError, ValueError):
            stamp = 0
        if stamp > 0:
            stamps.append(stamp)

    emoji_counter: Counter[str] = Counter()
    symbol_counter: Counter[str] = Counter()
    for text in texts:
        for mark in _RE_EMOJI.findall(text):
            emoji_counter[mark] += 1
        for mark in _RE_PUNCT_TAIL.findall(text):
            symbol_counter[mark] += 1

    count = len(texts)
    # 昵称从「本人的第一条消息」取，不是从 ``messages[0]`` —— 列表里可能混进
    # 别人的消息，甚至是 ``None``（历史接口的坏数据）。
    fallback_name = ""
    for message in messages:
        if isinstance(message, Mapping) and sender_id_of(message) == target:
            fallback_name = sender_name_of(message)
            if fallback_name:
                break
    effective_name = nickname or fallback_name
    return MessageStats(
        user_id=target,
        nickname=effective_name,
        count=count,
        chars=chars,
        avg_length=(chars / count) if count else 0.0,
        hours=dict(hours),
        peak_hours=peak_hours(hours),
        top_words=top_tokens(texts),
        catchphrases=catchphrases(texts),
        punctuation=punctuation_style(texts),
        emoji=emoji_counter.most_common(10),
        symbols=symbol_counter.most_common(10),
        first_seen=min(stamps) if stamps else 0,
        last_seen=max(stamps) if stamps else 0,
    )


# ---------------------------------------------------------------------------
# 群消息缓存（原插件 `MessageManager`）
# ---------------------------------------------------------------------------


@dataclass
class MessageCache:
    """按「群 → 用户」缓存发言，带群级扫描游标与 TTL。

    原插件的核心优化在这里：同一群多人查画像时共用扫描进度，每翻一页把
    **所有人**的发言都缓存起来。这里把纯逻辑拆出来，平台翻页由调用方做。
    """

    ttl_seconds: float = DEFAULT_CACHE_TTL
    per_page: int = DEFAULT_PER_PAGE
    max_msg_count: int = DEFAULT_MAX_MSG_COUNT
    clock: Callable[[], float] = field(default=time.time)
    #: ``{"group:user": {"texts": [...], "timestamp": ts}}``
    entries: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: ``{"group": message_seq}``
    cursors: dict[str, int] = field(default_factory=dict)

    @staticmethod
    def _user_key(group_id: str, user_id: str) -> str:
        return f"{group_id}:{user_id}"

    # -- 读 -------------------------------------------------------------

    def get(self, group_id: str, user_id: str) -> list[str]:
        """取某人的缓存发言；TTL 过期时**整个群**一起清掉（原插件行为）。"""
        key = self._user_key(str(group_id), str(user_id))
        entry = self.entries.get(key)
        if not entry:
            return []
        if self.clock() - float(entry.get("timestamp") or 0) > self.ttl_seconds:
            self.invalidate_group(group_id)
            return []
        return list(entry.get("texts") or [])

    def group_count(self, group_id: str) -> int:
        """该群已缓存的发言总条数（跨所有用户）。"""
        prefix = f"{group_id}:"
        return sum(
            len(entry.get("texts") or [])
            for key, entry in self.entries.items()
            if key.startswith(prefix)
        )

    def cursor(self, group_id: str) -> int:
        return int(self.cursors.get(str(group_id), 0) or 0)

    # -- 写 -------------------------------------------------------------

    def collect(self, group_id: str, messages: Sequence[Mapping[str, Any]]) -> int:
        """缓存一页消息里**所有**人的文本发言，返回新增条数。"""
        group = str(group_id)
        now = self.clock()
        added = 0
        for message in messages:
            if not isinstance(message, Mapping):
                continue
            user_id = sender_id_of(message)
            text = message_text(message)
            if not user_id or not text:
                continue
            key = self._user_key(group, user_id)
            entry = self.entries.get(key)
            if entry is None:
                self.entries[key] = {"texts": [text], "timestamp": now}
                added += 1
                continue
            texts = entry.setdefault("texts", [])
            texts.append(text)
            entry["timestamp"] = now
            added += 1
        return added

    def advance_cursor(self, group_id: str, message_seq: Any) -> None:
        """推进群级游标。值非法时不动。"""
        try:
            value = int(message_seq)
        except (TypeError, ValueError):
            return
        if value <= 0:
            return
        self.cursors[str(group_id)] = value

    def invalidate_group(self, group_id: str) -> int:
        """清掉一个群的全部缓存与游标，返回清掉的用户数。"""
        prefix = f"{group_id}:"
        keys = [key for key in self.entries if key.startswith(prefix)]
        for key in keys:
            self.entries.pop(key, None)
        self.cursors.pop(str(group_id), None)
        return len(keys)

    def clear(self) -> None:
        self.entries.clear()
        self.cursors.clear()

    # -- 决策 -----------------------------------------------------------

    def plan_scan(self, *, group_id: str, user_id: str, max_rounds: int) -> dict[str, Any]:
        """算出「还要翻几页、从哪个 seq 开始」。

        `max_rounds` 是调用方愿意翻的页数上限。返回值里的 ``rounds`` 就是要翻
        的页数 —— 已经缓存够就返回 0（原插件的 `needed_rounds`）。
        """
        cached = self.get(group_id, user_id)
        if len(cached) >= self.max_msg_count:
            return {
                "rounds": 0,
                "start_seq": self.cursor(group_id),
                "cached": len(cached),
                "reason": "user_cache_sufficient",
            }
        fetchable = max(0, int(max_rounds)) * self.per_page
        group_cached = self.group_count(group_id)
        if group_cached >= fetchable:
            return {
                "rounds": 0,
                "start_seq": self.cursor(group_id),
                "cached": len(cached),
                "reason": "group_cache_sufficient",
            }
        deficit = fetchable - group_cached
        needed = (deficit + self.per_page - 1) // self.per_page
        return {
            "rounds": max(0, min(int(max_rounds), needed)),
            "start_seq": self.cursor(group_id),
            "cached": len(cached),
            "reason": "scan_needed",
        }

    # -- 序列化 ---------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {"version": 1, "entries": self.entries, "cursors": self.cursors}

    @classmethod
    def from_dict(cls, data: Any, **kwargs: Any) -> "MessageCache":
        cache = cls(**kwargs)
        if not isinstance(data, Mapping):
            return cache
        entries = data.get("entries")
        if isinstance(entries, Mapping):
            for key, entry in entries.items():
                if isinstance(entry, Mapping) and isinstance(entry.get("texts"), list):
                    cache.entries[str(key)] = {
                        "texts": [str(t) for t in entry["texts"]],
                        "timestamp": float(entry.get("timestamp") or 0),
                    }
        cursors = data.get("cursors")
        if isinstance(cursors, Mapping):
            for key, value in cursors.items():
                try:
                    cache.cursors[str(key)] = int(value)
                except (TypeError, ValueError):
                    continue
        return cache


# ---------------------------------------------------------------------------
# 画像存档（原插件 `db.py` 的 UserProfileDB）
# ---------------------------------------------------------------------------


class ProfileStore:
    """`portrayal.json` 的读写。坏数据按「没有」处理，不炸插件。"""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path else None
        self.profiles: dict[str, UserProfile] = {}
        if self.path is not None:
            self.load()

    def get(self, user_id: str) -> UserProfile | None:
        return self.profiles.get(str(user_id))

    def set(self, profile: UserProfile) -> UserProfile:
        self.profiles[str(profile.user_id)] = profile
        return profile

    def remove(self, user_id: str) -> bool:
        return self.profiles.pop(str(user_id), None) is not None

    def to_dict(self) -> dict[str, Any]:
        return {"version": 1, "profiles": {k: v.to_dict() for k, v in self.profiles.items()}}

    @classmethod
    def from_dict(cls, data: Any, path: Path | str | None = None) -> "ProfileStore":
        store = cls.__new__(cls)
        store.path = Path(path) if path else None
        store.profiles = {}
        if isinstance(data, Mapping):
            raw = data.get("profiles")
            if isinstance(raw, Mapping):
                for key, item in raw.items():
                    profile = UserProfile.from_dict(item)
                    if profile is not None:
                        store.profiles[str(key)] = profile
        return store

    def load(self) -> bool:
        if self.path is None:
            return False
        try:
            raw = self.path.read_bytes()
        except OSError:
            return False
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return False
        restored = ProfileStore.from_dict(data, self.path)
        self.profiles = restored.profiles
        return True

    def save(self) -> bool:
        if self.path is None:
            return False
        temporary = self.path.with_suffix(".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_bytes(
                json.dumps(self.to_dict(), ensure_ascii=False, indent=2).encode("utf-8")
            )
            temporary.replace(self.path)
            return True
        except OSError:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            return False


# ---------------------------------------------------------------------------
# prompt 组装与结果清洗
# ---------------------------------------------------------------------------


def build_persona_prompt(
    stats: MessageStats,
    *,
    profile: UserProfile | None = None,
    texts: Sequence[str] = (),
    kind: str = "portrait",
    max_samples: int = 40,
) -> dict[str, str]:
    """拼出画像/克隆人格的 prompt。

    Returns:
        ``{"system": ..., "user": ..., "kind": ...}``。
        ``system`` 是角色设定（含 ``{nickname}`` 替换后的模板），``user`` 是素材。
    """
    nickname = (profile.nickname if profile else "") or stats.nickname or stats.user_id
    template = DEFAULT_CLONE_PROMPT if kind == "clone" else DEFAULT_PORTRAIT_PROMPT

    samples = [str(t).strip() for t in texts if str(t).strip()][: max(1, int(max_samples))]
    numbered = "\n".join(f"{index}. {text}" for index, text in enumerate(samples, 1))

    basics = profile.to_text() if profile else f"QQ号：{stats.user_id}\n昵称：{nickname}"
    user = (
        f"以下是目标用户的基础资料：\n{basics}\n\n"
        f"以下是统计：\n{stats.render()}\n\n"
        f"以下是目标用户在群聊中的历史发言（按时间顺序）：\n"
        f"--- 聊天记录开始 ---\n{numbered or '（无）'}\n--- 聊天记录结束 ---\n\n"
        f"请基于以上内容{'生成可直接使用的人格设定' if kind == 'clone' else '写一份画像'}。"
    )
    return {"system": template.format(nickname=nickname), "user": user, "kind": kind}


def clean_model_output(text: str) -> str:
    """清掉模型常见的多余包装：``` 代码块、前后引号、开头的「好的，以下是」。"""
    body = str(text or "").strip()
    fence = re.match(r"^```[a-zA-Z]*\r?\n?(.*?)\r?\n?```$", body, re.DOTALL)
    if fence:
        body = fence.group(1).strip()
    body = re.sub(r"^(好的|以下是|这是)[^\n]{0,20}[:：]\s*", "", body).strip()
    if len(body) >= 2 and body[0] == body[-1] and body[0] in "\"'“”":
        body = body[1:-1].strip()
    return body


def is_protected(user_id: Any, protected: Sequence[Any]) -> bool:
    """保护名单判定（原插件 `is_protected_user`）。"""
    return str(user_id) in {str(item) for item in protected}


def parse_query_rounds(
    raw: Any, *, default: int = 3, maximum: int = 200
) -> int:
    """解析「查询轮数」。非法/越界回退默认值（原插件 `get_query_rounds`）。"""
    try:
        value = int(str(raw).strip()) if raw is not None and str(raw).strip() else None
    except (TypeError, ValueError):
        value = None
    if value is None or value <= 0 or value > maximum:
        return default
    return value


def render_profile(profile: UserProfile) -> str:
    """`/查看画像` 的文本。"""
    body = profile.to_text()
    lines = [f"【{profile.nickname or profile.user_id}】的画像"]
    if profile.portrait.strip():
        lines.append(profile.portrait.strip())
    if body:
        lines.append("")
        lines.append(body)
    if profile.clone_prompt.strip():
        lines.append("")
        lines.append("（已保存克隆人格，可用 /切换人格 启用）")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


def _load_config() -> dict[str, Any]:
    import tomllib

    path = Path(__file__).resolve().parent / "plugin.toml"
    try:
        raw = path.read_bytes()
    except OSError:
        return {}
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    table = data.get("config")
    return table if isinstance(table, dict) else {}


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="人物画像 / 克隆人格：发言统计 + prompt 组装（翻历史与调模型需平台能力）",
    capabilities=[plugin_api.CAP_TOOLS],
)
class PortrayalPlugin:
    """画像 / 克隆人格。"""

    def __init__(self) -> None:
        config = _load_config()
        self.default_rounds = int(config.get("default_query_rounds", 3) or 3)
        self.max_msg_count = int(config.get("max_msg_count", DEFAULT_MAX_MSG_COUNT) or DEFAULT_MAX_MSG_COUNT)
        self.cache_ttl = int(config.get("cache_ttl_min", 30) or 30) * 60
        self.protected = [str(x) for x in (config.get("protected_user_ids") or [])]
        self.inject_prompt = bool(config.get("inject_prompt", True))

        data_dir = str(config.get("data_dir") or "").strip()
        path = Path(data_dir).expanduser() / "portrayal.json" if data_dir else None
        self.store = ProfileStore(path)
        self.cache = MessageCache(
            ttl_seconds=self.cache_ttl, max_msg_count=self.max_msg_count
        )

    # -- 内部 -----------------------------------------------------------

    def _persist(self) -> bool:
        return self.store.save()

    def _blocked_by_protection(self, user_id: str) -> dict[str, Any] | None:
        if is_protected(user_id, self.protected):
            return {
                "ok": False,
                "error": "该用户在保护名单中，不允许查询",
                "user_id": str(user_id),
            }
        return None

    # -- 工具 -----------------------------------------------------------

    @tool(
        "portrait_analyze",
        "统计某个群友的发言（条数/字数/活跃时段/高频词/口头禅/表情）并拼好画像 prompt。"
        "用户说「看看 @某人 是个什么样的人 / 分析下这个人」时用。"
        "messages 是群历史消息（宿主没有翻历史的能力，必须由调用方给）。"
        "本工具**不调模型**：它返回 prompt，由内核去生成正文。",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "目标群友的账号 id"},
                "messages": {"type": "array", "description": "群历史消息列表（OneBot 形状）", "items": {}},
                "kind": {"type": "string", "description": "portrait（画像）或 clone（克隆人格）"},
                "nickname": {"type": "string", "description": "可选：昵称，拿不到资料时用"},
                "group_id": {"type": "string", "description": "可选：群号，用于缓存"},
                "rounds": {"type": "integer", "description": "查询轮数，缺省用配置值"},
            },
            "required": ["user_id", "messages"],
        },
    )
    async def portrait_analyze(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        user_id = str(args.get("user_id") or "").strip()
        if not user_id:
            return {"ok": False, "error": "user_id 不能为空"}
        blocked = self._blocked_by_protection(user_id)
        if blocked:
            return blocked

        messages = args.get("messages")
        if not isinstance(messages, (list, tuple)):
            return {
                "ok": False,
                "error": "messages 必须是消息列表：宿主没有翻群历史的能力（缺 qq.get_group_msg_history）",
                "missing": ["qq.get_group_msg_history"],
            }

        kind = "clone" if str(args.get("kind") or "").lower() == "clone" else "portrait"
        rounds = parse_query_rounds(args.get("rounds"), default=self.default_rounds)
        group_id = str(args.get("group_id") or "")

        if group_id:
            self.cache.collect(group_id, messages)
        else:
            # 没有群号也要能统计：临时构造，不写缓存。
            pass

        profile = self.store.get(user_id) or UserProfile(user_id=user_id)
        if args.get("nickname") and not profile.nickname:
            profile.nickname = str(args["nickname"])

        texts = [
            message_text(message)
            for message in messages
            if isinstance(message, Mapping)
            and sender_id_of(message) == user_id
            and message_text(message)
        ]
        stats = analyze_messages(
            messages, user_id=user_id, nickname=profile.nickname
        )
        if stats.count == 0:
            return {
                "ok": True,
                "empty": True,
                "stats": stats.to_dict(),
                "message": f"没有在这批消息里找到 {user_id} 的文本发言",
                "rounds": rounds,
            }

        prompt = build_persona_prompt(
            stats, profile=profile, texts=texts, kind=kind
        )
        return {
            "ok": True,
            "empty": False,
            "kind": kind,
            "rounds": rounds,
            "stats": stats.to_dict(),
            "stats_text": stats.render(),
            "prompt": prompt,
            "samples": len(texts),
            "note": (
                "prompt 已拼好但**没有调用模型**：宿主没有「插件主动调 LLM」的能力。"
                "把 prompt.system / prompt.user 交给内核去生成正文，再回传 portrait_save。"
            ),
            "missing": ["llm.generate", "qq.get_group_msg_history"],
        }

    @tool(
        "portrait_save",
        "把模型生成的画像/人格正文存起来。传 kind=clone 时会同时存成克隆人格。",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "string"},
                "content": {"type": "string", "description": "模型生成的正文"},
                "kind": {"type": "string", "description": "portrait 或 clone"},
                "nickname": {"type": "string"},
            },
            "required": ["user_id", "content"],
        },
    )
    async def portrait_save(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        user_id = str(args.get("user_id") or "").strip()
        content = clean_model_output(str(args.get("content") or ""))
        if not user_id:
            return {"ok": False, "error": "user_id 不能为空"}
        if not content:
            return {"ok": False, "error": "content 不能为空"}
        blocked = self._blocked_by_protection(user_id)
        if blocked:
            return blocked

        profile = self.store.get(user_id) or UserProfile(user_id=user_id)
        if args.get("nickname"):
            profile.nickname = str(args["nickname"])
        kind = "clone" if str(args.get("kind") or "").lower() == "clone" else "portrait"
        if kind == "clone":
            profile.clone_prompt = content
        profile.portrait = content
        profile.timestamp = int(time.time())
        self.store.set(profile)
        self._persist()
        return {
            "ok": True,
            "kind": kind,
            "persona_id": profile.persona_id,
            "saved": True,
            "chars": len(content),
        }

    @tool(
        "portrait_view",
        "查看已保存的画像。用户说「看看 @某人 的画像」时用。",
        {
            "type": "object",
            "properties": {"user_id": {"type": "string"}},
            "required": ["user_id"],
        },
    )
    async def portrait_view(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        user_id = str(args.get("user_id") or "").strip()
        if not user_id:
            return {"ok": False, "error": "user_id 不能为空"}
        blocked = self._blocked_by_protection(user_id)
        if blocked:
            return blocked
        profile = self.store.get(user_id)
        if profile is None:
            return {"ok": False, "error": "本地暂无该用户画像记录"}
        return {
            "ok": True,
            "text": render_profile(profile),
            "profile": profile.to_dict(),
        }

    @tool(
        "portrait_fetch_info",
        "查一个群友的资料（昵称/备注/性别/签名等），用于补全画像卡片。",
        {
            "type": "object",
            "properties": {"user_id": {"type": "string"}},
            "required": ["user_id"],
        },
    )
    async def portrait_fetch_info(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        user_id = str(args.get("user_id") or "").strip()
        if not user_id:
            return {"ok": False, "error": "user_id 不能为空"}
        blocked = self._blocked_by_protection(user_id)
        if blocked:
            return blocked
        try:
            data = await platform_api.call(
                "qq.get_stranger_info", plugin_id=PLUGIN_ID, user_id=user_id
            )
        except platform_api.PlatformCapabilityMissing:
            profile = self.store.get(user_id)
            return {
                "ok": False,
                "error": "宿主没有 qq.get_stranger_info：拿不到群友资料",
                "cached": profile.to_dict() if profile else None,
                "missing": ["qq.get_stranger_info"],
            }
        profile = UserProfile.from_qq_data(user_id, data if isinstance(data, Mapping) else {})
        old = self.store.get(user_id)
        if old is not None:
            # 保留已有的画像与人格（原插件也是这么合）
            profile.portrait = old.portrait
            profile.clone_prompt = old.clone_prompt
            profile.timestamp = old.timestamp
        self.store.set(profile)
        self._persist()
        return {"ok": True, "profile": profile.to_dict(), "text": profile.to_text()}

    @tool(
        "portrait_switch_persona",
        "把某个群友的克隆人格准备成「切换到该人格」的执行计划："
        "要设的 persona_id、system prompt、要同步的昵称与头像 URL。"
        "宿主没有「按会话设置人格」的动作，所以只出计划不执行。",
        {
            "type": "object",
            "properties": {"user_id": {"type": "string"}},
            "required": ["user_id"],
        },
    )
    async def portrait_switch_persona(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        user_id = str(args.get("user_id") or "").strip()
        if not user_id:
            return {"ok": False, "error": "user_id 不能为空"}
        blocked = self._blocked_by_protection(user_id)
        if blocked:
            return blocked
        profile = self.store.get(user_id)
        if profile is None or not profile.clone_prompt.strip():
            return {
                "ok": False,
                "error": "该群友暂无可用的克隆人格，请先执行「克隆人格」",
            }
        return {
            "ok": True,
            "executed": False,
            "persona_id": profile.persona_id,
            "system_prompt": profile.clone_prompt,
            "nickname": profile.nickname or profile.user_id,
            "avatar_url": f"https://q4.qlogo.cn/headimg_dl?dst_uin={profile.user_id}&spec=640",
            "missing": ["host.set_session_persona"],
            "note": (
                "计划已给出：用 host.set_session_persona 把 system_prompt 装进当前会话，"
                "再用 qq.set_qq_profile / qq.set_qq_avatar 同步 bot 资料。"
                "宿主目前没有前者，所以没有执行。"
            ),
        }

    @tool(
        "portrait_inject",
        "按当前说话人取出画像注入块（给 on_llm_request 用）。用户问「你还记得我是谁吗」时也可调。",
        {
            "type": "object",
            "properties": {"user_id": {"type": "string"}},
            "required": ["user_id"],
        },
    )
    async def portrait_inject(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        if not self.inject_prompt:
            return {"ok": True, "inject": "", "reason": "配置关闭了画像注入"}
        user_id = str(args.get("user_id") or "").strip()
        if not user_id:
            return {"ok": True, "inject": "", "reason": "没有 user_id"}
        profile = self.store.get(user_id)
        if profile is None or not profile.to_text():
            return {"ok": True, "inject": "", "reason": "该用户没有画像记录"}
        blocked = self._blocked_by_protection(user_id)
        if blocked:
            return {"ok": True, "inject": "", "reason": "该用户在保护名单中"}
        return {
            "ok": True,
            "inject": f"\n\n### 当前对话用户的背景信息\n{profile.to_text()}\n\n",
            "user_id": user_id,
        }

    @tool(
        "portrait_cache_plan",
        "查某个群某人的缓存情况与「还要翻几页历史」。宿主没有翻历史能力，"
        "这个工具只回答「现在缓存够不够」。",
        {
            "type": "object",
            "properties": {
                "group_id": {"type": "string"},
                "user_id": {"type": "string"},
                "rounds": {"type": "integer"},
            },
            "required": ["group_id", "user_id"],
        },
    )
    async def portrait_cache_plan(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        group_id = str(args.get("group_id") or "").strip()
        user_id = str(args.get("user_id") or "").strip()
        if not group_id or not user_id:
            return {"ok": False, "error": "group_id 与 user_id 都不能为空"}
        rounds = parse_query_rounds(args.get("rounds"), default=self.default_rounds)
        plan = self.cache.plan_scan(group_id=group_id, user_id=user_id, max_rounds=rounds)
        plan["ok"] = True
        plan["cached_texts"] = self.cache.get(group_id, user_id)[:5]
        if plan["rounds"]:
            plan["missing"] = ["qq.get_group_msg_history"]
        return plan

    @tool(
        "portrait_capabilities",
        "查画像插件需要哪些平台能力、当前缺哪些。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def portrait_capabilities(self, args: Mapping[str, Any] | None = None):
        available = [a for a in REQUIRED_ACTIONS if platform_api.supports(a)]
        return {
            "ok": True,
            "required": list(REQUIRED_ACTIONS),
            "available": available,
            "missing": [a for a in REQUIRED_ACTIONS if a not in available],
            "unimplemented_actions": list(MISSING_ACTIONS),
            "profiles": len(self.store.profiles),
            "cached_users": len(self.cache.entries),
            "note": (
                "统计与 prompt 组装是完整的；缺的是「翻群历史」「主动调模型」"
                "「按会话设人格」三件事。"
            ),
        }
