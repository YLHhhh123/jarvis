"""上下文注入管线 —— 阶段表、作用域解析、注入原语。

这个模块只放**框架**，不含任何业务阶段。六个阶段的实现在 ``stage_impl.py``。

# 为什么要有这一层（原插件的判断依据复述一遍）

``astrbot_plugin_context_pipeline`` 的模块文档写明它接管 ``on_llm_request``，
按**显式阶段表**依次驱动各注入插件，取代「7 个插件各抢一个钩子、靠 priority
排队」。它 ``stages.py`` 里的 ``StageSpec`` / ``STAGE_SPECS`` / ``StageRegistry``
就是这套约定的原始定义：

| 原字段 | 这里的对应 | 说明 |
|---|---|---|
| ``key`` | ``StageSpec.key`` | 阶段标识，也是配置键的后半段 |
| ``label`` | ``StageSpec.label`` | 面板显示名 |
| ``order`` | ``StageSpec.order`` | **执行顺序**，就是排序键 |
| ``source_plugin`` | ``StageSpec.source_plugin`` | 被委托的原插件名，只作文档与排查线索 |
| ``description`` | 同名 | 面板/README 用 |
| ``enabled_default`` | 同名 | 没在配置里显式写时取这个值 |
| ``hook_name`` | 换成 ``stages`` | 见下 |

**一处必要的改写**：原插件里 ``hook_name`` 表示「去目标插件实例上调哪个方法」。
Jarvis 没有「另外几个插件实例」可委托 —— MERGE 的六个插件**不单独注册成插件**，
阶段就是本进程里的类。所以 ``hook_name`` 这个字段消失了，换成一个更贴 Jarvis
现实的东西：``stages``，表示「这个阶段在哪些 LLM 请求阶段跑」。

理由：``on_llm_request`` 一轮会被调 1–3 次（``decide`` / ``summarize`` /
``summarize_internal``）。注入型阶段如果每次都跑，同一段群聊记录会被塞两遍 ——
这不是假设，是「把所有阶段一律挂上去」时必然发生的重复注入。所以每个阶段显式
声明它认哪些 stage，默认只有 ``decide``；``prompt_compress`` 例外（它幂等、
且每个阶段都值得压）。

# 失败隔离的形状

阶段表里每个阶段都是「拿请求 → 返回结论」。调度器（``main.py``）对每个阶段
单独 try/except，**异常被收敛成该阶段的 ``error`` 字段**，然后继续下一个阶段。
这不是兜底，是设计：六个阶段里任何一个坏掉，用户至少还能拿到没被它污染的那部分
上下文。原插件的 ``run_pipeline`` 也是这个做法（``except Exception`` 后 ``continue``）。

# group_id 缺席

见 ``resolve_scope``。这是本模块最需要解释的一段，写在那个函数的 docstring 里。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, MutableMapping, Sequence

# ---------------------------------------------------------------------------
# 注入块标记 —— 与原来六个插件**逐字一致**
# ---------------------------------------------------------------------------
#
# prompt_compress 靠这些标记定位「要压缩哪一块」。改成别的字符串，压缩阶段就
# 找不到内容、静默失效。原插件 stages.py 里也有一段 ⚠️ 注释专门说这件事。

GC_START_MARK = "--- BEGIN GROUP CONTEXT ---"
GC_END_MARK = "--- END GROUP CONTEXT ---"
CGM_START_MARK = "[跨群记忆]"
CGM_END_MARK = "[跨群记忆结束]"

#: 群语境块的外壳。原插件 HEADER 里还带一句 <system_reminder>，这里保留原样：
#: 模型对这类标签的服从度明显高于裸文本。
GC_HEADER = (
    "<system_reminder>"
    "下面是本群最近的聊天记录（包含其他群友的发言），供你参考当前群聊语境：\n"
    f"{GC_START_MARK}\n"
)
GC_FOOTER = f"\n{GC_END_MARK}\n</system_reminder>"

#: 内置 group_icl 注入块的标志文本（原插件据此去重）。
BUILTIN_GROUP_MARK = "You are in a group chat"


# ---------------------------------------------------------------------------
# 作用域：把 ident 解析成一个「历史分桶键」
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Scope:
    """一次请求属于「哪个桶」。

    ``kind`` 是分桶维度的名字，不是猜测：

    | kind | 何时 | key 形状 |
    |---|---|---|
    | ``group`` | ``ident.group_id`` 有值 | ``group:<gid>`` |
    | ``session`` | 没有 group_id，有 session_id | ``session:<sid>`` |
    | ``sender`` | 只有 sender_id | ``user:<uid>`` |
    | ``none`` | 全空 / 没有 ident | ``""``（阶段应跳过） |
    """

    key: str
    kind: str
    degraded: bool
    reason: str = ""
    group_id: str = ""
    session_id: str = ""
    sender_id: str = ""
    platform: str = ""

    @property
    def usable(self) -> bool:
        return bool(self.key)

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "kind": self.kind,
            "degraded": self.degraded,
            "reason": self.reason,
            "group_id": self.group_id,
            "session_id": self.session_id,
            "sender_id": self.sender_id,
            "platform": self.platform,
        }


def _ident_value(ident: Mapping[str, Any], name: str) -> str:
    """按协议约定取 ident 字段：**键缺席 ≠ 空字符串**。

    协议里写得很明白：不知道就不写这个键。所以这里只接受「存在且是非空字符串」，
    其余（缺席 / None / 空串 / 非字符串）一律当「不知道」。
    """
    raw = ident.get(name)
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return str(raw)
    return ""


def resolve_scope(ident: Mapping[str, Any] | None) -> Scope:
    """把 ``payload["ident"]`` 解析成历史分桶键。

    # group_id 缺席时怎么办

    协议现状（``docs/PLUGIN-HOOKS.md``）：三个入口的请求体里都**没有**群 id 字段，
    内核一律留空、且**不猜**。所以依赖 ``group_id`` 的两个阶段
    （``group_context`` / ``worldbook``）在真跑时会拿到空值。

    这里的处理是**显式降级**，不是假装有值、也不是 ``try/except: pass``：

    1. 有 ``group_id`` → ``group:<gid>``。语义 = 这个群。
    2. 没有 group_id、有 ``session_id`` → ``session:<sid>``，``degraded=True``，
       语义 = **这个会话**。群聊里一条会话通常就对应一个群，所以在
       「一人一群」的常见部署下行为与真群维度一致；一个会话跨多个群（或多人群聊
       共用会话）时会混在一起 —— 这是降级的代价，写进 ``reason`` 与日志。
    3. 只有 ``sender_id`` → ``user:<uid>``，语义 = 这个人看到的所有对话。
       比上一条更粗，但仍然比「全局一个大桶」强。
    4. 全空 → ``kind="none"``、``key=""``。**这不是降级，是「没法分桶」**：
       依赖历史/群设定的阶段据此跳过并写明原因，而不是编一个 ``"default"`` 桶
       把所有人的上下文混在一起。
    """
    source = ident if isinstance(ident, Mapping) else {}
    gid = _ident_value(source, "group_id")
    sid = _ident_value(source, "session_id")
    uid = _ident_value(source, "sender_id")
    platform = _ident_value(source, "platform")

    if gid:
        return Scope(
            key=f"group:{gid}",
            kind="group",
            degraded=False,
            group_id=gid,
            session_id=sid,
            sender_id=uid,
            platform=platform,
        )
    if sid:
        return Scope(
            key=f"session:{sid}",
            kind="session",
            degraded=True,
            reason="ident.group_id 缺席（协议里还没有群 id 字段），按会话分桶",
            session_id=sid,
            sender_id=uid,
            platform=platform,
        )
    if uid:
        return Scope(
            key=f"user:{uid}",
            kind="sender",
            degraded=True,
            reason="ident 里没有 group_id / session_id，按发送者分桶",
            sender_id=uid,
            platform=platform,
        )
    return Scope(
        key="",
        kind="none",
        degraded=True,
        reason="ident 全空（没有 group_id / session_id / sender_id），无法分桶",
    )


# ---------------------------------------------------------------------------
# 阶段定义
# ---------------------------------------------------------------------------


#: 所有 LLM 请求阶段。``decide`` 是「要不要交给执行部」那次判定。
LLM_STAGES: tuple[str, ...] = ("decide", "summarize", "summarize_internal")

#: 注入型阶段默认只认 decide —— 一轮只注入一次，避免同一段上下文被塞两遍。
DEFAULT_STAGES: tuple[str, ...] = ("decide",)


@dataclass(frozen=True)
class StageSpec:
    """一个阶段的静态定义。字段含义见模块 docstring 的对照表。"""

    key: str
    label: str
    order: int
    source_plugin: str
    description: str = ""
    enabled_default: bool = True
    #: 这个阶段在哪些 LLM 请求阶段跑（见模块 docstring）。
    stages: tuple[str, ...] = DEFAULT_STAGES
    #: True 表示本批不实现（占位，永远跳过）。``self_learning`` 用它。
    placeholder: bool = False

    def accepts(self, stage: str) -> bool:
        return not self.stages or stage in self.stages


@dataclass
class StageState:
    """一个阶段的运行时状态。字段名与 .to_dict() 形状对齐原插件。"""

    key: str
    ran: bool = False
    skipped: str = ""
    error: str = ""
    elapsed_ms: float = 0.0
    detail: str = ""
    injected_chars: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "ran": self.ran,
            "skipped": self.skipped,
            "error": self.error,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "detail": self.detail,
            "injected_chars": self.injected_chars,
        }


@dataclass
class StageResult:
    """阶段返回的结论。

    ``skipped`` 非空 = 「这个阶段什么都没做，原因是 X」。它与 ``error`` 是两件事：
    跳过是**预期内**的（开关关、缺 group_id、没有可注入内容），错误是**意外**的。
    分开记，排查时不用去翻堆栈就能知道「为什么这条路上没有群语境」。
    """

    ok: bool = True
    detail: str = ""
    skipped: str = ""
    injected_chars: int = 0
    #: 阶段想额外记的东西（条目名列表、压缩前后的字符数…），进状态不进行为。
    extra: dict[str, Any] = field(default_factory=dict)


# ── 阶段表 ────────────────────────────────────────────────────────────────
# order 即执行顺序。900 之后留给压缩 —— 原插件里 prompt_compress 的 priority
# 是 -1000（最后跑），这里把它钉成 order=900，让「压缩必须最后」变成结构约束
# 而不是「记得改 priority」。

STAGE_SPECS: tuple[StageSpec, ...] = (
    StageSpec(
        key="group_context",
        label="群聊语境",
        order=100,
        source_plugin="astrbot_plugin_group_context",
        description="采集群内近期消息作为语境，消费式注入（注入过的记录不再重复）",
    ),
    StageSpec(
        key="cross_group_memory",
        label="跨群记忆",
        order=200,
        source_plugin="astrbot_plugin_cross_group_memory",
        description="检索该用户在其他群的记忆，跨群互通",
    ),
    StageSpec(
        key="self_learning",
        label="自学习",
        order=300,
        source_plugin="astrbot_plugin_self_learning",
        description="按群/话题注入历史学到的条目",
        # 67,502 行，不在 B 批（DECISIONS 簇一：留 C 批）。占位保留位置，
        # 这样 C 批接进来时 order=300 这个位置不用重新排。
        enabled_default=False,
        placeholder=True,
    ),
    StageSpec(
        key="worldbook",
        label="世界书",
        order=400,
        source_plugin="astrbot_plugin_worldbook",
        description="群级设定条目的匹配与注入",
    ),
    StageSpec(
        key="llm_perception",
        label="时间感知",
        order=500,
        source_plugin="astrbot_plugin_LLMPerception",
        description="注入当前时间、节日等环境信息",
    ),
    StageSpec(
        key="active_reply_prompt",
        label="主动回复提示词",
        order=600,
        source_plugin="astrbot_plugin_customized_active_reply_prompt",
        description="群聊主动回复时替换提示词（须在记忆处理之后）",
    ),
    StageSpec(
        key="prompt_compress",
        label="注入压缩",
        order=900,
        source_plugin="astrbot_plugin_prompt_compress",
        description="对已注入内容做截断/摘要，降低 token；必须最后执行",
        # 幂等，且每个请求阶段都值得压一次（summarize 的提示词也会被别的插件塞东西）。
        stages=LLM_STAGES,
    ),
)

STAGE_BY_KEY: dict[str, StageSpec] = {spec.key: spec for spec in STAGE_SPECS}

#: 本批真正实现的六个阶段（占位的不算）。
IMPLEMENTED_KEYS: tuple[str, ...] = tuple(
    spec.key for spec in STAGE_SPECS if not spec.placeholder
)


def stage_config_key(key: str) -> str:
    """阶段在配置里的平铺键名：``stage_group_context``。"""
    return f"stage_{key}"


def resolve_stage_overrides(config: Mapping[str, Any] | None) -> dict[str, bool]:
    """从配置读出各阶段启停。

    与原插件同一套口径，两种写法都认（早期版本用嵌套，后来改平铺；两代配置
    在线上同时存在，只认一种就会让老部署的开关全部失灵）::

        [config]
        stage_worldbook = false

        [config.stages]
        group_context = false

    优先级：平铺键 > 嵌套键 > ``StageSpec.enabled_default``。
    """
    cfg: Mapping[str, Any] = config if isinstance(config, Mapping) else {}
    nested_raw = cfg.get("stages")
    nested: Mapping[str, Any] = nested_raw if isinstance(nested_raw, Mapping) else {}

    out: dict[str, bool] = {}
    for spec in STAGE_SPECS:
        flat_key = stage_config_key(spec.key)
        if flat_key in cfg:
            out[spec.key] = _as_bool(cfg[flat_key], spec.enabled_default)
        elif spec.key in nested:
            out[spec.key] = _as_bool(nested[spec.key], spec.enabled_default)
        else:
            out[spec.key] = spec.enabled_default
    return out


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "on", "yes", "是", "开"):
            return True
        if lowered in ("0", "false", "off", "no", "否", "关"):
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    return default


# ---------------------------------------------------------------------------
# 注入原语
# ---------------------------------------------------------------------------


def content_of(message: Any) -> str:
    """取一条消息的正文。非字符串（缺席 / null）一律当空串。"""
    if isinstance(message, Mapping):
        raw = message.get("content")
    else:
        raw = None
    return raw if isinstance(raw, str) else ""


def role_of(message: Any) -> str:
    if isinstance(message, Mapping):
        raw = message.get("role")
        if isinstance(raw, str):
            return raw.strip().lower()
    return ""


def _ensure_dict(message: Any) -> MutableMapping[str, Any] | None:
    """把一条消息规整成可修改的 dict。非 dict 的消息原样返回 None（不改）。"""
    if isinstance(message, dict):
        return message
    if isinstance(message, Mapping):
        return dict(message)
    return None


def append_system(messages: list[Any], block: str) -> int:
    """把 ``block`` 追加到**第一条 system 消息**末尾；没有就插一条。

    返回追加的字符数（0 表示 ``block`` 为空、什么都没做）。

    为什么追加到第一条而不是新建一条：上游（OpenAI 兼容层）通常只取第一条
    system 作为系统提示，后面的 system 消息在部分后端会被降级成 user。
    合并进第一条是唯一在各后端都成立的做法 —— 与 v4 的 ``system_append``
    语义一致（协议文档：追加到第一条 system 消息末尾，换行分隔）。
    """
    text = (block or "").strip()
    if not text:
        return 0
    for message in messages:
        if role_of(message) != "system":
            continue
        mutable = _ensure_dict(message)
        if mutable is None:
            return 0
        existing = content_of(mutable)
        mutable["content"] = f"{existing}\n{text}" if existing.strip() else text
        if mutable is not message:
            messages[messages.index(message)] = mutable
        return len(text)
    messages.insert(0, {"role": "system", "content": text})
    return len(text)


def system_text(messages: Sequence[Any]) -> str:
    """所有 system 消息拼起来的文本（压缩阶段用）。"""
    parts = [content_of(m) for m in messages if role_of(m) == "system"]
    return "\n".join(p for p in parts if p)


def set_system_text(messages: list[Any], text: str) -> None:
    """把 system 消息**合并成一条**并整体替换。

    压缩阶段会把多段 system 一起压，压完没有「哪一段归哪一段」的对应关系了，
    所以合并成一条写回。合并是可接受的：注入块本身带标记，模型靠标记分隔，
    不靠「是不是不同消息」。
    """
    indexes = [i for i, m in enumerate(messages) if role_of(m) == "system"]
    if not indexes:
        if text.strip():
            messages.insert(0, {"role": "system", "content": text})
        return
    head = indexes[0]
    messages[head] = {"role": "system", "content": text}
    for index in reversed(indexes[1:]):
        del messages[index]


def last_user_index(messages: Sequence[Any]) -> int:
    for index in range(len(messages) - 1, -1, -1):
        if role_of(messages[index]) == "user":
            return index
    return -1


def prepend_user_text(messages: list[Any], prefix: str) -> int:
    """把 ``prefix`` 插到**最后一条 user 消息**开头。返回插入的字符数。

    这是 ``req.prompt = f"[{perception}]\\n{req.prompt}"`` 在 Jarvis 里的等价物：
    Jarvis 没有单独的 ``prompt`` 字段，用户那句原话就是最后一条 user 消息。
    """
    text = (prefix or "").strip()
    if not text:
        return 0
    index = last_user_index(messages)
    if index < 0:
        messages.append({"role": "user", "content": text})
        return len(text)
    mutable = _ensure_dict(messages[index])
    if mutable is None:
        return 0
    existing = content_of(mutable)
    mutable["content"] = f"{text}\n{existing}" if existing.strip() else text
    messages[index] = mutable
    return len(text)


def user_text_of(messages: Sequence[Any]) -> str:
    """最后一条 user 消息的正文 —— 一个请求的「用户原话」。"""
    index = last_user_index(messages)
    return content_of(messages[index]) if index >= 0 else ""


def replace_tail(messages: list[Any], pattern: re.Pattern[str], replacement: str) -> bool:
    """在**最后一条 user 消息**里，把 ``pattern`` 匹配到结尾的那段换成 ``replacement``。

    原插件做的是 ``req.prompt[:match.start()] + replace_text``（``re.search`` 带
    ``\\Z`` 锚点）。这里逐字对应，只是作用对象从 ``req.prompt`` 换成最后一条
    user 消息。返回是否真的替换了。
    """
    index = last_user_index(messages)
    if index < 0:
        return False
    mutable = _ensure_dict(messages[index])
    if mutable is None:
        return False
    text = content_of(mutable)
    match = pattern.search(text)
    if match is None:
        return False
    mutable["content"] = text[: match.start()] + replacement
    messages[index] = mutable
    return True


def normalize_messages(raw: Any) -> list[Any]:
    """把 payload 里的 ``messages`` 规整成一个列表。

    只做形状兜底，**不补内容**：``None`` / 非列表 → 空列表（调用方据此跳过
    整个钩子）。这不是「猜」，是协议里两条防御性规则的同款：payload 没有
    ``messages`` 就当没改，空数组不生效。
    """
    if isinstance(raw, list):
        return list(raw)
    return []


def estimate_tokens(text: str) -> int:
    """粗略估 token 数：非 ASCII 按 1 字 1 token，ASCII 按 4 字符 1 token。

    这是给「压缩到底省了多少」用的**估数**，不是分词器。两个理由：
    宿主不能引第三方 tokenizer（零依赖），而压缩的判定是「相对变化」——
    同一套估法前后对比就够了。README 里也写明它是估数。
    """
    if not text:
        return 0
    ascii_count = sum(1 for ch in text if ord(ch) < 128)
    other = len(text) - ascii_count
    return int(other + (ascii_count + 3) // 4)


# ---------------------------------------------------------------------------
# 阶段注册表
# ---------------------------------------------------------------------------


class StageProtocol:
    """阶段的最小接口。子类实现 ``key`` 与 ``apply``。

    刻意不用 ``typing.Protocol`` + 结构化检查：阶段是运行期对象，实例化失败要
    能被**逐个**吸收（见 ``StageRegistry.install``），用基类更直白。
    """

    key: str = ""

    def missing(self) -> str:
        """返回「我为什么现在不可用」的空字符串/原因。不可用时调度器跳过。"""
        return ""

    def apply(self, request: Any, env: Any) -> StageResult:  # pragma: no cover - 接口
        raise NotImplementedError


class StageRegistry:
    """持有各阶段的实现。

    原插件用**弱引用**持有被委托插件的实例（热重载时旧实例能被回收）。Jarvis
    这里的阶段是本进程内的普通对象、生命周期跟着插件实例走，所以直接强引用 ——
    弱引用在这个形状下只会引入「什么时候被回收」的不确定性，没有收益。
    """

    def __init__(self) -> None:
        self._stages: dict[str, StageProtocol] = {}
        self._errors: dict[str, str] = {}

    def register(self, stage: StageProtocol) -> StageProtocol:
        key = str(getattr(stage, "key", "") or "")
        if not key:
            raise ValueError(f"阶段 {stage!r} 没有 key")
        if key not in STAGE_BY_KEY:
            raise ValueError(f"阶段 key={key!r} 不在 STAGE_SPECS 里（先加 spec 再注册实现）")
        self._stages[key] = stage
        return stage

    def get(self, key: str) -> StageProtocol | None:
        return self._stages.get(key)

    def keys(self) -> list[str]:
        """已注册的阶段，按 order 排序（= 执行顺序）。"""
        known = [k for k in self._stages if k in STAGE_BY_KEY]
        return sorted(known, key=lambda k: STAGE_BY_KEY[k].order)

    def bound_keys(self) -> list[str]:
        return self.keys()

    def unbound_keys(self) -> list[str]:
        """spec 里有、但没有实现的阶段（``self_learning`` 会在这里）。"""
        return [k for k in STAGE_BY_KEY if k not in self._stages]

    def mark_error(self, key: str, message: str) -> None:
        self._errors[key] = message

    def errors(self) -> dict[str, str]:
        return dict(self._errors)


def ordered_specs(enabled: Mapping[str, bool] | None = None) -> list[StageSpec]:
    """按 order 排好的 spec 列表。``enabled`` 只影响展示，不改变顺序。"""
    return sorted(STAGE_SPECS, key=lambda s: s.order)
