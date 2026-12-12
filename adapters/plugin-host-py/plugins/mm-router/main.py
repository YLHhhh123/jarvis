"""多模态临时路由（移植自 `多模态临时路由` v1.0.0）。

# 原插件解决什么问题

用户发一张图片，当前模型看不见。插件在 AstrBot 选好 provider **之后**把
provider 换成配置里的多模态模型，让这一轮用能看图的模型回答；
回复定稿后，再让多模态模型**给这张图写一段上下文描述**塞回 `req.contexts`，
这样后续几轮（哪怕换回纯文本模型）也「记得」那张图。切换后还会连续
`confirm_turns` 轮往 system prompt 里加一句提醒，让模型自己判断还需不需要视觉能力。

# AstrBot 的什么机制迫使它那样实现

1. **`event.set_extra("selected_provider", id)` 是唯一的换 provider 手段。**
   AstrBot 没有「临时改这一轮的模型」的 API，只有「在 provider 选择之前改
   extra」这一条路。所以必须挂 `event_message_type(ALL, priority=100)`
   抢在请求构造之前。
2. **`ProviderRequest` 是可变对象。** 图片 URL 不是自动带上的，得自己
   从消息段里抠 `url`/`file`/`path` 塞进 `req.image_urls`。
3. **「这个 provider 支不支持视觉」没有统一字段。** 原实现
   `_provider_supports_vision` 试了十来个属性名（`supports_multimodal` /
   `supports_vision` / `modalities` / `capabilities` / `metadata` …），
   还翻 `provider_config` / `config` 字典。这不是啰嗦，是不得不兼容。
4. **描述要写回 `req.contexts`**，且要打标记防重复（`mm_router_description_done`）。

# Jarvis 里换成什么

- **判定 + 路由决策是纯逻辑，完整实现**：
  - `is_image_segment()` / `collect_image_urls()` —— 抠图片地址；
  - `message_has_image()` —— 只看消息段，不看平台；
  - `provider_supports_vision()` —— 吃一个「能力描述 dict」，不是对象属性；
  - `decide_route()` —— 返回 `{"route": bool, "target": str, "reason": str}`；
  - `ConfirmWindow` —— 「接下来 N 轮加提醒」的计数器（按会话键，时钟无关）;
  - `build_describe_prompt()` —— 拼「给图片写描述」的 prompt；
  - `merge_description()` —— 把描述拼成一条 system 消息。
- **真路由走 `on_llm_request` 钩子**：返回 `Modified(payload={"model": ...})`。
  这正是 `PLUGIN-HOOKS.md` 里 v4 的「本轮模型参数覆盖」——
  **只影响这一轮，不碰全局配置**。比原插件改 `event.extra` 干净得多。
- **provider 能力表由调用方给**：宿主没有「列 provider 及其能力」的动作，
  所以能力信息通过配置或工具参数传入。

# 状态

**partial**

| 需要的能力 | 现状 |
|---|---|
| 本轮换模型 | ✅ 钩子 `Modified{model}`（协议 v4 原生支持） |
| 列 provider / 查能力 | ❌ 宿主没有 → 能力表由配置给 |
| 主动调多模态模型写图片描述 | ❌ `llm.generate` 缺 → 返回 prompt 给内核 |

**为什么标 partial 而不是 complete**：路由决策与钩子下发都是真的能用的
（`on_llm_request` 真的会让内核换模型），但「让多模态模型看图写描述」这一步
必须插件自己调模型，宿主没有这个能力。缺的就是那一步。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

import plugin_api
from plugin_api import Continue, Modified, hook, plugin, tool

PLUGIN_ID = "mm-router"
VERSION = "1.0.0"

#: 本插件不调平台动作 —— 它只改本轮的模型参数。
REQUIRED_ACTIONS: tuple[str, ...] = ()

MISSING_ACTIONS: tuple[str, ...] = (
    "host.list_providers",   # 列 provider 及能力
    "llm.generate",          # 插件主动调多模态模型写图片描述
)

#: 确认窗口的默认轮数（与原插件 `confirm_turns` 默认值一致）。
DEFAULT_CONFIRM_TURNS = 3

#: 确认提示词（原插件 `CONFIRM_PROMPT`）。
CONFIRM_PROMPT = (
    "你正在处于多模态路由确认窗口中。回复前请先在内部判断当前请求、"
    "最近上下文和可见图片是否仍需要视觉/多模态模型能力；如果当前模型"
    "不足以处理，请明确提醒需要切换到多模态模型。不要向用户暴露插件实现细节。"
)

#: 图片描述的系统提示词（原插件 `IMAGE_DESCRIPTION_SYSTEM_PROMPT`）。
IMAGE_DESCRIPTION_SYSTEM_PROMPT = (
    "你负责为对话上下文生成图片语义描述。请结合已有对话上下文、用户本轮文本"
    "和图片内容，输出一段给后续语言模型阅读的中文描述。要求：只描述图片中"
    "与当前对话可能相关的事实、文字、对象、场景、关系和关键信息；不要回答"
    "用户的问题；不要编造看不见的细节；不要输出标题或解释。"
)

#: 描述长度上限（原插件截断到 1200）。
MAX_DESCRIPTION_CHARS = 1200
#: 描述写回 contexts 时的前缀。
DESCRIPTION_PREFIX = "[由多模态模型生成的图片上下文描述，供后续对话参考]"

#: 「这个 provider 支持视觉」的可能字段名。原实现试过的那一批。
VISION_FLAG_KEYS: tuple[str, ...] = (
    "supports_multimodal",
    "support_multimodal",
    "is_multimodal",
    "supports_vision",
    "support_vision",
    "supports_image",
    "support_image",
)
#: 值里出现这些词就算支持视觉。
VISION_TEXT_TOKENS: tuple[str, ...] = ("vision", "image", "multimodal", "multi-modal", "vl")

#: 图片消息段的类型名。
IMAGE_KINDS: frozenset[str] = frozenset({"image", "Image"})


# ---------------------------------------------------------------------------
# 图片识别
# ---------------------------------------------------------------------------


def is_image_segment(segment: Any) -> bool:
    """这一条消息段是不是图片。

    两种形态都认：OneBot 的 ``{"type": "image", "data": {...}}``，
    以及只有 ``type`` 的裸对象。类型名大小写不敏感。
    """
    if isinstance(segment, Mapping):
        return str(segment.get("type") or "") in IMAGE_KINDS
    name = str(getattr(segment, "type", "") or "")
    if name in IMAGE_KINDS:
        return True
    return type(segment).__name__ in IMAGE_KINDS


def message_has_image(segments: Iterable[Any] | None) -> bool:
    """消息里有没有图片。"""
    if not segments:
        return False
    return any(is_image_segment(segment) for segment in segments)


def collect_image_urls(segments: Iterable[Any] | None) -> list[str]:
    """抠出图片地址，去重保序。

    依次试 ``url`` / ``file`` / ``path`` —— 原实现也是这个顺序，因为
    不同适配器填的字段不一样（aiocqhttp 常给 url，QQ 官方给 file）。
    """
    if not segments:
        return []
    urls: list[str] = []
    for segment in segments:
        if not is_image_segment(segment):
            continue
        if isinstance(segment, Mapping):
            raw = segment.get("data")
            data = raw if isinstance(raw, Mapping) else segment
            candidates = [data.get("url"), data.get("file"), data.get("path")]
        else:
            candidates = [
                getattr(segment, "url", None),
                getattr(segment, "file", None),
                getattr(segment, "path", None),
            ]
        for value in candidates:
            text = str(value or "").strip()
            if text:
                if text not in urls:
                    urls.append(text)
                break
    return urls


# ---------------------------------------------------------------------------
# provider 能力
# ---------------------------------------------------------------------------


def _mentions_vision(value: str) -> bool:
    text = str(value or "").lower()
    return any(token in text for token in VISION_TEXT_TOKENS)


def _dict_supports_vision(value: Mapping[Any, Any]) -> bool:
    """一个能力字典算不算「支持视觉」。"""
    for key, item in value.items():
        key_text = str(key).lower()
        if any(token in key_text for token in ("vision", "image", "multimodal")):
            if item is True:
                return True
            if isinstance(item, str) and item.lower() not in ("false", "0", "no", ""):
                return True
            if isinstance(item, (list, tuple, set, dict)) and item:
                return True
        if _mentions_vision(str(item)):
            return True
    return False


def provider_supports_vision(
    descriptor: Mapping[str, Any] | None,
    *,
    vision_ids: Iterable[str] = (),
) -> bool:
    """判断一个 provider 支不支持视觉。

    Args:
        descriptor: provider 的能力描述，形如
            ``{"id": "gpt-4o", "modalities": ["text", "image"], "supports_vision": True}``。
        vision_ids: 配置里明确声明「这些 id 支持视觉」的白名单。

    判定顺序（与原实现的优先级一致）：

    1. id 在 ``vision_ids`` 里 → 支持；
    2. ``modalities`` 里含 ``"image"`` → 支持；
    3. 任一视觉标志字段为真 / 文本提到 vision → 支持；
    4. 否则不支持。

    ``descriptor`` 为空 → ``False``（不知道就不路由，保守）。
    """
    if not isinstance(descriptor, Mapping) or not descriptor:
        return False

    provider_id = str(descriptor.get("id") or descriptor.get("provider_id") or "").strip()
    if provider_id and provider_id in {str(item) for item in vision_ids}:
        return True

    modalities = descriptor.get("modalities")
    if isinstance(modalities, (list, tuple, set)):
        if any(str(item).lower() == "image" for item in modalities):
            return True

    for key in VISION_FLAG_KEYS:
        if key not in descriptor:
            continue
        value = descriptor.get(key)
        if value is True:
            return True
        if isinstance(value, str) and value.strip().lower() not in ("false", "0", "no", "none", ""):
            return True
        if isinstance(value, (list, tuple, set)) and any(
            _mentions_vision(str(item)) for item in value
        ):
            return True
        if isinstance(value, Mapping) and _dict_supports_vision(value):
            return True

    for key in ("capabilities", "model_capabilities", "metadata", "meta", "provider_config", "config"):
        value = descriptor.get(key)
        if isinstance(value, Mapping) and _dict_supports_vision(value):
            return True
        if isinstance(value, (list, tuple, set)) and any(
            _mentions_vision(str(item)) for item in value
        ):
            return True
        if isinstance(value, str) and _mentions_vision(value):
            return True

    return False


def describe_provider(descriptor: Mapping[str, Any] | None, *, vision_ids: Iterable[str] = ()) -> dict[str, Any]:
    """给一个 provider 的描述做一份「本插件怎么看他」的摘要。"""
    data = descriptor if isinstance(descriptor, Mapping) else {}
    return {
        "id": str(data.get("id") or data.get("provider_id") or ""),
        "name": str(data.get("name") or data.get("display_name") or ""),
        "supports_vision": provider_supports_vision(data, vision_ids=vision_ids),
        "modalities": list(data.get("modalities") or []) if isinstance(data.get("modalities"), (list, tuple)) else [],
    }


# ---------------------------------------------------------------------------
# 路由决策
# ---------------------------------------------------------------------------


def decide_route(
    *,
    has_image: bool,
    current_id: str = "",
    target_id: str = "",
    current_supports_vision: bool = False,
) -> dict[str, Any]:
    """决定这一轮要不要换模型。

    Returns:
        ``{"route": bool, "target": str, "reason": str}``。

    四道闸（与原实现逐条对应）：

    1. 没有图片 → 不路由（`no_image`）；
    2. 没配目标 → 不路由（`no_target`）；
    3. 当前就是目标 → 不路由（`already_target`）；
    4. 当前已支持视觉 → 不路由（`already_vision`）；
    5. 否则路由（`routed`）。
    """
    if not has_image:
        return {"route": False, "target": "", "reason": "no_image"}
    target = str(target_id or "").strip()
    if not target:
        return {"route": False, "target": "", "reason": "no_target"}
    current = str(current_id or "").strip()
    if current and current == target:
        return {"route": False, "target": target, "reason": "already_target"}
    if current_supports_vision:
        return {"route": False, "target": target, "reason": "already_vision"}
    return {"route": True, "target": target, "reason": "routed"}


@dataclass
class ConfirmWindow:
    """「切换后连续 N 轮加提醒」的计数器。

    原插件用 `self._confirm_remaining[session_key] = confirm_turns`，
    每次 `on_llm_request` 时减一。这里做成对象，逻辑可测。
    """

    turns: int = DEFAULT_CONFIRM_TURNS
    remaining: dict[str, int] = field(default_factory=dict)

    def open(self, key: str) -> int:
        """开一个窗口，返回这个窗口的轮数。"""
        count = max(1, int(self.turns))
        self.remaining[str(key)] = count
        return count

    def consume(self, key: str) -> bool:
        """这轮要不要加提醒。**消费**一次（减一）。"""
        session = str(key)
        left = int(self.remaining.get(session, 0) or 0)
        if left <= 0:
            self.remaining.pop(session, None)
            return False
        left -= 1
        if left > 0:
            self.remaining[session] = left
        else:
            self.remaining.pop(session, None)
        return True

    def left(self, key: str) -> int:
        return int(self.remaining.get(str(key), 0) or 0)

    def close(self, key: str) -> bool:
        return self.remaining.pop(str(key), None) is not None

    def clear(self) -> None:
        self.remaining.clear()


# ---------------------------------------------------------------------------
# 图片描述
# ---------------------------------------------------------------------------


def build_describe_prompt(
    *, user_text: str = "", contexts: Sequence[Mapping[str, Any]] = (), image_urls: Sequence[str] = ()
) -> dict[str, Any]:
    """拼「给图片写上下文描述」的请求。

    Returns:
        ``{"system", "user", "image_urls", "contexts"}``。宿主没有主动调模型，
        所以这份结构交给内核去执行。
    """
    text = str(user_text or "").strip() or "[图片]"
    user = (
        "请为本轮用户图片生成一段上下文描述。\n\n"
        f"用户本轮文本：{text}\n\n"
        "输出限制：120-300 字；只输出描述正文。"
    )
    return {
        "system": IMAGE_DESCRIPTION_SYSTEM_PROMPT,
        "user": user,
        "image_urls": [str(url) for url in image_urls if str(url).strip()],
        "contexts": [dict(item) for item in contexts if isinstance(item, Mapping)],
        "max_chars": MAX_DESCRIPTION_CHARS,
        "frame": "as_system_message",
    }


def merge_description(description: str, *, limit: int = MAX_DESCRIPTION_CHARS) -> dict[str, Any] | None:
    """把模型生成的描述包装成一条 system 消息。

    Returns:
        ``{"role": "system", "content": "..."}``；描述为空返回 ``None``。
    """
    body = str(description or "").strip()
    if not body:
        return None
    if limit > 0 and len(body) > limit:
        body = body[:limit]
    return {
        "role": "system",
        "content": f"{DESCRIPTION_PREFIX}\n{body}",
    }


def should_describe(
    *, routed: bool, described: bool, has_image: bool, role: str = "assistant"
) -> bool:
    """要不要给这一轮的图片写描述。

    四个条件全满足才写（原插件 `_should_describe_image`）：

    1. 这一轮确实路由过（`routed`）；
    2. 还没写过（`described` 为假，防重复）；
    3. 消息里有图片；
    4. 回复的角色是 assistant。
    """
    return bool(routed and not described and has_image and role == "assistant")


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


def _as_set(raw: Any) -> set[str]:
    if isinstance(raw, str):
        return {item.strip() for item in raw.split(",") if item.strip()}
    if isinstance(raw, (list, tuple, set)):
        return {str(item).strip() for item in raw if str(item).strip()}
    return set()


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="多模态临时路由：见到图片就把本轮换成多模态模型（钩子下发，不改全局）",
    capabilities=[plugin_api.CAP_TOOLS, plugin_api.CAP_HOOKS],
)
class MultimodalRouterPlugin:
    """多模态路由。"""

    def __init__(self) -> None:
        config = _load_config()
        self.target_id = str(config.get("target_provider_id") or "").strip()
        self.vision_ids = _as_set(config.get("vision_provider_ids"))
        self.confirm_turns = int(config.get("confirm_turns", DEFAULT_CONFIRM_TURNS) or DEFAULT_CONFIRM_TURNS)
        self.enabled = bool(config.get("enabled", True))
        self.confirm = ConfirmWindow(turns=self.confirm_turns)
        #: 会话键 → 本轮是否被路由（供 on_llm_response 侧读取；钩子本身无状态）。
        self._routed: dict[str, bool] = {}
        #: 会话键 → 已写过描述。
        self._described: dict[str, bool] = {}

    # -- 内部 -----------------------------------------------------------

    @staticmethod
    def _session_key(payload: Mapping[str, Any]) -> str:
        ident = payload.get("ident")
        if isinstance(ident, Mapping):
            for key in ("session_id", "sender_id"):
                value = ident.get(key)
                if value:
                    return str(value)
        return str(payload.get("session_id") or "default")

    # -- 钩子 -----------------------------------------------------------

    @hook("on_llm_request", priority=20)
    async def route_model(self, ctx):
        """这一轮要画图吗？要就把本轮模型换成多模态的。

        `priority=20`：比 `model-switch`（30）更靠前 —— 图片是比用户偏好更强的
        前置条件（用户设了小模型，但这轮有图，仍然得用能看图的）。

        返回 `Modified(payload={"model": target})`。协议 v4 明确「只影响这一轮」，
        不碰全局配置 —— 这正好是原插件想达到的效果，而且更安全。
        """
        if not self.enabled:
            return Continue()
        payload = ctx.payload if isinstance(ctx.payload, Mapping) else {}
        session = self._session_key(payload)

        # 有图片才路由。图片信息由调用方放进 payload：`image_urls` 或 `has_image`。
        has_image = bool(payload.get("has_image")) or bool(payload.get("image_urls"))
        if not has_image:
            self._routed.pop(session, None)
            return Continue()

        current_id = str(payload.get("model") or payload.get("current_provider_id") or "")
        current_vision = provider_supports_vision(
            payload.get("current_provider")
            if isinstance(payload.get("current_provider"), Mapping)
            else {"id": current_id},
            vision_ids=self.vision_ids,
        )
        decision = decide_route(
            has_image=True,
            current_id=current_id,
            target_id=self.target_id,
            current_supports_vision=current_vision,
        )
        if not decision["route"]:
            self._routed.pop(session, None)
            return Continue()

        self._routed[session] = True
        self._described.pop(session, None)
        self.confirm.open(session)
        return Modified(payload={"model": decision["target"]})

    @hook("on_llm_request", priority=21)
    async def append_confirm_hint(self, ctx):
        """路由之后的那几轮，往 system prompt 里加一句「随时判断还需不需要视觉」。

        `priority=21` 紧跟在 `route_model` 后面，所以它看到的是同一个 payload。
        两个钩子分开写是为了：路由只在有图的那一轮发生，**提醒要跨轮**。
        """
        if not self.enabled:
            return Continue()
        payload = ctx.payload if isinstance(ctx.payload, Mapping) else {}
        session = self._session_key(payload)
        if not self.confirm.consume(session):
            return Continue()
        return Modified(payload={"system_append": CONFIRM_PROMPT})

    # -- 工具 -----------------------------------------------------------

    @tool(
        "mm_decide",
        "判断一轮对话要不要路由到多模态模型。只决策，不改任何东西。"
        "has_image 表示这轮有没有图片；current_provider 是当前 provider 的能力描述。",
        {
            "type": "object",
            "properties": {
                "has_image": {"type": "boolean", "description": "这轮有没有图片"},
                "current_id": {"type": "string", "description": "当前 provider id"},
                "target_id": {"type": "string", "description": "目标多模态 provider id；留空用配置"},
                "current_provider": {
                    "type": "object",
                    "description": "当前 provider 的能力描述（id / modalities / supports_vision …）",
                },
            },
            "required": ["has_image"],
        },
    )
    async def mm_decide(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        descriptor = args.get("current_provider")
        current_id = str(args.get("current_id") or "")
        if isinstance(descriptor, Mapping) and not current_id:
            current_id = str(descriptor.get("id") or "")
        vision = provider_supports_vision(
            descriptor if isinstance(descriptor, Mapping) else {"id": current_id},
            vision_ids=self.vision_ids,
        )
        decision = decide_route(
            has_image=bool(args.get("has_image")),
            current_id=current_id,
            target_id=str(args.get("target_id") or self.target_id),
            current_supports_vision=vision,
        )
        return {
            "ok": True,
            **decision,
            "current_supports_vision": vision,
            "vision_ids": sorted(self.vision_ids),
        }

    @tool(
        "mm_extract_images",
        "从消息段里抠出图片地址。用户说「这张图里是什么」而你没拿到图时用它确认。",
        {
            "type": "object",
            "properties": {
                "segments": {"type": "array", "items": {}, "description": "消息段列表"},
            },
            "required": ["segments"],
        },
    )
    async def mm_extract_images(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        segments = args.get("segments")
        if not isinstance(segments, list):
            return {"ok": False, "error": "segments 必须是列表"}
        urls = collect_image_urls(segments)
        return {
            "ok": True,
            "has_image": message_has_image(segments),
            "count": len(urls),
            "image_urls": urls,
        }

    @tool(
        "mm_describe_prompt",
        "拼「给图片写上下文描述」的请求（不调模型）。宿主没有主动调模型的能力。",
        {
            "type": "object",
            "properties": {
                "user_text": {"type": "string", "description": "用户本轮文本"},
                "image_urls": {"type": "array", "items": {"type": "string"}},
                "contexts": {"type": "array", "items": {}},
            },
            "required": ["image_urls"],
        },
    )
    async def mm_describe_prompt(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        urls = [str(item) for item in (args.get("image_urls") or []) if str(item).strip()]
        if not urls:
            return {"ok": False, "error": "image_urls 不能为空：没有图就没有可描述的东西"}
        prompt = build_describe_prompt(
            user_text=str(args.get("user_text") or ""),
            contexts=args.get("contexts") if isinstance(args.get("contexts"), list) else (),
            image_urls=urls,
        )
        return {
            "ok": True,
            "prompt": prompt,
            "note": "把 prompt 交给内核调多模态模型，再用 mm_merge_description 包成 system 消息。",
            "missing": ["llm.generate"],
        }

    @tool(
        "mm_merge_description",
        "把模型生成的图片描述包装成一条 system 消息，供写回 contexts。",
        {
            "type": "object",
            "properties": {"description": {"type": "string"}},
            "required": ["description"],
        },
    )
    async def mm_merge_description(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        message = merge_description(str(args.get("description") or ""))
        if message is None:
            return {"ok": False, "error": "描述为空，没有可写回的内容"}
        return {"ok": True, "message": message}

    @tool(
        "mm_provider_support",
        "判断一个 provider 是否支持视觉（吃能力描述 dict，不看对象属性）。",
        {
            "type": "object",
            "properties": {
                "provider": {"type": "object", "description": "provider 能力描述"},
            },
            "required": ["provider"],
        },
    )
    async def mm_provider_support(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        descriptor = args.get("provider")
        if not isinstance(descriptor, Mapping):
            return {"ok": False, "error": "provider 必须是对象"}
        return {"ok": True, **describe_provider(descriptor, vision_ids=self.vision_ids)}

    @tool(
        "mm_confirm_state",
        "查/改「路由后还差几轮提醒」的窗口状态。",
        {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "会话 id"},
                "open": {"type": "boolean", "description": "true 表示重新开一个窗口"},
            },
            "required": ["session_id"],
        },
    )
    async def mm_confirm_state(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        session = str(args.get("session_id") or "").strip()
        if not session:
            return {"ok": False, "error": "session_id 不能为空"}
        if bool(args.get("open")):
            count = self.confirm.open(session)
            return {"ok": True, "opened": count, "left": self.confirm.left(session)}
        return {
            "ok": True,
            "left": self.confirm.left(session),
            "turns": self.confirm.turns,
        }

    @tool(
        "mm_capabilities",
        "查多模态路由的能力边界：配了什么、缺什么。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def mm_capabilities(self, args: Mapping[str, Any] | None = None):
        return {
            "ok": True,
            "required_actions": list(REQUIRED_ACTIONS),
            "unimplemented_actions": list(MISSING_ACTIONS),
            "enabled": self.enabled,
            "target_provider_id": self.target_id,
            "vision_provider_ids": sorted(self.vision_ids),
            "confirm_turns": self.confirm_turns,
            "note": (
                "路由由 on_llm_request 钩子的 Modified{model} 下发 —— 协议 v4 保证"
                "只影响这一轮，不碰全局配置。缺的是「列 provider 能力」与"
                "「插件主动调模型写图片描述」两步。"
            ),
        }
