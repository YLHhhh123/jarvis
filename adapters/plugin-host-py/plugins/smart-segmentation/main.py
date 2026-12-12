"""智能分段：长回复按语义切成多条（由 `astrbot_plugin_smart_segmentation` v1.0.0 移植）。

# 原插件解决什么问题

真人发消息是一条一条的，模型却习惯写一大段。原插件把这大段按语义切成多条，
模拟「像朋友聊天那样」的节奏，还刻意处理括号里的动作/神态（`（笑）`）——
那些要单独成一条，否则「（笑）今天天气不错」读起来很怪。

# AstrBot 的什么机制迫使它那样实现

原插件是**四段式**，每一段都由一个具体的 AstrBot 机制逼出来：

| 阶段 | 钩子 | 干什么 | 为什么必须分开 |
|---|---|---|---|
| 1 | `on_llm_response` | **再调一次模型**做分段，结果按 `(session, text-hash)` 缓存 | 分段要给模型「这条回复」的完整文本，只有这里拿得到 |
| 2 | `on_decorating_result` | 把消息链替换成**首段**，其余登记为待补发 | 这是唯一能改消息链的时机（`result.chain = [Plain(first)]`） |
| 3 | `after_message_sent` | 首段发出去之后，起后台任务按延迟逐条补发 | 早发会乱序 |
| 4 | `_send_segment` | 补发时**复用原 event**，失败才 `context.send_message` | QQ 对「主动消息」限制严格：`event=None` 走主动通道会被 NapCat 拒（`retcode=1200`「无法获取用户信息」），症状是「只输出第一句」 |

外加两个缓存陷阱：

- `_prepared_segments` 的键是 `(session, sha1(归一化文本))`，TTL 60 秒 ——
  因为「拿到回复」与「发送前改写」是**两个不同时机**，中间靠文本哈希配对；
- `_send_guards` 计数防止补发期间又被 `on_decorating_result` 抓一遍（自噬）。

# 在 Jarvis 里为什么只能做一半

**Jarvis 的一条回复只能是一个 `text`。** `on_llm_response` 的 `modified` payload
只有 `{"text": "..."}`，没有消息链、没有「多次发送」这回事。所以：

| 原阶段 | Jarvis | 结论 |
|---|---|---|
| 1 再调模型分段 | 插件 API 里**没有「调模型」的通道**（`chat_provider` 是「我不提供服务」，不是「我调用别处」） | 改成**本地确定性切分** |
| 2 替换消息链为首段 | 无消息链 | 改成把切好的段**用分隔标记拼回一个 text** |
| 3 后台补发 | 无出站通道 | **缺口**，README 写清「需要适配器按标记拆」 |
| 4 复用 event 走被动回复 | 无 event | 同上 |

也就是说：**切分算法完整、可测、可信；「真的发多条」做不到。**
这里**不假装切分已经生效** —— 输出里带明确的 `SEGMENT_SEPARATOR`，并在每条
段的返回里说明「需要适配器按标记拆开发送」。

## 为什么改成「本地确定性切分」而不「再调一次模型」

原文的分段质量来自第二次模型调用（`build_segmentation_prompt`：不许改写、
去掉句号、括号内容独立成条……）。Jarvis 里没有「插件调用模型」的通道，所以有
两条路：

1. 假装调了模型 → **假实现，不做**；
2. 把原文那套**规则**（括号独立成条、长句按标点切、条数上限）做成确定性算法
   → 质量不如模型，但**结果可复现、可单测、不花钱、不占延迟**。

选 2。原文的 `build_segmentation_prompt` 与 `STYLE_GUIDES` **完整保留**并作为
工具 `segmentation_prompt` 的一部分交出去 —— 需要模型级分段质量的调用方可以
自己拿这个提示词去调模型，而不是让本插件假装调。

# 规则从哪来（逐条对应原文）

`smart_segmentation_logic.py` 里的纯函数**全部保留**：

| 原文函数 | 这里 | 用途 |
|---|---|---|
| `strip_thinking_content` | `strip_thinking_content` | 去掉 `<thinking>` 块（原文一字未改） |
| `is_action_only_text` | `is_action_only_text` | 整段被一对括号包住 → 不切 |
| `has_unbalanced_brackets` | `has_unbalanced_brackets` | 括号是否配平 |
| `merge_segments_balancing_brackets` | `merge_segments_balancing_brackets` | 把被拆开的括号合并回去 |
| `split_text_at_brackets` | `split_text_at_brackets` | 括号块独立成片段 |
| `split_segments_at_bracket_boundaries` | `split_segments_at_bracket_boundaries` | 每段内的括号再拆出来 |
| `normalize_segments` | `normalize_segments` | 去空 + 条数上限（超出合并进最后一条） |
| `extract_json_array_text` | `extract_json_array_text` | 从模型输出里抠 JSON 数组 |
| `parse_segments_from_model_output` | `parse_segments_from_model_output` | 解析 + 回退原文 |
| `build_segmentation_prompt` / `STYLE_GUIDES` | 同名 | 交出去给需要的人用 |
| `calculate_send_delay` | `calculate_send_delay` | 延迟公式（含 ±0.15s 抖动） |
| `hash_normalized_text` / `normalize_response_text_for_key` | 同名 | 原文的缓存键算法 |

新增的是 `segment_locally()`：在没有模型的情况下，用**句子切分 + 括号独立 +
条数上限**产出分段。它复用了原文的括号函数，所以「（笑）」这类段的行为与
原文一致。

# 与 `reply-dedup` 的关系（已在 DECISIONS 之外额外说明）

两者都改 `on_llm_response` 的 `text`：

| | `reply-dedup` | 本插件 |
|---|---|---|
| 动作 | **删**（只留最终答复，丢掉中间说明） | **切**（长文按语义拆段） |
| 方向 | 收缩 | 展开 |
| 冲突 | 若两者同时挂，**`reply-dedup` 先跑**（`priority=90`），本插件 `priority=95` 拿到的是去重后的文本再切 | 见下 |

本插件 `priority=95`，明确晚于 `reply-dedup` 的 90：先去重再切分，顺序反了会把
中间说明也切成多条发出去。这条写在 `plugin.toml` 注释与 README 里。

# 状态

partial —— 切分算法（两套：本地确定性 / 模型输出解析）、括号规则、条数上限、
延迟公式、缓存键算法全部可用且可测；**缺「真的发多条」**：Jarvis 一条回复只能
是一个 `text`，输出里用 `\n---\n` 标记分段，需要适配器按标记拆开发送。
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import sys
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import plugin_api
from plugin_api import Continue, Modified, hook, plugin, tool

PLUGIN_ID = "smart-segmentation"
VERSION = "0.1.0"
PLUGIN_DIR = Path(__file__).resolve().parent

#: 分段标记。**这是本插件的交付契约**：适配器按它拆开发送。
#:
#: 为什么是 `\n---\n` 而不是别的：Three things 同时成立 ——
#: 1. Markdown 里 `---` 是水平分隔线，人眼一眼能看出「这里是分段点」；
#: 2. 极不可能是模型正文里自然出现的三连字符（且只在独占一行时才算）；
#: 3. 不需要转义，`split()` 即可。
SEGMENT_SEPARATOR = "\n---\n"

#: 只在「最后一段」后面加，标明这条回复还剩几段（可关）。
SEGMENT_NOTICE_TEMPLATE = "（{index}/{total}）"

#: 原插件的 thinking 标签剥离（一字未改）。
THINKING_TAG_RE = re.compile(r"<thinking>.*?</thinking>", flags=re.IGNORECASE | re.DOTALL)
THINKING_BOUNDARY_RE = re.compile(r"</?thinking>", flags=re.IGNORECASE)

#: 四对括号（原文 `BRACKET_PAIRS`，顺序不可改 —— `split_text_at_brackets` 依赖它）。
BRACKET_PAIRS: tuple[tuple[str, str], ...] = (
    ("（", "）"),
    ("(", ")"),
    ("【", "】"),
    ("[", "]"),
)

#: 原文的三种风格提示词（`STYLE_GUIDES`，一字未改）。
STYLE_GUIDES = {
    "natural": "像和朋友微信聊天一样自然地分条发送。有的消息短有的长，节奏随意。",
    "conservative": "偏沉稳的发消息风格，一条消息说比较完整的内容，不会频繁发短消息。",
    "active": "活泼的发消息风格，喜欢发短消息连击，反应词和正文分开发。",
}

#: 句子边界。中文句号/问号/感叹号/省略号 + 英文对应符号 + 换行。
#: 刻意**不含逗号** —— 原文的提示词明确说「不要每个逗号都拆开」。
_SENTENCE_RE = re.compile(r"[^。！？!?…\n]+[。！？!?…]*[\"'”』】）)]*|\n+")

#: 每段最短长度（低于它的段会并进邻段，避免「嗯。」这种一条）。
MIN_SEGMENT_CHARS = 6

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "style": "natural",
    "min_length": 15,
    "max_segments": 8,
    "target_chars": 60,
    "delay_base": 0.35,
    "delay_per_char": 0.015,
    "delay_max": 1.2,
    "show_segment_notice": True,
    "only_when_longer_than_min_length": True,
    "log_enabled": False,
}


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


def _load_config() -> dict[str, Any]:
    try:
        raw = (PLUGIN_DIR / "plugin.toml").read_bytes()
    except OSError:
        return {}
    try:
        import tomllib

        data = tomllib.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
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
        if lowered in ("1", "true", "on", "yes", "开", "启用"):
            return True
        if lowered in ("0", "false", "off", "no", "关", "禁用"):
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


def _as_float(value: Any, default: float) -> float:
    if isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _log(message: str, enabled: bool = False) -> None:
    if enabled:
        sys.stderr.write(f"[{PLUGIN_ID}] {message}\n")
        sys.stderr.flush()


# ---------------------------------------------------------------------------
# 原文纯函数（`smart_segmentation_logic.py` 的一部分，一字未改）
# ---------------------------------------------------------------------------


def strip_thinking_content(text: str) -> str:
    """移除 thinking 标签及其内容，只保留最终可见正文。"""
    if not text:
        return ""
    cleaned = THINKING_TAG_RE.sub("", str(text))
    cleaned = THINKING_BOUNDARY_RE.sub("", cleaned)
    return cleaned.strip()


def extract_json_array_text(raw_text: str) -> str:
    """从模型返回里抠出 JSON 数组文本（支持 ```json 围栏）。"""
    result = str(raw_text or "").strip()
    if "```json" in result:
        return result.split("```json", 1)[1].split("```", 1)[0].strip()
    if "```" in result:
        return result.split("```", 1)[1].split("```", 1)[0].strip()
    start = result.find("[")
    end = result.rfind("]")
    if start != -1 and end != -1 and start < end:
        return result[start : end + 1]
    return result


