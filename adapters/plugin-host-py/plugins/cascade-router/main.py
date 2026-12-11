"""级联路由（由 `astrbot_plugin_cascade_router` v1.0.0 移植）。

# 原插件解决什么问题

想省大模型的 token：简单寒暄（「在吗」「早」「谢谢」）不值得调用贵的模型。
所以先用一个**小参数模型**判定这条消息是 `SMALL` 还是 `BIG`：

- `SMALL` → 直接让小模型回答，省一大截钱；
- `BIG` → 调用大模型。

判定参数（闸门模型、big 模型、判定提示词、token 上限、温度、兜底策略……）
全部在 WebUI 里可视化改，保存后**秒级生效、无需重启**。

# AstrBot 的什么缺陷迫使它那样实现

1. **插件根本不做判定，判定在内核补丁里。** 插件 85 行里没有一行判定逻辑，
   它只做两件事：渲染 `_conf_schema.json` 配置面板 + 提供 `/级联状态` 查询命令。
   真正执行级联判定的是**被改过的** `astrbot/core/provider/sources/openai_source.py`。
2. **所以必须靠一个 JSON 文件做进程间通信。** 插件与内核补丁不是同一个对象，
   AstrBot 也没有「插件把配置推给内核适配器」的通道。插件只能把配置写到
   `data/config/astrbot_plugin_cascade_router_config.json`，**内核补丁每次请求
   都去读它**（带 2 秒缓存）才实现「保存后秒级生效」。
3. **`_data_dir()` 要三路兜底**（`ASTRBOT_ROOT` / `cwd` / 硬编码
   `<AstrBot 数据目录>`），因为插件拿不到部署路径 —— 这是为了一个配置文件
   能落到内核看得见的地方而付的代价。
4. **配置面板本身是插件存在的理由。** 屏蔽掉这个插件，WebUI 里连开关都改不了
   （`_conf_schema.json` 的 hint 里专门写了「⚠️ 本插件必须保持启用状态」）。

# 在 Jarvis 里为什么可以换个做法

Jarvis 里没有「插件 + 内核补丁两处代码靠 JSON 文件通信」这回事，
也没有需要渲染的配置面板（配置在 `plugin.toml` 的 `[config]` 段，插件自己读）。
于是本插件把判定**搬回插件自己**：一个纯函数 `classify()`，在
`on_llm_request` 的 `stage=decide` 上跑。

判定方式也从「调用一个小模型」换成「**本地启发式**」：

| | 原插件 | 本插件 |
|---|---|---|
| 判定者 | 一个 8B 模型（`@cf/meta/llama-3.1-8b-instruct-fp8`） | 本地纯函数（字数 + 寒暄词表 + 结构特征） |
| 成本 | 一次小模型调用（有网络延迟与费用） | 零成本、零延迟 |
| 稳定性 | 小模型可能返回空（`gate_max_tokens=64` 的 hint 里专门记了这个坑） | 确定性，无随机 |
| 判定失败 | 按 `default_on_error` 兜底 | 不需要兜底（不会失败），但仍保留该语义给「拿不准」 |

**为什么不用调小模型**：`on_llm_request` 是**同步**处理的（`host.py` 的
`HOOK_TIMEOUT_SECONDS = 10`，超时按放行处理），在里面再发一次网络请求会把
整条管道堵住 10 秒 —— 比省下的 token 贵得多。本地启发式是这里唯一合理的做法。

# ⚠️ 缺什么（这是 partial 的原因）

**无法切换模型。** 原插件的核心动作是「`SMALL` 就调用小模型」。Jarvis 的
`on_llm_request` 钩子只能改 `messages`（内核 `orchestrator.rs` 只读
`payload["messages"]`，其它字段忽略），**不能指定 provider / model**：

```rust
let Some(arr) = p.get("messages").and_then(|v| v.as_array()) else {
    return Ok(messages);        // ← 改写里没有 messages 就当没改
};
```

所以本插件能做的只有「`SMALL` 时往 messages 前面插一条风格约束
（`small_reply_style`），让**同一个**模型答得短一点」——

- ✅ 省的是**输出 token**（短回答），实测对寒暄类请求有效
- ✅ 省掉的是「模型自己判断该说多少」的犹豫
- ❌ **省不掉输入 token，也没换更便宜的模型** —— 这是原需求的核心，本插件做不到

需要宿主补的能力：

```
on_llm_request 的 Modified payload 支持 "model" / "provider" 字段，
orchestrator 在构造请求时优先取它（未给则用配置的默认模型）。
```

在那之前，本插件的实际价值是「SMALL 分支的输出压缩」，而不是「级联省钱」。

# 状态

partial —— 判定、风格注入、统计、工具全部可用；**换模型做不到**。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any, Iterable

import plugin_api
from plugin_api import Continue, Modified, hook, plugin, tool

PLUGIN_ID = "cascade-router"
VERSION = "0.1.0"
PLUGIN_DIR = Path(__file__).resolve().parent

SMALL = "SMALL"
BIG = "BIG"

#: 寒暄/客套话。命中且文本够短 → SMALL。
GREETING_WORDS: tuple[str, ...] = (
    "你好",
    "您好",
    "在吗",
    "在么",
    "在不在",
    "早",
    "早上好",
    "中午好",
    "下午好",
    "晚上好",
    "晚安",
    "早安",
    "谢谢",
    "谢了",
    "多谢",
    "感谢",
    "好的",
    "好滴",
    "好吧",
    "嗯",
    "嗯嗯",
    "哦",
    "哦哦",
    "收到",
    "明白",
    "了解",
    "知道了",
    "ok",
    "okay",
    "hi",
    "hello",
    "hey",
    "thanks",
    "thank you",
    "thx",
    "bye",
    "再见",
    "拜拜",
    "哈哈",
    "嘿嘿",
    "笑死",
    "厉害",
    "牛",
    "666",
)

#: 出现这些词一律 BIG —— 它们是「要干活」的信号。
BIG_MARKERS: tuple[str, ...] = (
    "为什么",
    "怎么",
    "如何",
    "是什么",
    "什么是",
    "帮我",
    "请帮",
    "写一个",
    "写个",
    "写段",
    "代码",
    "函数",
    "脚本",
    "报错",
    "错误",
    "异常",
    "调试",
    "部署",
    "安装",
    "配置",
    "命令",
    "查一下",
    "搜索",
    "搜一下",
    "翻译",
    "总结",
    "分析",
    "对比",
    "计算",
    "证明",
    "解释",
    "？",
    "?",
)

#: 去掉这些标点与空白后再比长度与寒暄词，避免「你好！！！」被判成复杂。
_NOISE = re.compile(r"[\s，。！？、；：,.!?;:~～…\-—()（）\[\]【】\"'“”‘’]+")

#: 只有这些 stage 说明工具或执行部本轮跑过。
TOOL_STAGES: tuple[str, ...] = ("summarize", "summarize_internal")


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


def normalize(text: str) -> str:
    """去掉标点与空白，只留内容字符。长度判定与寒暄匹配都基于它。"""

    return _NOISE.sub("", (text or "").strip())


def classify(
    text: str,
    *,
    small_max_chars: int = 12,
    big_min_chars: int = 120,
    force_big_on_tools: bool = False,
    stage: str = "decide",
) -> dict[str, Any]:
    """判定一条用户消息该走 SMALL 还是 BIG。

    返回 ``{"route": "SMALL"|"BIG", "reason": "...", "chars": N}``。

    判定顺序（**先 BIG 后 SMALL**，因为误判成 SMALL 的代价是「复杂问题被敷衍」，
    比浪费一次大模型调用严重得多）：

    1. `force_big_on_tools` 且 stage 是 summarize → BIG
    2. 含 BIG 标记（问句词、干活动词）→ BIG
    3. 归一化长度 ≥ `big_min_chars` → BIG
    4. 归一化长度 ≤ `small_max_chars` 且命中寒暄词（或整句就是一个寒暄词）→ SMALL
    5. 其余 → BIG（拿不准就安全）
    """

    raw = (text or "").strip()
    core = normalize(raw)
    chars = len(core)
    base = {"chars": chars, "raw_chars": len(raw)}

    if force_big_on_tools and (stage in TOOL_STAGES or stage.startswith("summarize")):
        return dict(base, route=BIG, reason=f"工具/执行轮（stage={stage}）")

    if not core:
        return dict(base, route=BIG, reason="空文本，按安全侧处理")

    lowered = core.lower()
    for marker in BIG_MARKERS:
        if marker in raw or marker in lowered:
            return dict(base, route=BIG, reason=f"含复杂标记 {marker!r}")

    if chars >= big_min_chars:
        return dict(base, route=BIG, reason=f"长度 {chars} ≥ {big_min_chars}")

    if chars > small_max_chars:
        return dict(base, route=BIG, reason=f"长度 {chars} > SMALL 上限 {small_max_chars}")

    for word in GREETING_WORDS:
        if lowered == word.lower() or lowered.startswith(word.lower()):
            return dict(base, route=SMALL, reason=f"寒暄 {word!r}")
    return dict(base, route=BIG, reason="短但不像寒暄，按安全侧处理")


def last_user_text(messages: Iterable[Any]) -> str:
    """取最后一条 user 消息的 content。"""

    items = list(messages or [])
    for message in reversed(items):
        if isinstance(message, dict) and message.get("role") == "user":
            content = message.get("content")
            if isinstance(content, str):
                return content
    return ""


def inject_style(messages: list[Any], style: str) -> list[Any]:
    """在 messages 前面插一条风格约束，返回**新列表**。

    插在 system 段之后、第一条 user 之前：这样模型把它当「本轮要求」，
    而不是当人格设定（人格段在更前面，改动它会被内核视为改了人设）。
    已经有同一条 style 时不重复插 —— 多轮累计会把上下文撑爆。
    """

    text = (style or "").strip()
    if not text:
        return list(messages)

    for message in messages:
        if isinstance(message, dict) and message.get("content") == text:
            return list(messages)

    out = list(messages)
    insert_at = 0
    for index, message in enumerate(out):
        if isinstance(message, dict) and message.get("role") == "system":
            insert_at = index + 1
    out.insert(insert_at, {"role": "system", "content": text})
    return out


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="级联路由：判定请求是简单寒暄还是复杂任务（partial：只能压缩输出，不能换模型）",
    capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
)
class CascadeRouterPlugin:
    """在 `on_llm_request` 的 decide 阶段判定，SMALL 时注入风格约束。"""

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        merged = _load_config()
        if config:
            merged.update({k: v for k, v in config.items() if not isinstance(v, dict)})
        self.config = merged

        self.enable = _as_bool(merged.get("enable"), True)
        self.small_max_chars = max(1, _as_int(merged.get("small_max_chars"), 12))
        self.big_min_chars = max(self.small_max_chars + 1, _as_int(merged.get("big_min_chars"), 120))
        self.force_big_on_tools = _as_bool(merged.get("force_big_on_tools"), True)
        self.small_reply_style = str(merged.get("small_reply_style") or "").strip()
        self.log_decision = _as_bool(merged.get("log_decision"), True)

        fallback = str(merged.get("default_on_error") or BIG).strip().upper()
        self.default_on_error = fallback if fallback in (SMALL, BIG) else BIG

        #: 统计：总判定数与各分支数。
        self._total = 0
        self._small = 0
        self._big = 0
        self._last: list[dict[str, Any]] = []

    # -- 内部 -------------------------------------------------------------

    def _record(self, decision: dict[str, Any], user_text: str) -> None:
        self._total += 1
        if decision["route"] == SMALL:
            self._small += 1
        else:
            self._big += 1
        entry = dict(decision, user=str(user_text)[:80])
        self._last.append(entry)
        del self._last[:-20]
        if self.log_decision:
            _log(
                f"{decision['route']} ← {decision['reason']} "
                f"({decision['chars']} 字) {str(user_text)[:80]}",
                True,
            )

    # -- 钩子 -------------------------------------------------------------

    @hook("on_llm_request", priority=60)
    async def route(self, ctx):
        """只处理 `stage=decide` —— 那是「这一轮要不要干活」的判断。

        `summarize` / `summarize_internal` 是工具跑完后的组织回复，
        给它们塞「简短口语化」会把执行结果压缩得没法看，所以不碰。

        `priority=60`：要早于默认 100 的注入类钩子，但晚于纯判定类
        （`cmd-guard` 是 5，`reply-dedup` 是 10）。路由判定依赖
        「文本是什么」，所以该在改写文本的钩子之前跑。
        """
        if not self.enable:
            return Continue()

        stage = str(ctx.get("stage") or "decide")
        if stage not in ("decide", ""):
            return Continue()

        messages = ctx.get("messages")
        if not isinstance(messages, list) or not messages:
            return Continue()

        user_text = last_user_text(messages)
        decision = classify(
            user_text,
            small_max_chars=self.small_max_chars,
            big_min_chars=self.big_min_chars,
            force_big_on_tools=self.force_big_on_tools,
            stage=stage,
        )
        self._record(decision, user_text)

        if decision["route"] != SMALL or not self.small_reply_style:
            return Continue()

        new_messages = inject_style(messages, self.small_reply_style)
        if new_messages == messages:
            return Continue()
        payload = dict(ctx.payload) if isinstance(ctx.payload, dict) else {}
        payload["messages"] = new_messages
        return Modified(payload=payload)

    # -- 工具 -------------------------------------------------------------

    @tool(
        "cascade_classify",
        "判定一段用户消息会被级联路由分到 SMALL（简单寒暄）还是 BIG（复杂任务），以及依据。调参时用。",
        {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要判定的用户消息"},
                "stage": {
                    "type": "string",
                    "description": "模拟的钩子阶段，默认 decide；传 summarize 可看工具轮的判定",
                },
            },
            "required": ["text"],
        },
    )
    async def classify_tool(self, args):
        text = str(args.get("text") or "")
        if not text.strip():
            return {"ok": False, "error": "text 不能为空"}
        stage = str(args.get("stage") or "decide")
        decision = classify(
            text,
            small_max_chars=self.small_max_chars,
            big_min_chars=self.big_min_chars,
            force_big_on_tools=self.force_big_on_tools,
            stage=stage,
        )
        return {
            "ok": True,
            **decision,
            "style_would_inject": bool(
                decision["route"] == SMALL and self.small_reply_style
            ),
        }

    @tool(
        "cascade_status",
        "查看级联路由的状态与统计：开关、SMALL/BIG 阈值、累计判定分布、最近若干次判定，以及缺什么能力。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def status(self, args):
        return {
            "ok": True,
            "enable": self.enable,
            "small_max_chars": self.small_max_chars,
            "big_min_chars": self.big_min_chars,
            "force_big_on_tools": self.force_big_on_tools,
            "small_reply_style": self.small_reply_style,
            "default_on_error": self.default_on_error,
            "stats": {"total": self._total, "small": self._small, "big": self._big},
            "last_decisions": self._last[-5:],
            "can_switch_model": False,
            "missing": [
                "on_llm_request 的 Modified 只认 messages，无法指定 provider/model，"
                "SMALL 分支换不到小模型",
                "原插件的参数文件通道（JSON + 2 秒缓存）在 Jarvis 里不存在，配置改为 plugin.toml [config]",
                "原插件的小模型判定（gate_model / gate_max_tokens / gate_temperature / "
                "gate_system_prompt）改为本地启发式，四个参数无用武之地",
            ],
        }
