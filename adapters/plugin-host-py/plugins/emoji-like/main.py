"""按情绪自动贴表情（移植自 `astrbot_plugin_emoji_like` v1.0.0）。

# 原插件解决什么问题

群里收到消息时，按情绪给那条消息贴一个 QQ 表情（或跟随群友已经贴的表情）。
情绪靠一次 LLM 调用判断（返回 JSON `{"emotion": "开心"}`），然后从
「情绪 → 表情 id 列表」的映射里随机挑。另有「思考中/用工具/完成/出错」四个
状态各贴一个表情，以及 Telegram 分支（QQ 表情 id 在 TG 没有对应，改贴原生
emoji reaction）。

# AstrBot 的什么机制迫使它那样实现

1. **情绪只能问模型。** `EmotionJudger.judge_emotion()` 拼一段要求「严格 JSON
   输出」的 prompt，解析完写进 `event.extra["emotion"]` 缓存 —— 一条消息里
   多个环节都要情绪时只调一次。
2. **表情 id 是 QQ 的私有编号（1–434）。** `emoji_pool = range(1, 434)`，
   情绪映射是配置里的 `"开心：1 2 3"` 字符串。TG 只能用 emoji reaction，
   所以 `TG_EMOTION_EMOJI` 那张表存在。
3. **`set_msg_emoji_like` 是 OneBot 扩展 action**，一次只能贴一个，
   所以要循环 + `asyncio.sleep(emoji_interval)` 防限流。
4. **跟随别人的表情要看原始 notice 事件。** `raw_message.post_type == "notice"`
   + `notice_type == "group_msg_emoji_like"` + `is_add != False`，
   还要排掉自己（否则自己贴完又触发自己）。

# Jarvis 里换成什么

- **情绪判定与表情选择是纯逻辑，完整实现**：
  - `build_emotion_prompt()` —— 拼 prompt（限定标签 / 不限两种）；
  - `parse_emotion_json()` —— 解析模型输出，清 ``` 围栏，校验字段；
  - `parse_emotion_mapping()` —— 解析 `"开心：1 2 3"` 列表；
  - `pick_emoji_ids()` —— 按情绪挑 id、去重、补足、上限；
  - `EMOTION_TO_TG_EMOJI` —— TG 映射表；
  - `decide_should_like()` —— 概率判定（可注入 rng）；
  - `should_follow_reaction()` —— 跟随判定（notice 形状 + 自己排掉 + 去重窗口）。
- **真正贴表情走 `platform_api`**：`telegram.set_message_reaction` 有；
  QQ 的 `qq.set_msg_emoji_like` **宿主没有**，记在缺口里。
- **概率全部可注入**：`random.Random` 传进去，测试不用靠运气。

# 状态

**partial**

| 需要的能力 | 现状 |
|---|---|
| `telegram.set_message_reaction` | ✅ 在 CATALOG 里 |
| `qq.set_msg_emoji_like` | ❌ 缺 → QQ 侧贴不出去，返回 `unsupported` |
| LLM 判情绪 | ❌ 宿主没有「插件主动调模型」→ 由调用方传 `text`/`emotion` |

**情绪判定规则化**：宿主没有模型可调，所以除了 `parse_emotion_json`（吃模型
输出）之外，还提供 `guess_emotion_by_keywords()` —— 一套**纯关键词规则**。
这不是「假装 AI」，而是明确的一层降级：有模型输出就用模型输出，
没有就按关键词猜，两条路都返回确定的标签与来源。
"""

from __future__ import annotations

import json
import random
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

import platform_api
import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "emoji-like"
VERSION = "1.0.0"

REQUIRED_ACTIONS: tuple[str, ...] = (
    "session.context",
    "telegram.set_message_reaction",
)

MISSING_ACTIONS: tuple[str, ...] = (
    "qq.set_msg_emoji_like",   # OneBot 扩展：给消息贴 QQ 表情
    "llm.generate",            # 插件主动调模型判情绪
)