def is_action_only_text(text: str) -> bool:
    """整段是否被一对括号包裹（那就是纯动作/神态，不该切）。"""
    stripped = str(text or "").strip()
    if len(stripped) < 2:
        return False
    for open_bracket, close_bracket in BRACKET_PAIRS:
        if not stripped.startswith(open_bracket) or not stripped.endswith(close_bracket):
            continue
        depth = 0
        for index, char in enumerate(stripped):
            if char == open_bracket:
                depth += 1
            elif char == close_bracket:
                depth -= 1
                if depth == 0:
                    return index == len(stripped) - 1
    return False


def has_unbalanced_brackets(text: str) -> bool:
    for open_bracket, close_bracket in BRACKET_PAIRS:
        if text.count(open_bracket) != text.count(close_bracket):
            return True
    return False


def merge_segments_balancing_brackets(segments: Sequence[str]) -> list[str]:
    """合并被拆到不同段的括号对，保证每段括号数量平衡。"""
    if not segments:
        return list(segments)
    merged: list[str] = []
    buffer = ""
    for segment in segments:
        buffer = buffer + segment if buffer else segment
        if not has_unbalanced_brackets(buffer):
            merged.append(buffer)
            buffer = ""
    if buffer:
        merged.append(buffer)
    return merged


def split_text_at_brackets(text: str) -> list[str]:
    """把一段文本按括号边界拆成片段，括号块本身作为独立片段保留。"""
    if not text:
        return []
    parts: list[str] = []
    buffer: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        matched: tuple[str, str] | None = None
        for open_bracket, close_bracket in BRACKET_PAIRS:
            if char == open_bracket:
                matched = (open_bracket, close_bracket)
                break
        if matched is None:
            buffer.append(char)
            index += 1
            continue

        open_bracket, close_bracket = matched
        depth = 1
        scan = index + 1
        while scan < len(text) and depth > 0:
            if text[scan] == open_bracket:
                depth += 1
            elif text[scan] == close_bracket:
                depth -= 1
            scan += 1
        if depth != 0:
            buffer.append(text[index:])
            index = len(text)
            break
        if buffer:
            parts.append("".join(buffer))
            buffer = []
        parts.append(text[index:scan])
        index = scan
    if buffer:
        parts.append("".join(buffer))
    return parts


