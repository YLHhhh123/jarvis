"""指令免打扰（由 `astrbot_plugin_cmd_llm_guard` v1.0.0 移植）。

# 原插件解决什么问题

命令消息执行完，用户还会额外收到一段莫名其妙的 AI 回复：

    [1] （命令自己的回复，例如一张抽卡结果图）
    [2] 抱歉，我不太明白你的意思……

原插件把这类「命令执行完又走一遍默认 LLM」的行为堵住。

# AstrBot 的什么缺陷迫使它那样实现

内核 `pipeline/process_stage/stage.py` 第 56–66 行：

    if not event._has_send_oper and event.is_at_or_wake_command and not event.call_llm:
        if (event.get_result() and not event.is_stopped()) or not event.get_result():
            async for _ in self.agent_sub_stage.process(event):   # ← 默认 LLM 请求
                yield

`event._has_send_oper` **只在 `event.send()` / `event.send_streaming()` 被调用时**
置位（`astr_message_event.py` 第 495 行）。命令处理器若用
`bot.api.call_action("send_group_msg", ...)` **直发**消息（典型场景：需要拿
`message_id` 做后续关联，比如给消息贴表情点赞），该标志不会置位 → 内核认为
「这条命令什么都没输出」→ 把命令文本（唤醒前缀已剥离）当普通消息再走一次 AI。

所以原插件必须在 `OnLLMRequestEvent` 上兜底，且只能靠
`event.get_extra("activated_handlers")` 里有没有 `CommandFilter` /
`CommandGroupFilter` 来反推「这条消息命中过命令」——**它拿不到「这是命令」这个
事实本身，只能从「哪些处理器被激活」侧证**。README 里还专门记了一条坑：
不能用 `provider_request` extra 判断，因为部分插件对每条消息都返回
`ProviderRequest`，ProcessStage 无条件写入，用它放行会让插件恒不生效。

# 在 Jarvis 里为什么可以换个做法

**Jarvis 没有那套 pipeline，也没有「命令」这个概念。** 内核只有「一轮对话」：
`on_turn_begin` → `decide` → 工具/执行 → `summarize` → `on_llm_response`。
没有 `_has_send_oper`，没有 `activated_handlers`，不会「命令执行完再走一遍 AI」。

所以移植的不是那套补丁，而是**意图**：一条看起来是指令的消息，不该被当作
「用户在跟 AI 说话」而花掉一整轮模型调用。判定依据从「哪些过滤器被激活」
换成「**文本本身长什么样**」——`/抽卡`、`!签到`、`#help` 这类首字符是前缀的
消息，以及可配置的已知指令名清单。

钩子位置也从 `on_llm_request` 提前到 `on_turn_begin`：
`orchestrator.rs` 里 `on_turn_begin` 的 `Blocked` 会**直接返回、一次模型都不调**，
比等到请求构造完再拦省得多。`on_llm_request` 上仍挂一份兜底，
防止别的钩子把 `user_text` 改写成指令形态（或换了个入口进到请求阶段）。

# 能力差异（这是 partial 的两个原因）

1. **Jarvis 没有指令注册表与指令分发器。** 原插件拦下是因为「命令处理器已经
   回复过了」；Jarvis 里没有谁会去执行 `/抽卡`，本插件拦下之后**没有任何东西
   承接这条消息**。它的实际作用是「别让指令文本污染对话、别花这一轮的钱」，
   不是「让指令正常工作」。要真正支持指令，需要宿主补一层
   `command_registry`（注册 → 匹配 → 分发 → 回复），本插件没有假装它有。
2. **内核的 `Blocked` 无法做到静默。** `orchestrator.rs` 里：

       let reply = if reason.trim().is_empty() {
           "（本轮已被拦下）".to_string()      // ← 空 reason 会被替换成这句
       } else { reason };

   也就是说 `Blocked(reason="")` **不是静默**，用户会看到「（本轮已被拦下）」。
   原插件在 `blocked_reply` 留空时是真静默（`event.stop_event()`，不发消息）。
   Jarvis 侧只能靠「配一句得体的话」逼近，所以 `blocked_reply` 的默认值是一句
   人话而不是空串。

# 状态

partial —— 指令识别、白名单、两级拦截、工具全部可用；
缺「指令分发器」与「静默拦截」，两者都依赖宿主/内核改动，见 README。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

import plugin_api
from plugin_api import Blocked, Continue, hook, plugin, tool

PLUGIN_ID = "cmd-guard"
VERSION = "0.1.0"
PLUGIN_DIR = Path(__file__).resolve().parent

#: 默认前缀。全角写法一并给上 —— 中文输入法下很容易打出全角斜杠。
DEFAULT_PREFIXES: tuple[str, ...] = ("/", "!", "#", "／", "！", "＃")

#: 拦下时的默认话术。
#:
#: 为什么不给空串：`orchestrator.rs` 会把空 `reason` 替换成
#: 「（本轮已被拦下）」，那对用户是句莫名其妙的话。给一句能自解释的更好。
DEFAULT_BLOCKED_REPLY = "这条看起来是指令，我这边没有对应的指令处理器，就不插话了。"

#: 指令名允许的字符。中文指令名（「抽卡」「点歌」）也要过。
_NAME_CHARS = re.compile(r"[0-9A-Za-z_\u4e00-\u9fff\-]+")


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


def parse_list(raw: Any) -> list[str]:
    """把 list、或「逗号/顿号/分号/换行分隔的文本」统一解析成字符串列表。

    原插件 `_parse_list` 的同一套分隔符（`[\\n,，、;；]+`），保留是为了
    让从 AstrBot 配置迁移过来的值不用改。
    """
    if isinstance(raw, (list, tuple, set)):
        items = [str(x) for x in raw]
    else:
        items = re.split(r"[\n,，、;；]+", str(raw or ""))
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = item.strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def detect_command(
    text: str,
    *,
    prefixes: tuple[str, ...] | list[str] = DEFAULT_PREFIXES,
    command_names: tuple[str, ...] | list[str] = (),
) -> dict[str, Any] | None:
    """判定一段用户文本是不是指令。命中返回 ``{"name","prefix","source"}``。

    ``source`` 说明判定依据：

    - ``prefix``：首字符是配置的前缀（`/抽卡` → name=`抽卡`）
    - ``name``：无前缀，但首词在已知指令名清单里（`抽卡 10连` → name=`抽卡`）

    两条判据都不看长度、不看参数 —— 原插件也只看「有没有命令命中」。
    """

    raw = (text or "").strip()
    if not raw or len(raw) > 4000:
        # 超长文本不当指令：它更可能是一段正文，误拦代价比漏拦大。
        return None

    prefix_set = tuple(p for p in (prefixes or ()) if p)
    for prefix in prefix_set:
        if raw.startswith(prefix):
            rest = raw[len(prefix):].lstrip()
            match = _NAME_CHARS.match(rest)
            if not match:
                # 光一个 `/` 什么都没跟：当普通消息，别拦。
                return None
            return {"name": match.group(0), "prefix": prefix, "source": "prefix"}

    names = {str(n).strip() for n in (command_names or ()) if str(n).strip()}
    if names:
        head = raw.split()[0] if raw.split() else ""
        if head in names:
            return {"name": head, "prefix": "", "source": "name"}
    return None


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="指令免打扰：指令消息不进入 LLM 请求（partial：宿主无指令分发器、内核不支持静默拦截）",
    capabilities=[plugin_api.CAP_HOOKS, plugin_api.CAP_TOOLS],
)
class CmdGuardPlugin:
    """两级拦截：`on_turn_begin` 省整轮，`on_llm_request` 兜底。"""

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        merged = _load_config()
        if config:
            merged.update({k: v for k, v in config.items() if not isinstance(v, dict)})
        self.config = merged

        self.enabled = _as_bool(merged.get("enabled"), True)
        self.log_blocked = _as_bool(merged.get("log_blocked"), True)

        prefixes = parse_list(merged.get("prefixes"))
        self.prefixes: tuple[str, ...] = tuple(prefixes) if prefixes else DEFAULT_PREFIXES
        self.command_names: tuple[str, ...] = tuple(parse_list(merged.get("command_names")))
        self.whitelist: set[str] = set(parse_list(merged.get("whitelist_commands")))

        reply = str(merged.get("blocked_reply") or "").strip()
        #: 空值不能原样交给内核 —— 它会把空 reason 换成「（本轮已被拦下）」。
        self.blocked_reply = reply or DEFAULT_BLOCKED_REPLY
        #: 用户配了空串时记一笔，README/状态里如实说「你要的静默做不到」。
        self.silent_requested = not reply

        #: 累计拦截次数与最近一次判定，供工具查询。
        self._hits = 0
        self._last: dict[str, Any] = {}

    # -- 内部 -------------------------------------------------------------

    def _extract_text(self, ctx) -> tuple[str, str]:
        """从钩子 payload 里取用户文本，返回 ``(文本, 来源字段)``。

        `on_turn_begin` 的 payload 是 `{"user_text": ...}`；
        `on_llm_request` 的 payload 是 `{"messages": [...], "stage": ...}`，
        没有 `user_text`，只能从最后一条 user 消息里取。
        """
        user_text = ctx.get("user_text")
        if isinstance(user_text, str) and user_text.strip():
            return user_text, "user_text"

        messages = ctx.get("messages")
        if isinstance(messages, list):
            for message in reversed(messages):
                if isinstance(message, dict) and message.get("role") == "user":
                    content = message.get("content")
                    if isinstance(content, str):
                        return content, "messages"
        return "", ""

    def _judge(self, text: str) -> tuple[dict[str, Any] | None, str]:
        """判定一段文本。返回 ``(命中信息或 None, 不拦的原因)``。

        不拦的原因单独返回，是为了让日志/状态能说清「为什么没拦」——
        只在拦下时记日志的话，误放行会完全静默。
        """

        hit = detect_command(text, prefixes=self.prefixes, command_names=self.command_names)
        if hit is None:
            return None, "看起来不是指令"
        if self.whitelist and hit["name"] in self.whitelist:
            return None, f"指令 {hit['name']} 在白名单里，放行"
        return hit, ""

    def _block(self, hit: dict[str, Any], phase: str) -> Blocked:
        self._hits += 1
        self._last = dict(hit, phase=phase)
        if self.log_blocked:
            _log(
                f"拦下指令 {hit['name']!r}（依据={hit['source']}，阶段={phase}），"
                f"累计 {self._hits} 次",
                True,
            )
        return Blocked(reason=self.blocked_reply)

    # -- 钩子 -------------------------------------------------------------

    @hook("on_turn_begin", priority=5)
    async def guard_turn(self, ctx):
        """第一级：一轮刚开始就拦下，内核一次模型都不调。

        `priority=5` 比默认 100 靠前很多：指令判定是**最便宜**的一道闸
        （几次字符串比较），该排在人格注入、上下文拼接这些重活之前。
        """
        if not self.enabled:
            return Continue()

        text, origin = self._extract_text(ctx)
        if not text.strip():
            return Continue()

        hit, why = self._judge(text)
        if hit is None:
            _log(f"放行（{why}）origin={origin}", False)
            return Continue()
        return self._block(hit, "turn_begin")

    @hook("on_llm_request", priority=5)
    async def guard_request(self, ctx):
        """第二级：请求已构造，兜底。

        存在意义：`on_turn_begin` 拿到的是**原始** `user_text`，但前面的
        钩子可能把它改写成指令形态；另外换入口（如 OpenAI 兼容层）进来的
        请求也只经过 `on_llm_request`。两级都挂，任一级失效另一级兜住 ——
        这正是原插件「waiting + request 双钩子」的同一考虑。
        """
        if not self.enabled:
            return Continue()

        text, origin = self._extract_text(ctx)
        if not text.strip():
            return Continue()

        hit, why = self._judge(text)
        if hit is None:
            _log(f"放行（{why}）origin={origin}", False)
            return Continue()
        return self._block(hit, "llm_request")

    # -- 工具 -------------------------------------------------------------

    @tool(
        "cmd_guard_check",
        "判定一段文本会不会被当成指令拦下。想知道「这句话会不会被 cmd-guard 挡掉」时用它。",
        {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要判定的文本，例如 /抽卡"},
            },
            "required": ["text"],
        },
    )
    async def check(self, args):
        text = str(args.get("text") or "")
        if not text.strip():
            return {"ok": False, "error": "text 不能为空"}
        hit, why = self._judge(text)
        return {
            "ok": True,
            "blocked": hit is not None,
            "match": hit or {},
            "reason": why or "命中，会被拦下",
            "reply": self.blocked_reply if hit else "",
        }

    @tool(
        "cmd_guard_status",
        "查看指令免打扰插件的状态：开关、前缀、已知指令名、白名单、累计拦截次数、最近一次判定。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def status(self, args):
        return {
            "ok": True,
            "enabled": self.enabled,
            "prefixes": list(self.prefixes),
            "command_names": list(self.command_names),
            "whitelist": sorted(self.whitelist),
            "blocked_reply": self.blocked_reply,
            "silent_requested": self.silent_requested,
            "silent_supported": False,
            "missing": [
                "宿主缺少指令分发器（command_registry）：拦下后没有东西承接这条消息",
                "内核 Blocked(reason=\"\") 会被替换成「（本轮已被拦下）」，无法静默",
            ],
            "hits": self._hits,
            "last": self._last,
        }
