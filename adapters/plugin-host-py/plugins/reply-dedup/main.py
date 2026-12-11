"""工具调用回复去重（由 `astrbot_plugin_tool_reply_dedup` v1.0.0 移植）。

# 原插件解决什么问题

LLM 调工具时常常「先输出一句说明 → 调工具 → 再输出最终答复」，用户收到**两条**
消息：

    [1] 好的，我来帮你查一下家里的天气。
    [2] 今天家里晴，25℃，湿度 60%。

原插件在发送前把中间说明剔掉，只留最终答复；同时保留消息链里的图片/At 等
非文本组件。两种策略：`keep_last`（只留最后一段）/ `merge`（全部合并成一条）。

# AstrBot 的什么缺陷迫使它那样实现

1. **Agent 循环把两次 `step()` 各产出一条 `llm_result`。** `tool_loop_agent_runner`
   的 `step()` 只要 `completion_text` 非空就先 yield 一条，即使这一步同时带了
   tool_calls；随后工具执行完再 yield 最终答复。于是「一轮对话」在 AstrBot 里
   天然是**两条消息**。
2. **`buffer_intermediate_messages=true` 也不够。** 它只是把两条合并进同一条
   消息链，链里留下 2 个 `Plain` 组件；而 `segmented_reply`（`only_llm_result`）
   又会让 respond stage **逐组件分别发送**，用户照样收到 2 条。
3. **所以只能在「发送前改写消息链」。** 钩子必须挂在 `OnDecoratingResultEvent`，
   并且必须用 `OnLLMToolRespondEvent` 打标记来区分「这轮真调过工具」，
   否则会把人格化的多段回复也误伤。

# 在 Jarvis 里为什么可以换个做法

Jarvis 的一轮对话**只有一条回复**：`on_llm_response` 拿到的是定稿后的整段文本
（`summarize` 或 `direct_reply` 的产物），不存在「两次 step 各发一条」。
所以缺陷消失了，但**现象还在**：模型自己会在同一段文本里写

    好的，我来查一下。
                              ← 空行
    今天家里晴，25℃。

空行分段 + 前一段是过渡语，正是用户看到的「中间说明 + 最终答复」。因此本插件
把「消息链去重」降级成「**文本分块去重**」：在 `on_llm_response` 上改写 `text`。

判定「本轮调过工具」也换了依据：AstrBot 靠 `on_llm_tool_respond` 钩子，Jarvis
的 `on_llm_request` payload 带 `stage`，`summarize` / `summarize_internal` 这两个
stage **只会在工具或执行部跑过之后出现**（见 `orchestrator.rs` 的调用点），
所以在 `on_llm_request` 看到它们就等于「本轮调过工具」。

# 能力差异（如实记录）

- 原插件保留图片/At/表情等非文本组件；Jarvis 的 `text` 是纯文本，没有消息链，
  非文本组件由适配器处理，本插件不涉及。
- `min_text_segments` 换成 `min_text_blocks`（按空行分块）。
- 原插件的 `provider_settings.buffer_intermediate_messages` 前置条件**不需要了**。

# 状态

complete —— 判定与改写都在钩子里，不依赖宿主缺失的能力。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any, Iterable

import plugin_api
from plugin_api import Continue, Modified, hook, plugin, tool

PLUGIN_ID = "reply-dedup"
VERSION = "0.1.0"
PLUGIN_DIR = Path(__file__).resolve().parent

MODE_KEEP_LAST = "keep_last"
MODE_MERGE = "merge"
MODE_OFF = "off"
VALID_MODES = (MODE_KEEP_LAST, MODE_MERGE, MODE_OFF)

#: 判定「这一段是过渡语」的开头词。命中即认为它是工具调用前的说明。
PREAMBLE_PREFIXES: tuple[str, ...] = (
    "让我",
    "我来",
    "我看看",
    "我看下",
    "我先",
    "稍等",
    "马上",
    "这就",
    "正在",
    "好的，我",
    "好，我",
    "嗯，我",
)

#: 结尾是冒号/省略号且含这些动词时，也判为过渡语（「我去查一下：」）。
PREAMBLE_VERBS: tuple[str, ...] = (
    "查",
    "看",
    "找",
    "搜",
    "跑",
    "执行",
    "处理",
    "确认",
    "分析",
    "读",
    "算",
    "试",
)

#: 一个块超过这个长度就不当过渡语（真答复常常也很长，宁可保守）。
PREAMBLE_MAX_CHARS = 60

#: 块分隔：一个以上空行。允许行尾有空格/制表符。
_BLOCK_SPLIT = re.compile(r"\r?\n[ \t]*(?:\r?\n)+")


def _log(message: str, enabled: bool) -> None:
    """日志走 stderr —— stdout 是协议流。"""
    if enabled:
        sys.stderr.write(f"[{PLUGIN_ID}] {message}\n")
        sys.stderr.flush()


def _load_config() -> dict[str, Any]:
    """读同目录 `plugin.toml` 的 `[config]` 段（宿主不注入配置）。"""
    try:
        raw = (PLUGIN_DIR / "plugin.toml").read_bytes()
    except OSError:
        return {}
    try:
        import tomllib

        data = tomllib.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001 - 坏清单不该让插件加载失败
        return {}
    section = data.get("config")
    if not isinstance(section, dict):
        return {}
    return {k: v for k, v in section.items() if not isinstance(v, dict)}


def _as_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "on", "yes", "开", "是"):
            return True
        if lowered in ("0", "false", "off", "no", "关", "否"):
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def split_blocks(text: str) -> list[str]:
    """按空行切块，丢弃空块。"""

    if not text or not text.strip():
        return []
    return [part.strip() for part in _BLOCK_SPLIT.split(text) if part.strip()]


def looks_like_preamble(block: str) -> bool:
    """这一段像不像「工具调用前的过渡说明」。

    两条判据，任一命中即算：开头是过渡词，或以冒号/省略号收尾且含动作动词。
    保守优先：宁可留下过渡语，也不要把真正的答复删掉。
    """

    text = (block or "").strip()
    if not text or len(text) > PREAMBLE_MAX_CHARS:
        return False
    if any(text.startswith(prefix) for prefix in PREAMBLE_PREFIXES):
        return True
    if text.endswith(("：", ":", "…", "...", "，", ",")) and any(
        verb in text for verb in PREAMBLE_VERBS
    ):
        return True
    return False


def dedup_text(
    text: str,
    *,
    mode: str = MODE_KEEP_LAST,
    min_blocks: int = 2,
    strip_leading_preamble: bool = True,
) -> tuple[str, dict[str, Any]]:
    """核心判定：返回 ``(新文本, 说明)``。

    ``新文本 == 原文本`` 表示「不该改」，调用方据此返回 ``Continue``。
    说明里带 ``changed`` / ``blocks_before`` / ``blocks_after`` / ``reason``，
    便于工具与测试断言。
    """

    info: dict[str, Any] = {
        "changed": False,
        "mode": mode,
        "blocks_before": 0,
        "blocks_after": 0,
        "reason": "",
        "dropped": [],
    }
    if mode == MODE_OFF:
        info["reason"] = "mode=off"
        return text, info

    blocks = split_blocks(text)
    info["blocks_before"] = len(blocks)
    info["blocks_after"] = len(blocks)
    if len(blocks) < max(2, min_blocks):
        info["reason"] = f"块数 {len(blocks)} < 阈值 {max(2, min_blocks)}"
        return text, info

    if mode == MODE_KEEP_LAST:
        kept = blocks[-1]
        info["dropped"] = blocks[:-1]
        info["blocks_after"] = 1
    else:  # MERGE
        kept_blocks = blocks
        if strip_leading_preamble:
            kept_blocks = list(blocks)
            while len(kept_blocks) > 1 and looks_like_preamble(kept_blocks[0]):
                info["dropped"].append(kept_blocks.pop(0))
        joined = "\n".join(kept_blocks).strip()
        if not joined:
            info["reason"] = "合并后为空，保留原文"
            return text, info
        info["blocks_after"] = len(kept_blocks)
        kept = joined

    if kept == text.strip():
        info["reason"] = "改写后无差别"
        return text, info
    info["changed"] = True
    info["reason"] = "已去重"
    return kept, info


#: 只有这些 stage 说明「工具或执行部本轮跑过」。
TOOL_STAGES: tuple[str, ...] = ("summarize", "summarize_internal")


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="工具调用回复去重：本轮调过工具时只保留最终答复，丢掉开场白/中间说明",
    capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
)
class ReplyDedupPlugin:
    """三段钩子：标记轮次 → 标记调过工具 → 发送前改写文本。"""

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        merged = _load_config()
        if config:
            merged.update({k: v for k, v in config.items() if not isinstance(v, dict)})
        self.config = merged

        self.enabled = _as_bool(merged.get("enabled"), True)
        mode = str(merged.get("mode") or MODE_KEEP_LAST).strip().lower()
        self.mode = mode if mode in VALID_MODES else MODE_KEEP_LAST
        self.min_blocks = max(2, _as_int(merged.get("min_text_blocks"), 2))
        self.only_when_tool_called = _as_bool(merged.get("only_when_tool_called"), True)
        self.strip_leading_preamble = _as_bool(merged.get("strip_leading_preamble"), True)
        self.log_enabled = _as_bool(merged.get("log_enabled"), False)

        #: 本轮是否调过工具（由 `on_llm_request` 的 stage 置位，`on_turn_begin` 清零）。
        self._turn_had_tool = False
        #: 累计处理次数与最近一次改写摘要，供工具查询。
        self._hits = 0
        self._last: dict[str, Any] = {}

    # -- 钩子 -------------------------------------------------------------

    @hook("on_turn_begin", priority=10)
    async def reset_turn(self, ctx):
        """一轮开始：清掉上一轮的「调过工具」标记。

        必须挂 `on_turn_begin` 而不是依赖 `on_llm_response` 自己重置：
        拦下、报错、超时都可能让一轮不经过 `on_llm_response`，
        那样标记会残留到下一轮，把普通对话当成工具轮误伤。
        """

        self._turn_had_tool = False
        return Continue()

    @hook("on_llm_request", priority=10)
    async def note_tool_stage(self, ctx):
        """看到 summarize 阶段的请求，说明工具/执行部已经跑过。"""

        stage = str(ctx.get("stage") or "")
        if stage in TOOL_STAGES or stage.startswith("summarize"):
            self._turn_had_tool = True
            _log(f"本轮标记为「调过工具」（stage={stage}）", self.log_enabled)
        return Continue()

    @hook("on_llm_response", priority=90)
    async def dedup_reply(self, ctx):
        """定稿回复的改写点：把中间说明剔掉。"""

        if not self.enabled or self.mode == MODE_OFF:
            return Continue()

        text = ctx.get("text")
        if not isinstance(text, str) or not text.strip():
            return Continue()

        if self.only_when_tool_called and not self._turn_had_tool:
            return Continue()

        new_text, info = dedup_text(
            text,
            mode=self.mode,
            min_blocks=self.min_blocks,
            strip_leading_preamble=self.strip_leading_preamble,
        )
        self._last = dict(info, text_before=text[:200], text_after=new_text[:200])
        if not info["changed"]:
            _log(f"未改动：{info['reason']}", self.log_enabled)
            return Continue()

        self._hits += 1
        _log(
            f"mode={self.mode} 块数 {info['blocks_before']} -> {info['blocks_after']}，"
            f"累计 {self._hits} 次",
            self.log_enabled,
        )
        payload = dict(ctx.payload) if isinstance(ctx.payload, dict) else {}
        payload["text"] = new_text
        return Modified(payload=payload)

    # -- 工具 -------------------------------------------------------------

    @tool(
        "reply_dedup_status",
        "查看工具调用回复去重插件的状态：开关、策略、是否要求本轮调过工具、累计处理次数。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def status(self, args):
        return {
            "ok": True,
            "enabled": self.enabled,
            "mode": self.mode,
            "min_text_blocks": self.min_blocks,
            "only_when_tool_called": self.only_when_tool_called,
            "strip_leading_preamble": self.strip_leading_preamble,
            "hits": self._hits,
            "turn_had_tool": self._turn_had_tool,
            "last": self._last,
        }

    @tool(
        "reply_dedup_preview",
        "把一段文本按当前策略试跑一遍去重，返回会保留成什么样。用于调参或确认策略是否符合预期，不会真的改回复。",
        {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要试跑的多段文本"},
                "mode": {
                    "type": "string",
                    "description": "临时指定策略：keep_last / merge / off，留空用插件配置",
                },
            },
            "required": ["text"],
        },
    )
    async def preview(self, args):
        text = str(args.get("text") or "")
        if not text.strip():
            return {"ok": False, "error": "text 不能为空"}
        mode = str(args.get("mode") or self.mode).strip().lower()
        if mode not in VALID_MODES:
            return {"ok": False, "error": f"未知 mode={mode!r}，只支持 {list(VALID_MODES)}"}
        new_text, info = dedup_text(
            text,
            mode=mode,
            min_blocks=self.min_blocks,
            strip_leading_preamble=self.strip_leading_preamble,
        )
        return {"ok": True, "result": new_text, **info}