def split_segments_at_bracket_boundaries(segments: Sequence[str], *, max_segments: int) -> list[str]:
    """把每段内的括号包裹内容拆成独立的消息段。"""
    if not segments:
        return list(segments)
    result: list[str] = []
    for segment in segments:
        for part in split_text_at_brackets(segment):
            stripped = part.strip()
            if stripped:
                result.append(stripped)
    if not result:
        return result
    if max_segments > 0 and len(result) > max_segments:
        head = result[: max_segments - 1]
        tail = "".join(result[max_segments - 1 :])
        result = head + [tail]
    return result


def normalize_segments(segments: Any, *, max_segments: int) -> list[str]:
    """规范化模型返回的分段结果（非列表/空列表抛 ``ValueError``，与原文一致）。"""
    if not isinstance(segments, list):
        raise ValueError("模型返回的分段结果不是列表")
    normalized = [str(segment).strip() for segment in segments if str(segment).strip()]
    if not normalized:
        raise ValueError("模型返回的分段结果为空")
    if max_segments > 0 and len(normalized) > max_segments:
        head = normalized[: max_segments - 1]
        tail = "".join(normalized[max_segments - 1 :])
        normalized = head + [tail]
    return normalized


def normalize_response_text_for_key(text: str) -> str:
    """归一化文本用于缓存键：剥 thinking 并折叠所有空白。"""
    cleaned = strip_thinking_content(str(text or ""))
    if not cleaned:
        return ""
    return " ".join(cleaned.split())