# ---------------------------------------------------------------------------
# 情绪 → TG emoji 映射（原插件 `TG_EMOTION_EMOJI`）
# ---------------------------------------------------------------------------

EMOTION_TO_TG_EMOJI: dict[str, str] = {
    "开心": "😄",
    "得意": "😎",
    "害羞": "😳",
    "难过": "😢",
    "纠结": "😖",
    "生气": "😠",
    "惊讶": "😲",
    "疑惑": "🤔",
    "恳求": "🥺",
    "可怕": "😱",
    "尴尬": "😅",
    "无语": "😑",
    "恶心": "🤢",
    "无聊": "😪",
}

#: QQ 表情 id 的取值范围（原插件 `min_emoji_id` / `max_emoji_id`）。
MIN_EMOJI_ID = 1
MAX_EMOJI_ID = 434
#: 单条消息最多贴几个表情。
MAX_EMOJI_COUNT = 20
#: 贴下一个表情前的间隔（秒），防限流。
DEFAULT_INTERVAL = 0.5

#: 默认情绪映射（原插件 `_conf_schema.json` 的默认值）。
DEFAULT_EMOTION_MAPPING: tuple[str, ...] = (
    "开心：1 2 3 4",
    "得意：5 6",
    "害羞：7 8",
    "难过：9 10",
    "纠结：11 12",
    "生气：13 14",
    "惊讶：15 16",
    "疑惑：17 18",
    "恳求：19 20",
    "可怕：21 22",
    "尴尬：23 24",
    "无语：25 26",
    "恶心：27 28",
    "无聊：29 30",
)

#: 关键词规则表：情绪 → 命中词。**顺序有意义**：先匹配情绪更强烈的。
KEYWORD_EMOTIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("生气", ("滚", "闭嘴", "烦死", "气死", "妈的", "傻逼", "去死", "讨厌你")),
    ("难过", ("难过", "想哭", "好惨", "伤心", "崩溃", "抑郁", "失落", "心疼")),
    ("开心", ("哈哈", "开心", "好耶", "笑死", "太好了", "好棒", "爽", "233", "嘿嘿")),
    ("惊讶", ("卧槽", "天啊", "居然", "竟然", "真的假的", "不会吧", "震惊")),
    ("疑惑", ("为什么", "为啥", "什么意思", "怎么回", "？?", "吗", "么")),
    ("尴尬", ("尴尬", "社死", "无语了", "救命")),
    ("得意", ("我赢", "简单", "就这", "小意思", "轻松")),
    ("恳求", ("求求", "拜托", "帮我", "好不好", "跪了")),
    ("害羞", ("害羞", "不好意思", "脸红", "别说了")),
    ("害怕", ("害怕", "吓死", "恐怖", "不敢")),
)

#: 情绪别名归一（模型可能返回近义词）。
EMOTION_ALIASES: dict[str, str] = {
    "高兴": "开心",
    "快乐": "开心",
    "愤怒": "生气",
    "恼火": "生气",
    "悲伤": "难过",
    "伤心": "难过",
    "吃惊": "惊讶",
    "困惑": "疑惑",
    "迷惑": "疑惑",
    "恐惧": "害怕",
    "可怕": "害怕",
    "无奈": "无语",
    "厌烦": "无聊",
}

#: 情绪标签的默认全集（用于「不限制标签」时的校验）。
KNOWN_EMOTIONS: tuple[str, ...] = tuple(EMOTION_TO_TG_EMOJI)


# ---------------------------------------------------------------------------
# prompt 与解析（原插件 `EmotionJudger`）
# ---------------------------------------------------------------------------


