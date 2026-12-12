"""提示词压缩（移植自 ``astrbot_plugin_prompt_compress`` 的纯逻辑层）。

原插件的 ``prompt_compress_logic.py`` 本来就把「纯逻辑」与「AstrBot 胶水」分开
写，这是它最值得照抄的一点：所有裁剪都能离线单测。这里只搬纯逻辑，并把
「AstrBot 的 ``req.system_prompt`` + ``extra_user_content_parts``」换成
「``messages`` 列表」。

# 降级了哪些

| 原能力 | 这里 | 为什么 |
|---|---|---|
| 按标记块裁剪（group_context / cross_group_memory） | **有**，逐字对应 | 块标记就是本管线自己写的，位置精确 |
| ``extra_user_content_parts`` 数量/长度裁剪 | 改成「system 之外的附加块」 | Jarvis 没有这个字段；对应物是 system 里除人设外的注入块 |
| system_prompt 总长兜底 | **有** | 直接对应 system 文本 |
| 可选 LLM 摘要（``summary_enabled``） | **不做**（``summary_enabled`` 恒 false，配置存在但会报「宿主无 LLM 出站通道」） | 摘要要主动调一次 LLM；宿主没有「插件主动调 LLM」的能力位（``apply`` 是同步的，也没有 provider 句柄） |

摘要缺席不影响「真的减少 token」这条要求：截断本身就会减。README 里写清这点。

# 三条与原实现一致的性质

1. **幂等**：同一输入多次压缩结果一致。做法照抄 —— 本模块自己写进去的省略说明行
   （``（省略较早 10 条）``）在计数时被排除，否则第二次会把说明行也算进去、
   每次再压一点，形成「每次请求短一点」的慢性漂移。
2. **保留最新**：按行裁时留尾部。聊天语境里最新的发言价值最高。
3. **只动注入块**：人设那段（标记块之外）一个字不碰，除非总长兜底被触发。
"""

from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

from stages import (
    CGM_END_MARK,
    CGM_START_MARK,
    GC_END_MARK,
    GC_START_MARK,
    estimate_tokens,
)

#: 摘要标记。原插件用它做幂等（「这块已经由 LLM 压过了」）。
#: 这里不产出摘要，但**认**这两个标记：万一将来接了摘要，压缩不会把摘要再截一半。
SUMMARY_TAG_GC = "[群聊语境已由 LLM 压缩]"
SUMMARY_TAG_CGM = "[跨群记忆已由 LLM 压缩]"

#: 本模块自己写入的省略说明行。计行时排除，保证幂等。
_NOTE_RE = re.compile(r"^（(省略较早 \d+ 条|截断 \d+ 字)(，省略较早 \d+ 条|，截断 \d+ 字)*）$")


def _is_note_line(line: str) -> bool:
    return bool(_NOTE_RE.match(line.strip()))


def _head_note(dropped_lines: int, dropped_chars: int) -> str:
    parts: list[str] = []
    if dropped_lines:
        parts.append(f"省略较早 {dropped_lines} 条")
    if dropped_chars:
        parts.append(f"截断 {dropped_chars} 字")
    return "（" + "，".join(parts) + "）" if parts else ""


def compress_block_lines(
    content: str,
    max_lines: int | None = None,
    max_chars: int | None = None,
) -> tuple[str, int, int]:
    """按行/字符压缩，**保留尾部**（最新）。返回 ``(新内容, 丢行数, 丢字数)``。"""
    if not content:
        return content, 0, 0
    lines = [ln for ln in content.split("\n") if ln.strip()]
    dropped_lines = 0
    if max_lines and len(lines) > max_lines:
        dropped_lines = len(lines) - max_lines
        lines = lines[-max_lines:]
    text = "\n".join(lines)
    dropped_chars = 0
    if max_chars and len(text) > max_chars:
        dropped_chars = len(text) - max_chars
        text = text[-max_chars:]
    return text, dropped_lines, dropped_chars