def hash_normalized_text(text: str) -> str:
    """稳定哈希（原文用 sha1，保留 —— 只当键用，不是安全用途）。"""
    normalized = normalize_response_text_for_key(text)
    if not normalized:
        return ""
    return hashlib.sha1(normalized.encode("utf-8")).hexdigest()


def build_segmentation_prompt(text: str, style: str, max_segments: int) -> str:
    """原文的分段提示词（一字未改）。

    本插件不调模型，但把这个提示词交出去 —— 需要模型级分段质量的调用方
    （`segmentation_prompt` 工具）可以直接拿去用。
    """
    style_guide = STYLE_GUIDES.get(style, STYLE_GUIDES["natural"])
    return f"""你正在模拟一个人用手机聊天。下面是 ta 想说的内容，请把它分成几条消息，就像真人会怎么一条一条发出来那样。

{style_guide}

规则：
- 不要改写原意，不要补充新信息
- 去掉每条消息末尾的句号「。」
- 保留感叹号、问号、省略号、波浪号等有情绪的标点
- 不要每个逗号都拆开，相关的内容放在一条里
- 消息长短可以不均匀
- 括号（中文「（）」「【】」或英文「()」「[]」）内的内容（动作、神态、旁白等描述）必须作为独立的一条消息单独发送，不要和括号外的正文合在同一条
- 括号内的内容本身不能再拆开，需保持完整
- 如果整段内容就是被括号包裹的动作/神态描述，直接整段返回不再切分
- 最多分成 {max_segments} 条
- 如果不适合切分，就返回只包含原文的一项数组

原文：{text}

只返回 JSON 数组，如 ["消息1", "消息2"]"""