def normalize_emotion(raw: Any) -> str:
    """把模型返回的情绪归一成一个已知标签。认不出来就返回原字符串（去空白）。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    if text in EMOTION_TO_TG_EMOJI:
        return text
    if text in EMOTION_ALIASES:
        return EMOTION_ALIASES[text]
    for label in EMOTION_TO_TG_EMOJI:
        if label in text:
            return label
    return text


def build_emotion_prompt(text: str, labels: Sequence[str] | None = None) -> dict[str, str]:
    """拼判情绪的 prompt。

    ``labels`` 非空时限定选项；为空时不限制，让模型自己概括。
    """
    if labels:
        allowed = [str(item) for item in labels]
        hint = f"只能从以下情感标签中选择一个：{allowed}\n"
    else:
        hint = (
            "不限制情感标签，请自行判断文本的主要情感。\n"
            "情感应为简短、常见、可概括的情感词\n"
        )
    system = (
        "你是一个情感分析专家。\n"
        f"{hint}"
        "请严格按照 JSON 格式输出，不要包含任何多余内容。\n"
        '输出示例：{"emotion": "开心"}'
    )
    return {"system": system, "user": f"文本内容：{text}"}


_JSON_FENCE_RE = re.compile(r"^```(?:\w*)\r?\n?(.*?)\r?\n?```$", re.DOTALL)


def parse_emotion_json(raw: str) -> str:
    """解析模型返回的 ``{"emotion": "..."}``。

    Raises:
        ValueError: 不是 JSON、或缺 ``emotion`` 字段、或字段不是字符串。

    会先剥 ``` 围栏（模型很爱加），再 `json.loads`。**不 try 掉错误** ——
    判不出来就该让上层知道，而不是静默贴错表情。
    """
    text = str(raw or "").strip()
    match = _JSON_FENCE_RE.match(text)
    if match:
        text = match.group(1).strip()
    try:
        data = json.loads(text)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"LLM 返回非 JSON: {text}") from exc
    if not isinstance(data, Mapping):
        raise ValueError(f"LLM 返回不是对象: {text}")
    emotion = data.get("emotion")
    if not emotion or not isinstance(emotion, str):
        raise ValueError(f"LLM JSON 缺少或非法 emotion 字段: {data}")
    return normalize_emotion(emotion)


def guess_emotion_by_keywords(text: str) -> tuple[str, str]:
    """按关键词猜情绪。

    Returns:
        ``(情绪标签, 命中的词)``；没命中返回 ``("", "")``。

    这是**明确的降级路径**，不是假装 AI：宿主没有「插件主动调模型」的能力，
    所以有模型输出走 `parse_emotion_json`，没有就用这张表。
    """
    body = str(text or "")
    if not body:
        return "", ""
    for emotion, words in KEYWORD_EMOTIONS:
        for word in words:
            if word and word in body:
                return emotion, word
    return "", ""


# ---------------------------------------------------------------------------
# 表情映射与挑选（原插件 `PluginConfig.parse_mapping_list` / `get_emoji_ids`）
# ---------------------------------------------------------------------------

_MAPPING_RE = re.compile(r"^([^：:]+)[：:](.*)$")


def parse_emotion_mapping(raw: Any) -> dict[str, list[int]]:
    """解析 ``["开心：1 2 3", "愤怒：4 5"]`` → ``{"开心": [1,2,3], ...}``。

    中文冒号与英文冒号都认；坏项跳过（原实现 `logger.warning` 后 continue）。
    值里的非数字被忽略；超出 `MIN_EMOJI_ID..MAX_EMOJI_ID` 的 id 被剔掉 ——
    贴一个不存在的表情 id 会让整个动作失败。
    """
    items: list[str] = []
    if isinstance(raw, str):
        items = [line for line in raw.splitlines() if line.strip()]
    elif isinstance(raw, (list, tuple)):
        items = [str(item) for item in raw]
    else:
        return {}

    result: dict[str, list[int]] = {}
    for item in items:
        match = _MAPPING_RE.match(str(item).strip())
        if not match:
            continue
        emotion = match.group(1).strip()
        if not emotion:
            continue
        ids: list[int] = []
        for token in match.group(2).split():
            try:
                value = int(token)
            except (TypeError, ValueError):
                continue
            if MIN_EMOJI_ID <= value <= MAX_EMOJI_ID and value not in ids:
                ids.append(value)
        if ids:
            result[emotion] = ids
    return result


def emoji_pool() -> list[int]:
    """全部可用表情 id（``MIN_EMOJI_ID .. MAX_EMOJI_ID-1``，与原实现同）。"""
    return list(range(MIN_EMOJI_ID, MAX_EMOJI_ID))


def pick_emoji_ids(
    emotion: str | None,
    need_count: int,
    *,
    mapping: Mapping[str, Sequence[int]] | None = None,
    rng: random.Random | None = None,
) -> list[int]:
    """按情绪挑 ``need_count`` 个表情 id。

    行为与原实现一致：

    - 情绪命中映射 → 从该情绪的 id 里**不放回抽样**，不够就用全局池补足；
    - 情绪没命中/为空 → 从全局池抽样；
    - 数量夹在 ``1..MAX_EMOJI_COUNT``；
    - 结果去重。

    ``rng`` 可注入，测试不用靠运气。
    """
    generator = rng or random.Random()
    count = max(0, min(MAX_EMOJI_COUNT, int(need_count)))
    if count == 0:
        return []

    table = dict(mapping) if mapping is not None else parse_emotion_mapping(list(DEFAULT_EMOTION_MAPPING))
    pool = emoji_pool()

    label = normalize_emotion(emotion)
    chosen: list[int] = []
    if label:
        bucket = list(table.get(label, ()))
        if bucket:
            take = min(count, len(bucket))
            chosen = generator.sample(bucket, k=take) if take else []
            while len(chosen) < count and pool:
                candidate = generator.choice(pool)
                if candidate not in chosen:
                    chosen.append(candidate)
            return chosen[:count]

    if not pool:
        return []
    take = min(count, len(pool))
    return generator.sample(pool, k=take)


def emotion_to_tg_emoji(emotion: Any) -> str:
    """情绪 → TG 原生 emoji。认不出来返回空串（不贴）。"""
    return EMOTION_TO_TG_EMOJI.get(normalize_emotion(emotion), "")


# ---------------------------------------------------------------------------
# 概率判定（原插件 `random.random() < cfg.xxx_prop`）
# ---------------------------------------------------------------------------


def decide_should_like(prob: float, *, rng: random.Random | None = None) -> bool:
    """按概率决定做不做。``prob`` 会被夹到 ``[0, 1]``。"""
    try:
        value = float(prob)
    except (TypeError, ValueError):
        return False
    if value <= 0:
        return False
    if value >= 1:
        return True
    generator = rng or random.Random()
    return generator.random() < value


def should_follow_reaction(
    raw: Mapping[str, Any] | None,
    *,
    self_id: str = "",
    prob: float = 0.3,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """判断要不要跟随一条「群友贴表情」的 notice。

    Returns:
        ``{"follow": bool, "message_id": str, "emoji_ids": list[int], "reason": str}``。

    五道闸（与原实现逐条对应）：

    1. `post_type == "notice"`；
    2. `notice_type in {"group_msg_emoji_like", "reaction"}`；
    3. `is_add != False`（只跟随添加，不跟随取消）；
    4. 不是自己贴的（防自触发循环）；
    5. 概率通过。

    另外把 ``likes`` 里的 `emoji_id` 抠出来，非数字的跳过。
    """
    payload = raw if isinstance(raw, Mapping) else {}
    if payload.get("post_type") != "notice":
        return {"follow": False, "message_id": "", "emoji_ids": [], "reason": "not_notice"}
    if str(payload.get("notice_type") or "") not in ("group_msg_emoji_like", "reaction"):
        return {"follow": False, "message_id": "", "emoji_ids": [], "reason": "not_emoji_like"}
    if payload.get("is_add") is False:
        return {"follow": False, "message_id": "", "emoji_ids": [], "reason": "removal"}

    reactor = str(payload.get("user_id") or "")
    target_self = str(self_id or payload.get("self_id") or "")
    if target_self and reactor and reactor == target_self:
        return {"follow": False, "message_id": "", "emoji_ids": [], "reason": "self_reacted"}

    message_id = payload.get("message_id")
    if not message_id:
        return {"follow": False, "message_id": "", "emoji_ids": [], "reason": "no_message_id"}

    emoji_ids: list[int] = []
    for item in payload.get("likes") or []:
        if isinstance(item, Mapping):
            candidate = item.get("emoji_id")
        else:
            candidate = item
        try:
            value = int(candidate)
        except (TypeError, ValueError):
            continue
        if MIN_EMOJI_ID <= value <= MAX_EMOJI_ID and value not in emoji_ids:
            emoji_ids.append(value)
    if not emoji_ids:
        return {"follow": False, "message_id": str(message_id), "emoji_ids": [], "reason": "no_valid_emoji"}

    if not decide_should_like(prob, rng=rng):
        return {"follow": False, "message_id": str(message_id), "emoji_ids": emoji_ids, "reason": "probability"}

    return {
        "follow": True,
        "message_id": str(message_id),
        "emoji_ids": emoji_ids,
        "reason": "followed",
    }


@dataclass
class DedupeWindow:
    """同一 (message_id, emoji_id) 的去重窗口。

    原插件用 `_followed_reactions` dict + 10 秒 TTL + 超过 500 条时清理。
    这里做成对象，时钟可注入。
    """

    ttl: float = 10.0
    capacity: int = 500
    clock: Callable[[], float] = field(default=time.time)
    seen: dict[tuple[str, str], float] = field(default_factory=dict)

    def is_recent(self, message_id: str, emoji_id: Any) -> bool:
        """窗口内见过就返回 ``True`` 并**刷新**时间；否则记一笔返回 ``False``。"""
        now = self.clock()
        key = (str(message_id), str(emoji_id))
        last = self.seen.get(key, 0.0)
        if now - last < self.ttl:
            return True
        self.seen[key] = now
        if len(self.seen) > self.capacity:
            self.seen = {
                item: stamp for item, stamp in self.seen.items() if now - stamp < self.ttl
            }
        return False

    def filter_new(self, message_id: str, emoji_ids: Iterable[Any]) -> list[int]:
        """过滤掉窗口内已经跟随过的 id。"""
        out: list[int] = []
        for value in emoji_ids:
            try:
                emoji_id = int(value)
            except (TypeError, ValueError):
                continue
            if not self.is_recent(message_id, emoji_id):
                out.append(emoji_id)
        return out

    def clear(self) -> None:
        self.seen.clear()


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


def _as_int_list(value: Any) -> list[int]:
    """把 int / list / str 归一成 int 列表（原插件 `_as_int_list`）。"""
    if value is None:
        return []
    items = value if isinstance(value, (list, tuple)) else [value]
    out: list[int] = []
    for item in items:
        try:
            out.append(int(item))
        except (TypeError, ValueError):
            continue
    return out


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="按情绪自动贴表情：情绪判定 + 表情挑选（QQ 贴表情需平台能力）",
    capabilities=[plugin_api.CAP_TOOLS],
)
class EmojiLikePlugin:
    """贴表情。"""

    def __init__(self) -> None:
        config = _load_config()
        self.mapping = parse_emotion_mapping(
            config.get("emotions_mapping_list") or list(DEFAULT_EMOTION_MAPPING)
        )
        self.labels = list(self.mapping) or list(KNOWN_EMOTIONS)
        self.interval = float(config.get("emoji_interval", DEFAULT_INTERVAL) or 0)
        self.like_prob = float(config.get("emoji_like_prob", 0.3) or 0)
        self.follow_prob = float(config.get("emoji_follow_prob", 0.5) or 0)
        self.reaction_follow_enabled = bool(config.get("reaction_follow_enabled", True))
        self.reaction_follow_prob = float(config.get("reaction_follow_prob", 0.3) or 0)
        self.reaction_dedupe_seconds = float(
            config.get("reaction_follow_dedupe_seconds", 10.0) or 10.0
        )
        self.thinking_enabled = bool(config.get("thinking_enabled", True))
        self.thinking_emoji_ids = _as_int_list(config.get("thinking_emoji_ids") or [66])
        self.done_emoji_ids = _as_int_list(config.get("done_emoji_ids") or [74])
        self.error_emoji_ids = _as_int_list(config.get("error_emoji_ids") or [264])
        self.using_tool_emoji_ids = _as_int_list(config.get("using_tool_emoji_ids") or [270])
        self.dedupe = DedupeWindow(ttl=self.reaction_dedupe_seconds)

    # -- 内部 -----------------------------------------------------------

    def _emotion_for(self, text: str, emotion: str = "") -> dict[str, Any]:
        """定情绪：优先用调用方给的（模型输出），否则关键词规则。"""
        if emotion:
            return {"emotion": normalize_emotion(emotion), "source": "provided", "matched": ""}
        guessed, matched = guess_emotion_by_keywords(text)
        return {
            "emotion": guessed,
            "source": "keywords" if guessed else "none",
            "matched": matched,
        }

    async def _apply(
        self,
        *,
        platform: str,
        chat_id: str,
        message_id: str,
        emoji_ids: Sequence[int],
        emotion: str = "",
    ) -> dict[str, Any]:
        """真的贴。TG 走原生 reaction，其它平台需要 `qq.set_msg_emoji_like`。"""
        name = str(platform or "").lower()

        # Telegram 分支必须先判：它不用 emoji_ids（QQ 编号在 TG 不存在），
        # 只看情绪。先判 emoji_ids 非空会把 TG 这条恒空的路直接挡死。
        if name == "telegram":
            emoji = emotion_to_tg_emoji(emotion)
            if not emoji:
                return {
                    "applied": False,
                    "reason": f"情绪「{emotion or '空'}」在 Telegram 没有对应 emoji",
                    "sent": [],
                }
            await platform_api.call(
                "telegram.set_message_reaction",
                plugin_id=PLUGIN_ID,
                chat_id=chat_id,
                message_id=message_id,
                emoji=emoji,
            )
            return {"applied": True, "sent": [emoji], "channel": "reaction"}

        if not emoji_ids:
            return {"applied": False, "reason": "没有可贴的表情", "sent": []}

        if not platform_api.supports("qq.set_msg_emoji_like"):
            return {
                "applied": False,
                "reason": "宿主没有 qq.set_msg_emoji_like：QQ 侧贴不出表情",
                "sent": [],
                "unsupported": ["qq.set_msg_emoji_like"],
            }

        sent: list[int] = []
        for emoji_id in emoji_ids:
            await platform_api.call(
                "qq.set_msg_emoji_like",
                plugin_id=PLUGIN_ID,
                message_id=message_id,
                emoji_id=emoji_id,
                set=True,
            )
            sent.append(emoji_id)
        return {"applied": True, "sent": sent, "channel": "emoji"}

    # -- 工具 -----------------------------------------------------------

    @tool(
        "emoji_emotion_prompt",
        "拼一个「判断情绪」的 prompt（不调模型）。宿主没有主动调模型的能力，"
        "所以本工具返回 prompt，由内核去生成 JSON，再用 emoji_apply 回传情绪。",
        {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要分析的文本"},
                "labels": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选：限定情绪标签；留空则不限",
                },
            },
            "required": ["text"],
        },
    )
    async def emoji_emotion_prompt(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        text = str(args.get("text") or "")
        if not text.strip():
            return {"ok": False, "error": "text 不能为空"}
        labels = args.get("labels")
        prompt = build_emotion_prompt(
            text, labels if isinstance(labels, list) and labels else self.labels
        )
        return {
            "ok": True,
            "prompt": prompt,
            "labels": self.labels,
            "note": "把 prompt 交给内核生成 JSON，再用 emoji_parse_emotion 解析。",
            "missing": ["llm.generate"],
        }

    @tool(
        "emoji_parse_emotion",
        "解析模型返回的 {\"emotion\": \"开心\"}。不是 JSON 就报错，不猜。",
        {
            "type": "object",
            "properties": {"raw": {"type": "string", "description": "模型原文"}},
            "required": ["raw"],
        },
    )
    async def emoji_parse_emotion(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        try:
            emotion = parse_emotion_json(str(args.get("raw") or ""))
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "emotion": emotion, "in_labels": emotion in self.labels}

    @tool(
        "emoji_guess_emotion",
        "按关键词猜情绪（不需要模型）。返回命中的情绪与关键词；没命中返回空情绪。"
        "这是明确的降级路径，不是 AI。",
        {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    )
    async def emoji_guess_emotion(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        emotion, matched = guess_emotion_by_keywords(str(args.get("text") or ""))
        return {
            "ok": True,
            "emotion": emotion,
            "matched": matched,
            "source": "keywords" if emotion else "none",
        }

    @tool(
        "emoji_pick",
        "按情绪挑表情 id（不发送）。给 need_count 个，情绪没命中就从全局池抽。",
        {
            "type": "object",
            "properties": {
                "emotion": {"type": "string", "description": "情绪标签"},
                "need_count": {"type": "integer", "description": "要几个，上限 20"},
                "seed": {"type": "integer", "description": "可选：固定随机种子，结果可复现"},
            },
            "required": ["emotion"],
        },
    )
    async def emoji_pick(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        need = args.get("need_count", 1)
        try:
            count = int(need)
        except (TypeError, ValueError):
            count = 1
        seed = args.get("seed")
        rng = random.Random(int(seed)) if seed is not None else None
        picked = pick_emoji_ids(
            str(args.get("emotion") or ""), count, mapping=self.mapping, rng=rng
        )
        return {
            "ok": True,
            "emotion": normalize_emotion(args.get("emotion")),
            "emoji_ids": picked,
            "count": len(picked),
            "tg_emoji": emotion_to_tg_emoji(args.get("emotion")),
        }

    @tool(
        "emoji_apply",
        "给一条消息贴表情。情绪优先用调用方给的（模型输出），否则按关键词猜。"
        "Telegram 走原生 reaction；QQ 需要 qq.set_msg_emoji_like（宿主可能没有）。",
        {
            "type": "object",
            "properties": {
                "message_id": {"type": "string", "description": "目标消息 id"},
                "text": {"type": "string", "description": "消息文本（判情绪用）"},
                "emotion": {"type": "string", "description": "可选：已知情绪，跳过判断"},
                "count": {"type": "integer", "description": "贴几个，默认 1"},
                "chat_id": {"type": "string", "description": "会话 id（TG reaction 需要）"},
                "platform": {"type": "string", "description": "平台名，缺省取会话上下文"},
            },
            "required": ["message_id"],
        },
    )
    async def emoji_apply(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        message_id = str(args.get("message_id") or "").strip()
        if not message_id:
            return {"ok": False, "error": "message_id 不能为空"}

        context: Mapping[str, Any] = {}
        try:
            context = await platform_api.call("session.context", plugin_id=PLUGIN_ID) or {}
        except platform_api.PlatformCapabilityMissing:
            context = {}
        ctx = context if isinstance(context, Mapping) else {}
        platform = str(args.get("platform") or ctx.get("platform") or "")
        chat_id = str(args.get("chat_id") or ctx.get("chat_id") or ctx.get("group_id") or "")

        decision = self._emotion_for(str(args.get("text") or ""), str(args.get("emotion") or ""))
        try:
            count = int(args.get("count", 1) or 1)
        except (TypeError, ValueError):
            count = 1
        emoji_ids = pick_emoji_ids(
            decision["emotion"], count, mapping=self.mapping
        ) if str(platform).lower() != "telegram" else []

        outcome = await self._apply(
            platform=platform,
            chat_id=chat_id,
            message_id=message_id,
            emoji_ids=emoji_ids,
            emotion=decision["emotion"],
        )
        return {
            "ok": outcome["applied"],
            "emotion": decision["emotion"],
            "source": decision["source"],
            "matched": decision["matched"],
            "emoji_ids": emoji_ids,
            **outcome,
        }

    @tool(
        "emoji_follow_reaction",
        "判断要不要跟随一条「群友贴表情」的 notice，并给出要贴的 id。"
        "只判断，不发送 —— 确认后再调 emoji_apply。",
        {
            "type": "object",
            "properties": {
                "raw": {"type": "object", "description": "原始 notice（raw_message）"},
                "self_id": {"type": "string", "description": "机器人自己的 id"},
                "prob": {"type": "number", "description": "跟随概率，缺省用配置值"},
                "seed": {"type": "integer"},
            },
            "required": ["raw"],
        },
    )
    async def emoji_follow_reaction(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        raw = args.get("raw")
        if not isinstance(raw, Mapping):
            return {"ok": False, "error": "raw 必须是 notice 对象"}
        if not self.reaction_follow_enabled:
            return {"ok": True, "follow": False, "reason": "reaction_follow_disabled"}
        prob = args.get("prob")
        try:
            probability = float(prob) if prob is not None else self.reaction_follow_prob
        except (TypeError, ValueError):
            probability = self.reaction_follow_prob
        seed = args.get("seed")
        rng = random.Random(int(seed)) if seed is not None else None

        decision = should_follow_reaction(
            raw, self_id=str(args.get("self_id") or ""), prob=probability, rng=rng
        )
        if decision["follow"]:
            fresh = self.dedupe.filter_new(decision["message_id"], decision["emoji_ids"])
            if not fresh:
                return {
                    "ok": True,
                    "follow": False,
                    "reason": "deduped",
                    "message_id": decision["message_id"],
                    "emoji_ids": [],
                }
            decision["emoji_ids"] = fresh
        return {"ok": True, **decision}

    @tool(
        "emoji_thinking_state",
        "给「思考中 / 用工具 / 完成 / 出错」四种状态规划要贴与要撤的表情 id。"
        "只出计划，不发送。",
        {
            "type": "object",
            "properties": {
                "state": {
                    "type": "string",
                    "description": "thinking / tool / done / error",
                },
            },
            "required": ["state"],
        },
    )
    async def emoji_thinking_state(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        state = str(args.get("state") or "").lower()
        table = {
            "thinking": {"add": self.thinking_emoji_ids, "remove": []},
            "tool": {"add": self.using_tool_emoji_ids, "remove": self.thinking_emoji_ids},
            "done": {"add": self.done_emoji_ids, "remove": self.thinking_emoji_ids},
            "error": {"add": self.error_emoji_ids, "remove": self.thinking_emoji_ids},
        }
        if state not in table:
            return {"ok": False, "error": f"未知状态 {state}（可用：thinking/tool/done/error）"}
        plan = table[state]
        return {
            "ok": True,
            "state": state,
            "enabled": self.thinking_enabled,
            "add": list(plan["add"]),
            "remove": list(plan["remove"]),
            "note": "只出计划。真正贴/撤需要 qq.set_msg_emoji_like。",
        }

    @tool(
        "emoji_mapping",
        "查看当前的情绪 → 表情 id 映射表。",
        {"type": "object", "properties": {}},
    )
    async def emoji_mapping(self, args: Mapping[str, Any] | None = None):
        return {
            "ok": True,
            "mapping": {key: list(value) for key, value in self.mapping.items()},
            "labels": self.labels,
            "pool_size": len(emoji_pool()),
        }

    @tool(
        "emoji_capabilities",
        "查贴表情插件需要哪些平台能力、当前缺哪些。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def emoji_capabilities(self, args: Mapping[str, Any] | None = None):
        available = [action for action in REQUIRED_ACTIONS if platform_api.supports(action)]
        return {
            "ok": True,
            "required": list(REQUIRED_ACTIONS),
            "available": available,
            "missing": [action for action in REQUIRED_ACTIONS if action not in available],
            "unimplemented_actions": list(MISSING_ACTIONS),
            "note": (
                "情绪判定（模型输出解析 + 关键词规则）、表情挑选、跟随判定、"
                "状态表情计划都是完整的。QQ 贴表情需要 qq.set_msg_emoji_like，"
                "宿主没有；Telegram 走 telegram.set_message_reaction（有）。"
            ),
        }