def trim_text_middle(text: str, limit: int, keep_head: int = 300) -> tuple[str, bool]:
    """中段裁剪：留开头 ``keep_head`` 字 + 结尾剩余预算。返回 ``(新文本, 是否裁了)``。"""
    if not text or len(text) <= limit:
        return text, False
    gap = "\n…[中间内容已省略]…\n"
    head_end = min(keep_head, len(text))
    head = text[:head_end]
    tail_budget = limit - head_end - len(gap)
    if tail_budget >= 40:
        return head + gap + text[-tail_budget:], True
    return text[-limit:], True


def locate_block(text: str, head_mark: str, end_mark: str) -> tuple[int, int, str] | None:
    """定位标记块，返回 ``(内容起点, 内容终点, 内容)``；没找到返回 None。"""
    start = text.find(head_mark)
    if start < 0:
        return None
    content_start = start + len(head_mark)
    end = text.find(end_mark, content_start)
    if end < 0:
        return None
    content = text[content_start:end]
    if content.startswith("\n"):
        content = content[1:]
    return content_start, end, content.rstrip("\n")


def compress_marked_block(
    text: str,
    head_mark: str,
    end_mark: str,
    max_lines: int | None = None,
    max_chars: int | None = None,
    *,
    skip_if_contains: str | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """压缩第一个标记块。返回 ``(新文本, 统计或 None)``。"""
    found = locate_block(text, head_mark, end_mark)
    if found is None:
        return text, None
    content_start, end, content = found
    if skip_if_contains and skip_if_contains in content:
        return text, None
    body_lines = [ln for ln in content.split("\n") if ln.strip() and not _is_note_line(ln)]
    body_text = "\n".join(body_lines)
    trimmed, dropped_lines, dropped_chars = compress_block_lines(body_text, max_lines, max_chars)
    if dropped_lines == 0 and dropped_chars == 0 and trimmed == body_text:
        return text, None
    note = _head_note(dropped_lines, dropped_chars)
    inner = f"{note}\n{trimmed}" if note else trimmed
    new_text = text[:content_start] + inner + "\n" + text[end:]
    return new_text, {
        "block_chars_before": len(content),
        "block_chars_after": len(inner),
        "dropped_lines": dropped_lines,
        "dropped_chars": dropped_chars,
    }


def cap_text(text: str, max_chars: int | None = None) -> tuple[str, dict[str, Any] | None]:
    """总长兜底：从尾部最近的干净边界截断（避免把标记或人设切一半）。"""
    if not max_chars or not text or len(text) <= max_chars:
        return text, None
    cut_at = text.rfind("\n\n", 0, max_chars)
    if cut_at < 0:
        cut_at = max_chars
    new_text = text[:cut_at].rstrip() + "\n\n[提示词过长，已从尾部截断]"
    return new_text, {
        "chars_before": len(text),
        "chars_after": len(new_text),
        "dropped_chars": len(text) - len(new_text),
    }


def compress_injection_blocks(
    text: str,
    *,
    gc_max_lines: int = 0,
    gc_max_chars: int = 0,
    cgm_max_lines: int = 0,
    cgm_max_chars: int = 0,
) -> tuple[str, dict[str, Any]]:
    """把两个已知注入块一起压。返回 ``(新文本, 统计)``。

    两个块都用**同一套**标记常量（``stages.py`` 里的 ``GC_*`` / ``CGM_*``），
    因为写块的就是本管线的 ``group_context`` / ``cross_group_memory`` 阶段。
    这就是「编排器」带来的直接好处：写块与压块用同一份定义，不可能脱节。
    """
    stats: dict[str, Any] = {}
    out = text
    if gc_max_lines or gc_max_chars:
        out, gc = compress_marked_block(
            out, GC_START_MARK, GC_END_MARK, gc_max_lines, gc_max_chars,
            skip_if_contains=SUMMARY_TAG_GC,
        )
        if gc:
            stats["group_context"] = gc
    if cgm_max_lines or cgm_max_chars:
        out, cgm = compress_marked_block(
            out, CGM_START_MARK, CGM_END_MARK, cgm_max_lines, cgm_max_chars,
            skip_if_contains=SUMMARY_TAG_CGM,
        )
        if cgm:
            stats["cross_group_memory"] = cgm
    return out, stats


def compress_text(
    text: str,
    *,
    gc_max_lines: int = 0,
    gc_max_chars: int = 0,
    cgm_max_lines: int = 0,
    cgm_max_chars: int = 0,
    sp_max_chars: int = 0,
) -> tuple[str, dict[str, Any]]:
    """完整一遍：块裁剪 + 总长兜底。返回 ``(新文本, 统计)``。

    统计里固定带 ``chars_before`` / ``chars_after`` / ``tokens_before`` /
    ``tokens_after``，让「到底省了多少」可以直接断言。
    """
    before = len(text or "")
    out, stats = compress_injection_blocks(
        text or "",
        gc_max_lines=gc_max_lines,
        gc_max_chars=gc_max_chars,
        cgm_max_lines=cgm_max_lines,
        cgm_max_chars=cgm_max_chars,
    )
    if sp_max_chars:
        out, capped = cap_text(out, sp_max_chars)
        if capped:
            stats["cap"] = capped
    stats["chars_before"] = before
    stats["chars_after"] = len(out)
    stats["tokens_before"] = estimate_tokens(text or "")
    stats["tokens_after"] = estimate_tokens(out)
    return out, stats


def _part_text(part: Any) -> str | None:
    if isinstance(part, Mapping):
        value = part.get("text")
        return value if isinstance(value, str) else None
    value = getattr(part, "text", None)
    return value if isinstance(value, str) else None


def compress_extra_parts(
    parts: list[Any],
    max_parts: int | None = None,
    max_chars_part: int | None = None,
    keep_head: int = 300,
) -> dict[str, Any]:
    """裁剪「附加文本块」列表（就地）。对应原 ``compress_extra_parts``。

    Jarvis 侧这个函数服务于「system 之外还想塞的追加块」这一形状；本管线目前
    只有 system 一条，所以它在正常路径上不生效 —— 但**保留它**，因为它已经被
    单测钉住（数量裁剪 / 中段裁剪 / 非文本块不动），将来加 ``system_append``
    通道时直接可用。
    """
    stats: dict[str, Any] = {
        "parts_before": len(parts),
        "parts_after": len(parts),
        "dropped_parts": 0,
        "trimmed_chars": 0,
    }
    if not parts:
        return stats
    if max_parts:
        text_indexes = [i for i, p in enumerate(parts) if _part_text(p)]
        over = len(text_indexes) - max_parts
        if over > 0:
            for index in sorted(text_indexes[:over], reverse=True):
                del parts[index]
            stats["dropped_parts"] = over
            stats["parts_after"] = len(parts)
    if not max_chars_part:
        return stats
    for part in parts:
        current = _part_text(part)
        if not current:
            continue
        trimmed, changed = trim_text_middle(current, max_chars_part, keep_head)
        if changed:
            stats["trimmed_chars"] += len(current) - len(trimmed)
            if isinstance(part, Mapping):
                try:
                    part["text"] = trimmed  # type: ignore[index]
                except TypeError:
                    pass
            else:
                try:
                    part.text = trimmed  # type: ignore[attr-defined]
                except Exception:  # noqa: BLE001
                    pass
    return stats


def total_chars(*texts: str) -> int:
    return sum(len(t or "") for t in texts)


def find_summary_tags(text: str) -> list[str]:
    return [tag for tag in (SUMMARY_TAG_GC, SUMMARY_TAG_CGM) if tag in (text or "")]