def parse_segments_from_model_output(
    raw_text: str,
    *,
    fallback_text: str,
    max_segments: int,
) -> list[str]:
    """解析模型分段输出；异常时回退为原文单段（原文行为）。"""
    try:
        json_text = extract_json_array_text(raw_text)
        segments = json.loads(json_text)
        normalized = normalize_segments(segments, max_segments=max_segments)
    except Exception:  # noqa: BLE001 - 模型输出不可控，任何异常都回退
        fallback = strip_thinking_content(fallback_text).strip()
        return [fallback] if fallback else []
    balanced = merge_segments_balancing_brackets(normalized)
    return split_segments_at_bracket_boundaries(balanced, max_segments=max_segments)


def calculate_send_delay(segment: str, delay_base: float, delay_per_char: float, delay_max: float) -> float:
    """分条发送间隔（原文公式，含 ±0.15s 抖动）。返回秒，夹在 ``[0, delay_max]``。"""
    delay = delay_base + len(segment) * delay_per_char
    delay += random.uniform(0.0, 0.15)
    return max(0.0, min(delay_max, delay))


# ---------------------------------------------------------------------------
# 本地确定性切分（Jarvis 没有「再调模型」的通道，这是替代品）
# ---------------------------------------------------------------------------


def split_sentences(text: str) -> list[str]:
    """按句子边界切。句号/问号/感叹号/省略号之后断开；换行单独成界。

    **不按逗号切** —— 原文提示词明确要求「不要每个逗号都拆开，相关的内容放在
    一条里」。
    """
    pieces = [match.group(0) for match in _SENTENCE_RE.finditer(str(text or ""))]
    return [piece.strip() for piece in pieces if piece.strip()]


def pack_sentences(sentences: Sequence[str], target_chars: int) -> list[str]:
    """把句子按 ``target_chars`` 打包成段。

    贪心：往当前段里塞，塞不下就开新段。把一个句子切成两半会让语气断裂，
    所以单个句子超长时**独占一段**（不硬切）。
    """
    if not sentences:
        return []
    limit = max(1, int(target_chars))
    packed: list[str] = []
    current = ""
    for sentence in sentences:
        if not current:
            current = sentence
            continue
        if len(current) + len(sentence) <= limit:
            current += sentence
            continue
        packed.append(current)
        current = sentence
    if current:
        packed.append(current)
    return packed


def merge_short_segments(segments: Sequence[str], min_chars: int) -> list[str]:
    """把短于 ``min_chars`` 的段并进**后一段**（最后一段并进前一段）。

    「嗯。」「好。」这类单独成条会显得很怪；但不是所有短段都该并 ——
    纯括号动作段（`（笑）`、`（笑）。`）按原意就该独立，所以先判
    `is_action_like`（剥掉尾随标点后再判 `is_action_only_text`）。
    """
    if not segments:
        return []
    floor = max(0, int(min_chars))
    if floor <= 0:
        return list(segments)
    merged: list[str] = []
    pending = ""
    for segment in segments:
        if pending:
            segment = pending + segment
            pending = ""
        if len(segment) < floor and not is_action_like(segment):
            pending = segment
            continue
        merged.append(segment)
    if pending:
        if merged:
            merged[-1] = merged[-1] + pending
        else:
            merged.append(pending)
    return merged


#: 段尾标点。判「这段是不是纯动作」时要先剥掉它 —— `（笑）。` 的主体仍是动作。
_TRAILING_PUNCT = "。！？!?…~～.,，；;：: \t"


def is_action_like(text: str) -> bool:
    """这段的主体是不是一对括号包着的动作/神态（允许尾随标点）。"""
    stripped = str(text or "").strip()
    if is_action_only_text(stripped):
        return True
    return is_action_only_text(stripped.rstrip(_TRAILING_PUNCT))


