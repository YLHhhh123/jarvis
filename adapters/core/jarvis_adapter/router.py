"""Router：平台无关的「这条消息要不要回」+「长回复怎么切段」。

这是整个框架里**唯一**装着判断逻辑的地方，所以它必须极度好读：
一段从上到下的 if，每个分支都对应一条业务规则，改规则只改这一处。

设计取舍
--------
**1. 判定顺序是刻意的，不能换**

::

    空 -> 自己 -> 拒绝列表 -> 私聊(允许列表 -> 循环保护)
         -> 群规则(禁用 -> 循环保护 -> 被点名 -> 指令 -> 全量) -> 都不满足

逐条理由：

- 「空」排第一：一条纯图片消息在群里被 @ 了，日志里应该写
  ``empty``（用户发了空内容）而不是 ``group_not_mentioned``（判定逻辑错了）。
  日志的原因要指向真正的事实。
- 「自己」排第二：``bot_self_id`` 必须挡住。这道闸一旦漏了，bot 会和
  自己对喷到平台风控——这是所有适配器最经典的线上事故。
- 「拒绝列表」排第三：``deny_from`` 是**显式拉黑**，它的优先级必须高于
  一切「允许」类判断（``allow_from`` / 群规则 / 全量响应）。否则会出现
  「把人拉黑了，但那个群开了全量响应，于是照样回」这种事。
- 「私聊」排在「群规则」前面：私聊本来就没有 @ 和群规则的概念，先判私聊
  能让日志理由更准确（``私聊`` 而不是 ``群聊未点名``）。
- 私聊内部：**先允许列表、再循环保护**。允许列表是「这个人根本不该被服务」，
  循环保护是「这个人现在不该被服务」；前者是更根本的拒绝，先报它日志才准确。
- 群聊内部：**先禁用、再循环保护、再点名**。``enabled = false`` 的群
  是管理员明确的意志，任何消息都不该穿过；循环保护放在点名之前，是因为
  循环里的消息几乎必然带 @——先判 @ 就永远拦不住了。
- 「点名」排在「指令」前面：两个都满足时报更具体的原因（``被点名``）。

**2. ``SkipReason`` 用 ``str`` 枚举，``reason`` 用人话**

两个字段分工不同：

- ``skip_reason`` 是**给程序看的**，稳定、可枚举、可做指标聚合
  （``counter[skip_reason]``）。
- ``reason`` 是**给人看的**，随时可以改措辞，进日志。

当初只留一个字段时，代码里到处在拿中文字符串做比较，改一个错别字就
静默改掉了行为。分开之后，谁都不会去 string-compare 中文。

**3. 为什么 ``decide()`` 不抛异常、也不 async**

它会被每条消息调用。做纯函数有两个好处：单测不需要事件循环；
可以在日志/回放里任意重放同一条消息，结果必然一致。

唯一的例外是 ``loop_guard``：它是一个**有状态的旁路**（每次判定都要记一笔
「这条消息什么时候来的」）。所以精确地说，``decide()`` 对
``(msg, cfg, guard 的状态)`` 是纯的——同样的三元组必然得到同样的结果。

**4. 分段为什么不 ``strip()``**

需求写死了「保留原文，不丢字」。早期版本每段都 ``strip()``，看起来更干净，
但会吃掉段间的空格和换行——中文混排英文时，``"... end.  Next ..."``
会粘成 ``"end.Next"``。于是 ``"".join(parts) == text`` 这个可测性质也没了。
现在宁可让某一段以空格开头，也不动字节。

**5. 为什么群规则是「一张表 + 一个默认值」**

只有全局开关时，「这个群必须 @、那个群全量、第三个群别说话」只能靠改代码。
表 + 默认值让常见情况（绝大多数群用默认策略）保持零配置，
同时允许逐群覆盖，且**新增群不会意外继承某个特殊群的行为**。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import TYPE_CHECKING, Callable, Mapping

from .message import IncomingMessage
from .policies import (
    DEFAULT_POLICY_CHAIN,
    KNOWN_POLICY_NAMES,
    ChainPolicy,
    DecisionContext,
    LlmPolicy,
    ReplyPolicy,
    build_chain,
    build_policy,
    normalize_policy_names,
)

if TYPE_CHECKING:  # pragma: no cover - 仅供类型检查，运行期不导入（避免循环导入）
    from .loop_guard import LoopGuard


# --------------------------------------------------------------------------- #
# 群级规则
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class GroupRule:
    """单个群的响应规则。

    ``require_mention=False`` 等价于「这个群开全量响应」——但它是**逐群**的，
    不会像全局 ``group_respond_all`` 那样把 bot 变成所有群的复读机。
    """

    enabled: bool = True
    """这个群是否启用。``False`` 时该群任何消息都不回（连 @ 也不回）。"""

    require_mention: bool = True
    """是否必须 @ 才响应。``False`` = 该群全量响应。"""


# --------------------------------------------------------------------------- #
# 行为配置
# --------------------------------------------------------------------------- #

#: 语音回复策略的合法取值。
#:
#: 放在模块级而不是内联，是为了让「合法值」只有一处定义：
#: 校验、报错文案、README 三处都引用它。
VOICE_REPLY_MODES: frozenset[str] = frozenset(
    {"never", "always", "when_input_is_voice"}
)

#: 默认策略：永远发文字。
#:
#: 为什么默认不是 ``when_input_is_voice``：语音合成要钱、要延迟、要平台支持，
#: 而且合成出来的声音一旦不合用户口味，是**每一条回复**都在惹人烦。
#: 默认关、想开的人自己开，比反过来健康——「怎么关掉这个」的求助永远比
#: 「为什么它不说话」少。
DEFAULT_VOICE_REPLY = "never"


@dataclass(frozen=True, slots=True)
class BehaviorConfig:
    """群/私聊的响应策略与回复长度限制。

    这里的每个开关都直接决定「bot 会不会在你群里刷屏」，所以默认值一律偏保守。
    新增的安全字段默认值一律是「保持旧行为」：不写新字段的旧配置，行为不变。
    """

    group_respond_all: bool = False
    """群聊是否不看 @ 就回。默认关——开了等于让 bot 在每个群里当复读机。"""

    max_reply_chars: int = 1500
    """单段回复的字符上限。按**字符**不按字节：QQ/Telegram/Discord 的长度
    限制都是按字符算的，按字节算会把一段中文误判成 3 倍长。"""

    max_concurrency: int = 8
    """同时在途的 Jarvis 调用上限。Jarvis 背后是一个模型，堆太多只会让
    所有人一起超时。"""

    # --- 语音 ---

    voice_reply: str = DEFAULT_VOICE_REPLY
    """什么时候用语音回复。见 :data:`VOICE_REPLY_MODES`。

    - ``"never"``：永远发文字（默认）
    - ``"always"``：永远发语音（合成失败 / 插件不支持时降级成文字）
    - ``"when_input_is_voice"``：用户发语音就回语音（最自然的对话体验）

    判定「用户发了语音」看的是 ``IncomingMessage.has_voice``（结构化附件），
    不是正文里的 ``[语音]`` 字样——后者会把「正文里碰巧写了 [语音]」的
    文本消息误判成语音输入。
    """

    # --- 新增：访问控制 ---

    allow_from: tuple[str, ...] = ()
    """允许私聊的用户 id。**空 = 全部允许**（保持旧行为）。

    只作用于私聊：群里谁被允许说话由群规则管，不在这里。空元组是刻意的
    默认值——绝大多数部署是「自己的 bot 自己用」，不该被新版本突然锁死。
    """

    deny_from: tuple[str, ...] = ()
    """拒绝的用户 id。**优先级高于 allow_from**，私聊群聊都生效。

    存在的意义：群规则是「群」的粒度，拒绝列表是「人」的粒度。
    某个号在群里刷屏时，逐群禁言不如直接拉黑这个人。
    """

    # --- 新增：循环保护 ---

    loop_guard_threshold: int = 3
    """同一会话里，同一个发言者在窗口内连发几条就判定为 bot 循环。

    为什么是 3 而不是 2：真人快速补一句话很常见（「在吗」「不好意思」），
    两条就拦会误伤；bot 循环是每个来回都重新触发，3 条足够识别。
    """

    # --- 新增：群级规则 ---

    group_rules: Mapping[str, GroupRule] = field(default_factory=dict)
    """群 id（``channel_id``）-> 规则。未列出的群用 ``default_group_rule``。"""

    default_group_rule: GroupRule = field(default_factory=GroupRule)
    """未列出的群用的默认规则。默认值 = 启用 + 必须 @（与旧行为一致）。"""

    # --- 新增：判定策略链 ---

    reply_policies: tuple[str, ...] = DEFAULT_POLICY_CHAIN
    """判定策略链，按顺序执行，任一（硬）拒绝即拒绝。

    缺省 = :data:`~jarvis_adapter.policies.DEFAULT_POLICY_CHAIN`，
    **与改造前 ``decide()`` 的硬编码顺序逐字等价**。不写这一项时行为不变。

    ``llm`` 不能只靠名字出现 —— 它需要注入 ``judge``。要用 LLM 判定，
    显式构造 :class:`~jarvis_adapter.policies.LlmPolicy` 后用
    :attr:`custom_policy` 挂上来，再在链里写 ``"llm"``：
    ::

        cfg = BehaviorConfig(
            reply_policies=("empty", "bot_self", "llm", "group_fallback"),
            custom_policy=LlmPolicy(judge=my_judge),
        )
    """

    custom_policy: object | None = None
    """显式注入的策略对象（给 ``llm`` 这类需要依赖的用）。

    用 ``object | None`` 而不是 ``ReplyPolicy | None``：``BehaviorConfig`` 是
    frozen dataclass，类型注解在运行期不校验，这里放宽是为了不让
    ``router`` 与 ``policies`` 互相 import 成环。``__post_init__`` 里做真校验。
    """

    _chain: "ChainPolicy | None" = field(
        default=None, repr=False, compare=False, hash=False
    )
    """编译好的策略链（构造期一次成型，``decide()`` 直接跑）。

    为什么存在配置对象上而不是每次 ``decide()`` 现组：``decide()`` 每条消息
    都调一次，现组一条 8 段链等于每条消息多分配 8 个对象。
    ``compare=False`` 让它不影响 ``BehaviorConfig() == BehaviorConfig()`` ——
    既有 1000+ 个测试里大量用相等断言比较配置。
    """

    def __post_init__(self) -> None:
        if self.max_reply_chars < 1:
            raise ValueError(f"max_reply_chars 至少为 1，收到 {self.max_reply_chars}")
        if self.max_concurrency < 1:
            raise ValueError(f"max_concurrency 至少为 1，收到 {self.max_concurrency}")
        if self.voice_reply not in VOICE_REPLY_MODES:
            raise ValueError(
                f"voice_reply = {self.voice_reply!r} 非法，"
                f"可选 {sorted(VOICE_REPLY_MODES)}"
            )
        if self.loop_guard_threshold < 1:
            raise ValueError(
                f"loop_guard_threshold 至少为 1，收到 {self.loop_guard_threshold}"
            )

        # 归一化两个列表：去空白、丢空串、保序去重。
        # 配置来源可能是 TOML 数组、环境变量字符串、甚至手写代码里的 list，
        # 在这里统一成「干净的 tuple of str」，下游就不用每处都防御。
        object.__setattr__(self, "allow_from", _normalize_ids(self.allow_from, "allow_from"))
        object.__setattr__(self, "deny_from", _normalize_ids(self.deny_from, "deny_from"))

        # 群规则转成只读映射：``frozen`` 只挡字段赋值，挡不住
        # ``cfg.group_rules["x"] = ...``。这里补上，配置真正不可变。
        rules: Mapping[str, GroupRule] = self.group_rules or {}
        if not isinstance(rules, Mapping):
            raise TypeError(
                f"group_rules 必须是「群 id -> GroupRule」的映射，收到 {type(rules).__name__}"
            )
        checked: dict[str, GroupRule] = {}
        for key, rule in rules.items():
            if not isinstance(rule, GroupRule):
                raise TypeError(
                    f"group_rules[{key!r}] 必须是 GroupRule，收到 {type(rule).__name__}"
                )
            checked[str(key)] = rule
        object.__setattr__(self, "group_rules", MappingProxyType(checked))

        if not isinstance(self.default_group_rule, GroupRule):
            raise TypeError(
                "default_group_rule 必须是 GroupRule，"
                f"收到 {type(self.default_group_rule).__name__}"
            )

        # 判定策略链：归一 + 校验。
        # 放在 ``__post_init__`` 里而不是到 ``decide()`` 里再查：配置写错
        # 必须在构造期就炸，否则表现为「bot 不回消息」，而配置看起来完全正常。
        names = normalize_policy_names(self.reply_policies)
        if "llm" in names and self.custom_policy is None:
            raise ValueError(
                "reply_policies 含 'llm'，但没有给 custom_policy="
                "（LlmPolicy 需要注入 judge，无法按名字白手起家）"
            )
        if self.custom_policy is not None:
            from .policies import ReplyPolicy as _ReplyPolicy

            if not isinstance(self.custom_policy, _ReplyPolicy):
                raise TypeError(
                    "custom_policy 必须是 ReplyPolicy 实例，"
                    f"收到 {type(self.custom_policy).__name__}"
                )
            custom_name = self.custom_policy.name
            if custom_name not in names:
                raise ValueError(
                    f"custom_policy 的名字 {custom_name!r} 不在 reply_policies "
                    f"{list(names)} 里 —— 注入了却不启用，说明配置写漏了"
                )
            if custom_name in KNOWN_POLICY_NAMES and custom_name != "llm":
                raise ValueError(
                    f"custom_policy 不能用内置策略名 {custom_name!r}（会与内置实现撞名）"
                )
        # 链里每一项都必须能造出实例：``llm`` 靠 custom_policy，
        # 其余靠 builtin。这里提前跑一遍，把「名字对但没有实现」挡在构造期。
        for name in names:
            if name == "llm":
                continue
            build_policy(name)
        object.__setattr__(self, "reply_policies", names)

        # 构造期把链编译好。``decide()`` 里只做一次 dict 查找。
        # custom_policy 非空时由 build_chain 把它替换进对应位置。
        chain = build_chain(names, custom=self.custom_policy)  # type: ignore[arg-type]
        object.__setattr__(self, "_chain", chain)

    def policy_chain(self) -> "ChainPolicy":
        """取编译好的策略链。``decide()`` 的唯一入口。

        ``_chain`` 为 ``None`` 只会发生在有人绕过 ``__post_init__`` 硬造对象时
        （比如 ``object.__new__``）；这种情况现组一条，不崩。
        """
        chain = self._chain
        if chain is None:  # pragma: no cover - 只在非常规构造下走到
            chain = build_chain(self.reply_policies)
        return chain

    # -- 语音策略 ---------------------------------------------------------- #

    def wants_voice_reply(self, msg: IncomingMessage) -> bool:
        """这条消息的回复该不该用语音。

        抽成方法而不是让管线自己写 if：策略是配置的一部分，改动只该发生在
        一个地方；而且 ``when_input_is_voice`` 需要一个消息对象做判断，
        放在配置对象上语义最自然（「在这个配置下，这条消息要语音吗」）。
        """
        if self.voice_reply == "always":
            return True
        if self.voice_reply == "when_input_is_voice":
            return msg.has_voice
        return False


def _normalize_ids(value: object, field_name: str) -> tuple[str, ...]:
    """把任意「一串 id」归一成 ``tuple[str, ...]``。

    接受 list/tuple/set/str（逗号或空白分隔）。``bool`` 被拒——它是 ``int``
    的子类，``allow_from=[True]`` 几乎一定是写错了。
    """
    if value is None:
        return ()
    if isinstance(value, str):
        raw = value.replace(",", " ").split()
    elif isinstance(value, (list, tuple, set, frozenset)):
        raw = list(value)
    else:
        raise TypeError(
            f"{field_name} 必须是字符串/整数序列，收到 {type(value).__name__}"
        )
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, (str, int)):
            raise TypeError(f"{field_name} 里出现非法元素 {item!r}（只接受 str/int）")
        text = str(item).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
    return tuple(out)


# --------------------------------------------------------------------------- #
# 判定结果
# --------------------------------------------------------------------------- #


class SkipReason(str, Enum):
    """被跳过的原因。值稳定，可以做指标聚合。"""

    EMPTY = "empty"
    """正文为空（纯图片 / 表情 / 贴纸）。"""

    BOT_SELF = "bot_self"
    """自己发的消息（防自问自答死循环）。"""

    DENIED = "denied"
    """在 ``deny_from`` 里（显式拉黑）。"""

    NOT_ALLOWED = "not_allowed"
    """私聊但不在 ``allow_from`` 里（白名单未开）。"""

    LOOP = "loop"
    """触发了机器人循环保护。"""

    GROUP_DISABLED = "group_disabled"
    """该群在 ``group_rules`` 里配了 ``enabled = false``。"""

    GROUP_NOT_MENTIONED = "group_not_mentioned"
    """群聊里既没点名、也没指令前缀、也没开全量响应。"""

    LLM_DECLINED = "llm_declined"
    """LLM 判定策略认为「这条不是在跟我说话」。

    与 :attr:`GROUP_NOT_MENTIONED` 分开：一个是模型的主观判断，一个是
    规则的事实。混在一起后，指标里看不出「到底是群里没人叫我，
    还是模型觉得没人叫我」——而这两件事的处置方式完全不同。
    """

    NOT_MATCHED = "not_matched"
    """策略链走完，没有任何策略认领这条消息。

    正常情况下不该出现（缺省链的 ``group_fallback`` 有兜底）。
    出现即意味着**自定义链**少了一个兜底策略 —— 这是配置错误，
    但比「静默不回」好：日志里至少能看见这句话。
    """


@dataclass(frozen=True, slots=True)
class Decision:
    """要不要回，以及为什么。"""

    should_reply: bool
    reason: str
    """人话理由，进日志。"""

    skip_reason: SkipReason | None = None
    """机器可读的跳过原因。``should_reply=True`` 时为 ``None``。"""

    soft: bool = False
    """这是不是**软拒绝**（兜底默认值，而不是禁令）。

    只有 ``should_reply=False`` 时有意义。软拒绝在链里可以被前面的
    「接受」让位（见 :class:`~jarvis_adapter.policies.ChainPolicy`）；
    硬拒绝则无条件赢。

    对单个策略的调用方（不组链）它没有额外含义，可以忽略 ——
    所以加这个字段不改变任何既有行为。
    """

    def __post_init__(self) -> None:
        # 空理由会让「为什么没回」的排查变成猜谜。构造期就挡住，
        # 而不是等到日志里出现一条 `reason=` 才被发现。
        if not str(self.reason or "").strip():
            raise ValueError("Decision.reason 不能为空 —— 日志要能看出为什么")
        if self.should_reply and self.skip_reason is not None:
            raise ValueError("should_reply=True 时 skip_reason 必须为 None")
        if not self.should_reply and self.skip_reason is None:
            raise ValueError("should_reply=False 时 skip_reason 必须有值（机器可读原因）")
        if self.should_reply and self.soft:
            raise ValueError("soft 只对 skip 有意义；接受不能是软的")

    def __bool__(self) -> bool:
        return self.should_reply

    @classmethod
    def reply(cls, reason: str) -> "Decision":
        return cls(should_reply=True, reason=reason, skip_reason=None)

    @classmethod
    def skip(
        cls, reason: str, skip_reason: SkipReason, *, soft: bool = False
    ) -> "Decision":
        return cls(
            should_reply=False, reason=reason, skip_reason=skip_reason, soft=soft
        )


# --------------------------------------------------------------------------- #
# 判定
# --------------------------------------------------------------------------- #


def decide(
    msg: IncomingMessage,
    cfg: BehaviorConfig,
    *,
    bot_self_id: str = "",
    loop_guard: "LoopGuard | None" = None,
    member: object | None = None,
    recent: tuple[IncomingMessage, ...] = (),
) -> Decision:
    """判断这条消息要不要交给 Jarvis。

    实现已改为「跑一遍配置里的策略链」（见 :mod:`jarvis_adapter.policies`）。
    不配 ``core.behavior.reply_policies`` 时用 :data:`DEFAULT_POLICY_CHAIN`，
    **与改造前的硬编码 if 逐字等价**（``tests/test_reply_policies.py`` 的
    ``TestEquivalence`` 用同一批消息跑两遍比对）。

    ``bot_self_id`` 是机器人自己的 id。传空串表示「本插件没有自报 id 的机制」，
    这时自消息判断被跳过——这是有意的降级：宁可漏挡一次，也不能因为
    插件没填这个参数就把所有消息都挡掉。

    ``loop_guard`` 传 ``None`` 表示不做循环检测（单测、离线回放用）。
    传实例时，**每次调用都会往它里面记一笔到达时间**，所以它是有状态的；
    线程安全由 ``LoopGuard`` 自己保证。

    ``member`` / ``recent`` 只给自定义策略用（按角色定制、LLM 判定）。
    规则类策略一律忽略它们，不传时行为与改造前完全一致。

    参数顺序与关键字化：``bot_self_id`` / ``loop_guard`` 都是 keyword-only，
    防止调用方写成 ``decide(msg, cfg, "123")`` 时把消息 id 当成了 bot id。
    """
    chain = cfg.policy_chain()
    ctx = DecisionContext(
        msg=msg,
        config=cfg,
        loop_guard=loop_guard,
        member=member,  # type: ignore[arg-type]
        recent=recent,
        bot_self_id=bot_self_id,
    )
    d = chain.decide(ctx)
    assert d is not None, "ChainPolicy 永不弃权（至少有 NOT_MATCHED 兜底）"
    return d


# --------------------------------------------------------------------------- #
# 分段
# --------------------------------------------------------------------------- #

#: 句末边界。换行也算——一行一句是聊天里最自然的分段。
#:
#: 没有把 ``；``/``;`` 放进来：分号连接的是同一条意思里的两个分句，
#: 在这里断开会让「因为 A；所以 B」被拆成两条消息，读起来很割裂。
_SENTENCE_ENDS = frozenset("。！？.!?\n")

#: 单句超长时的次级断点。逗号连接的仍是同一口气，断在这里比硬切好。
_COMMA_BREAKS = frozenset("，,、；;：:")


def split_text(text: str, limit: int) -> list[str]:
    """把长文本切成每段 ``len <= limit`` 的块。

    三级策略（越往后越难看，但保证不丢字）：

    1. **按句末标点**切成句子（标点留在句尾）。
    2. 句子仍超长 → **按逗号类标点**切成分句。
    3. 分句仍超长 → **按字符硬切**。

    最后把切出来的「原子」贪心装箱成不超过 ``limit`` 的段。

    保证（可测）：

    - ``"".join(split_text(t, n)) == t``，一字不差；
    - 每段 ``len(seg) <= limit``；
    - 每段都是完整的 Python ``str``（即完整的 UTF-8 序列——按字符索引，
      永远不会切在某个汉字的两个字节中间）。

    ``limit < 1`` 抛 ``ValueError``：那是调用方把配置写错了，
    静默返回原文只会让下游收到一条超长消息。
    """
    if limit < 1:
        raise ValueError(f"limit 至少为 1，收到 {limit}")
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    atoms: list[str] = []
    for sentence in _split_keep(text, _SENTENCE_ENDS):
        if len(sentence) <= limit:
            atoms.append(sentence)
            continue
        # 第 2 级：句子太长，按逗号切
        for clause in _split_keep(sentence, _COMMA_BREAKS):
            if len(clause) <= limit:
                atoms.append(clause)
            else:
                # 第 3 级：连逗号都没有（英文长串 / base64），按字符硬切
                atoms.extend(_chunk_by_chars(clause, limit))

    return _pack(atoms, limit)


def _split_keep(text: str, breaks: frozenset[str]) -> list[str]:
    """在 ``breaks`` 里的字符**之后**断开，断点字符归前一段。

    ``"a。b"`` → ``["a。", "b"]``。保证 ``"".join(结果) == text``。
    """
    out: list[str] = []
    start = 0
    for idx, ch in enumerate(text):
        if ch in breaks:
            out.append(text[start : idx + 1])
            start = idx + 1
    if start < len(text):
        out.append(text[start:])
    return out


def _chunk_by_chars(text: str, limit: int) -> list[str]:
    """按字符硬切。用字符串切片而不是 ``encode()[:n]``——后者会切坏多字节字符。"""
    return [text[i : i + limit] for i in range(0, len(text), limit)]


def _pack(atoms: list[str], limit: int) -> list[str]:
    """贪心装箱：能塞进当前段就塞，塞不下就开新段。

    装箱而不是「一句一段」的理由：一句话一段会在手机上刷出十几条气泡，
    而 ``limit`` 通常有 1500 字符，一段能装十几句。
    """
    chunks: list[str] = []
    buf = ""
    for atom in atoms:
        if not atom:
            continue
        if len(buf) + len(atom) <= limit:
            buf += atom
            continue
        if buf:
            chunks.append(buf)
        buf = atom
    if buf:
        chunks.append(buf)
    return chunks


__all__ = [
    "DEFAULT_POLICY_CHAIN",
    "DEFAULT_VOICE_REPLY",
    "VOICE_REPLY_MODES",
    "BehaviorConfig",
    "Decision",
    "DecisionContext",
    "GroupRule",
    "ReplyPolicy",
    "SkipReason",
    "decide",
    "split_text",
]