def segment_locally(
    text: str,
    *,
    max_segments: int = 8,
    target_chars: int = 60,
    min_chars: int = MIN_SEGMENT_CHARS,
) -> list[str]:
    """纯本地切分：句子 → 打包 → 括号独立 → 短段并回 → 条数上限。

    与 `parse_segments_from_model_output` 的区别：这里完全不看模型输出，输入
    就是原文。两套结果都要过同一批括号函数，所以「（笑）独立成条」的行为一致。
    """
    source = strip_thinking_content(text)
    if not source:
        return []
    if is_action_only_text(source):
        return [source]

    sentences = split_sentences(source)
    packed = pack_sentences(sentences, target_chars)
    # 括号里的内容独立成条（原文的核心规则）
    with_brackets = split_segments_at_bracket_boundaries(packed, max_segments=0)
    merged = merge_short_segments(with_brackets, min_chars)
    if not merged:
        return [source]
    if max_segments > 0 and len(merged) > max_segments:
        head = merged[: max_segments - 1]
        tail = "".join(merged[max_segments - 1 :])
        merged = head + [tail]
    return merged


def join_segments(segments: Sequence[str], *, separator: str = SEGMENT_SEPARATOR) -> str:
    """用分隔标记把分段拼回一个 text —— Jarvis 只能返回一个 text。"""
    return separator.join(segments)


def split_joined_text(text: str, *, separator: str = SEGMENT_SEPARATOR) -> list[str]:
    """把拼好的 text 拆回分段（给适配器/测试用）。"""
    if not text:
        return []
    return [part for part in str(text).split(separator) if part]


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="智能分段：长回复按语义切段并用标记输出（partial：真的发多条需要适配器按标记拆）",
    capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
)
class SmartSegmentationPlugin:
    """切分在这里，发送在适配器。"""

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        self.cfg: dict[str, Any] = {}
        self.reconfigure(config)

    def reconfigure(self, config: Mapping[str, Any] | None = None) -> None:
        merged = dict(DEFAULTS)
        merged.update(self.cfg)
        if config:
            merged.update({k: v for k, v in config.items() if not isinstance(v, dict)})
        self.cfg = merged

        self.enabled = _as_bool(merged.get("enabled"), True)
        style = str(merged.get("style") or "natural").strip().lower()
        self.style = style if style in STYLE_GUIDES else "natural"
        self.min_length = max(0, _as_int(merged.get("min_length"), 15))
        self.max_segments = max(1, _as_int(merged.get("max_segments"), 8))
        self.target_chars = max(10, _as_int(merged.get("target_chars"), 60))
        self.delay_base = max(0.0, _as_float(merged.get("delay_base"), 0.35))
        self.delay_per_char = max(0.0, _as_float(merged.get("delay_per_char"), 0.015))
        self.delay_max = max(0.0, _as_float(merged.get("delay_max"), 1.2))
        self.show_notice = _as_bool(merged.get("show_segment_notice"), True)
        self.only_when_long = _as_bool(merged.get("only_when_longer_than_min_length"), True)
        self.log_enabled = _as_bool(merged.get("log_enabled"), False)

        #: 累计实际改写的次数与最近一次的分段结果（工具可查）。
        self.segmentations = 0
        self.last_segments: list[str] = []

    # -- 判定 -------------------------------------------------------------

    def should_segment(self, text: str) -> tuple[bool, str]:
        """返回 ``(要不要切, 原因)``。原因串用于「为什么这条没切」的排查。

        判定顺序：开关 → 空 → 纯动作（原文规则，优先于长度）→ 长度门槛 →
        已含标记。纯动作排在长度之前，是因为它「结构上就不该切」，与长短无关。
        """
        if not self.enabled:
            return False, "enabled=false"
        source = strip_thinking_content(str(text or ""))
        if not source:
            return False, "正文为空"
        if is_action_only_text(source):
            return False, "整段是括号动作/神态，原文规则要求不切"
        if self.only_when_long and len(source) < self.min_length:
            return False, f"正文 {len(source)} 字 < min_length {self.min_length}"
        if SEGMENT_SEPARATOR.strip() in source:
            return False, "正文里已含分段标记，避免二次切分"
        return True, ""

    def segment(self, text: str) -> list[str]:
        return segment_locally(
            text,
            max_segments=self.max_segments,
            target_chars=self.target_chars,
            min_chars=MIN_SEGMENT_CHARS,
        )

    def render(self, segments: Sequence[str]) -> str:
        """把分段拼成一个 text，可选在每段末尾标 `（i/n）`。"""
        items = list(segments)
        if not items:
            return ""
        if not self.show_notice or len(items) <= 1:
            return join_segments(items)
        total = len(items)
        marked = [f"{item}{SEGMENT_NOTICE_TEMPLATE.format(index=index, total=total)}" for index, item in enumerate(items, 1)]
        return join_segments(marked)

    # -- 钩子 -------------------------------------------------------------

    @hook("on_llm_response", priority=95)
    async def segment_reply(self, ctx):
        """定稿回复的改写点：长文切段并用标记拼回。

        `priority=95` **晚于** `reply-dedup` 的 90：先去重再切分。顺序反了会把
        中间说明也切成多条发出去。
        """
        payload = ctx.payload if isinstance(ctx.payload, Mapping) else {}
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            return Continue()

        ok, why = self.should_segment(text)
        if not ok:
            _log(f"不切分：{why}", self.log_enabled)
            return Continue()

        segments = self.segment(text)
        if len(segments) <= 1:
            _log("切分后只有一段，不改写", self.log_enabled)
            return Continue()

        rendered = self.render(segments)
        self.segmentations += 1
        self.last_segments = segments
        _log(
            f"切成 {len(segments)} 段（{len(text)} → {len(rendered)} 字符），"
            f"累计 {self.segmentations} 次",
            self.log_enabled,
        )
        out = dict(payload)
        out["text"] = rendered
        return Modified(payload=out)

    # -- 工具 -------------------------------------------------------------

    @tool(
        "smart_segmentation_preview",
        "把一段回复按当前规则试切一遍，返回分段数组（不会真的改回复）。"
        "想确认「这条会被切成几条」或调参（max_segments / target_chars）时调用。",
        {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要试切的多句文本"},
                "max_segments": {
                    "type": "integer",
                    "description": "可选。最多几段，留空用插件配置",
                },
                "target_chars": {
                    "type": "integer",
                    "description": "可选。每段目标字符数，留空用插件配置",
                },
            },
            "required": ["text"],
        },
    )
    async def preview(self, args):
        text = str(args.get("text") or "")
        if not text.strip():
            return {"ok": False, "error": "text 不能为空"}
        max_segments = max(1, _as_int(args.get("max_segments", self.max_segments), self.max_segments))
        target = max(10, _as_int(args.get("target_chars", self.target_chars), self.target_chars))
        segments = segment_locally(
            text, max_segments=max_segments, target_chars=target, min_chars=MIN_SEGMENT_CHARS
        )
        ok, why = self.should_segment(text)
        return {
            "ok": True,
            "segments": segments,
            "count": len(segments),
            "would_rewrite": ok and len(segments) > 1,
            "skip_reason": why,
            "rendered": self.render(segments) if len(segments) > 1 else text,
            "separator": "\\n---\\n",
        }

    @tool(
        "smart_segmentation_prompt",
        "返回原文那套「让模型分条」的提示词（含风格说明与全部规则）。"
        "本插件自己不调模型：需要模型级分段质量时，拿这个提示词去调模型，"
        "再把结果交给 smart_segmentation_parse。",
        {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要分段的原文"},
                "style": {
                    "type": "string",
                    "description": "可选。natural / conservative / active，默认用插件配置",
                },
                "max_segments": {
                    "type": "integer",
                    "description": "可选。最多几段，留空用插件配置",
                },
            },
            "required": ["text"],
        },
    )
    async def prompt_tool(self, args):
        text = str(args.get("text") or "")
        if not text.strip():
            return {"ok": False, "error": "text 不能为空"}
        style = str(args.get("style") or self.style).strip().lower()
        if style not in STYLE_GUIDES:
            style = "natural"
        max_segments = max(1, _as_int(args.get("max_segments", self.max_segments), self.max_segments))
        return {
            "ok": True,
            "style": style,
            "style_guide": STYLE_GUIDES[style],
            "max_segments": max_segments,
            "prompt": build_segmentation_prompt(text, style, max_segments),
            "next_step": "把 prompt 交给模型，返回的 JSON 数组给 smart_segmentation_parse 的 raw 参数",
        }

    @tool(
        "smart_segmentation_parse",
        "解析模型的 JSON 数组输出成分段（会自动合并被拆开的括号、把括号内容独立成条、"
        "并按上限合并尾段）。模型输出不是 JSON 时回退成原文单段 —— 不抛错。",
        {
            "type": "object",
            "properties": {
                "raw": {"type": "string", "description": "模型的原始输出（可含 ```json 围栏）"},
                "original": {
                    "type": "string",
                    "description": "可选。原文，用于解析失败时回退",
                },
                "max_segments": {
                    "type": "integer",
                    "description": "可选。最多几段，留空用插件配置",
                },
            },
            "required": ["raw"],
        },
    )
    async def parse_tool(self, args):
        raw = str(args.get("raw") or "")
        if not raw.strip():
            return {"ok": False, "error": "raw 不能为空"}
        max_segments = max(1, _as_int(args.get("max_segments", self.max_segments), self.max_segments))
        original = str(args.get("original") or "")
        segments = parse_segments_from_model_output(
            raw, fallback_text=original, max_segments=max_segments
        )
        return {
            "ok": True,
            "segments": segments,
            "count": len(segments),
            "fell_back": segments == [strip_thinking_content(original)] if original else False,
            "rendered": join_segments(segments) if len(segments) > 1 else (segments[0] if segments else ""),
        }

    @tool(
        "smart_segmentation_status",
        "查看智能分段插件状态与能力边界：开关、风格、阈值、上次切了几段，"
        "以及「Jarvis 一条回复只能是一个 text，真正的多条发送需要适配器按标记拆」。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def status(self, args):
        return {
            "ok": True,
            "plugin_id": PLUGIN_ID,
            "version": VERSION,
            "enabled": self.enabled,
            "style": self.style,
            "min_length": self.min_length,
            "max_segments": self.max_segments,
            "target_chars": self.target_chars,
            "show_segment_notice": self.show_notice,
            "only_when_longer_than_min_length": self.only_when_long,
            "delay": {
                "base": self.delay_base,
                "per_char": self.delay_per_char,
                "max": self.delay_max,
            },
            "separator": "\\n---\\n",
            "segmentations": self.segmentations,
            "last_segments": list(self.last_segments),
            "hook_priority": 95,
            "reply_dedup_priority": 90,
            "capability_gap": {
                "send_multiple": False,
                "reason": "Jarvis 的 on_llm_response 只能返回一个 text；没有消息链、没有出站通道",
                "adapter_contract": (
                    "适配器按 SEGMENT_SEPARATOR（'\\n---\\n'）拆开 text，逐条发送；"
                    "间隔可用 delay 公式（base + len*per_char，夹在 max 内）"
                ),
                "no_model_call": "插件 API 没有「插件调用模型」的通道，所以分段用本地规则而非二次模型调用",
            },
        }

    @tool(
        "smart_segmentation_delay",
        "按原文公式算分条发送的间隔（秒）：base + len(段)*per_char + 0..0.15 抖动，夹在 max 内。"
        "适配器要在两条之间 sleep 时用它，保证与插件侧算法一致。",
        {
            "type": "object",
            "properties": {
                "segment": {"type": "string", "description": "要算的那一段"},
            },
            "required": ["segment"],
        },
    )
    async def delay_tool(self, args):
        segment = str(args.get("segment") or "")
        if not segment:
            return {"ok": False, "error": "segment 不能为空"}
        delay = calculate_send_delay(segment, self.delay_base, self.delay_per_char, self.delay_max)
        return {
            "ok": True,
            "segment_chars": len(segment),
            "delay_seconds": round(delay, 3),
            "formula": f"{self.delay_base} + len * {self.delay_per_char} + U(0,0.15)，夹在 [0, {self.delay_max}]",
        }
