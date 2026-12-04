"""「要不要回这条消息」的可替换判定策略。

为什么把判定抽成插件
--------------------
``router.decide()`` 原来是一段从上到下的 if。它好读，但有三件事做不到：

1. **换规则要改代码**：想加「用 LLM 判断这条是不是在跟我说话」，
   只能去改那个函数；
2. **按业务定制要 fork**：客服号要回所有私聊、公告号只回命令、
   某个群里只回带 ``#todo`` 的消息 —— 这些是**部署差异**，不是内核差异；
3. **判定顺序写死在代码里**：用户改不了，也看不见。

所以把规则抽成 :class:`ReplyPolicy`，用 :class:`ChainPolicy` 把顺序写进配置。

三条语义约定（决定了这套抽象能不能被信任）
------------------------------------------
**1. 策略返回三种结果，而不是两种**

``decide()`` 返回 :class:`Decision`，但对「链」来说还需要区分第三态：

- ``Decision.reply(...)``：**接受**。这条消息该回。
- ``Decision.skip(...)``（``soft=False``）：**否决**。任何一条否决都立即生效，
  后续策略不再参与 —— 这是「任一拒绝即拒绝」的落地。
- ``Decision.skip(..., soft=True)``：**软拒绝 / 兜底**。只有在整条链上
  没有任何策略接受时才生效。典型用途是「群聊未点名」：它是默认值，
  不是禁令 —— 一旦前面有人接受了（被点名 / 指令前缀），它必须让位。

少这一态会出现什么：要么「群全量响应」永远赢过「被点名」（把软拒绝当接受），
要么「指令前缀」被兜底否决掉（把兜底当否决）。两者都与旧行为不等价。

**2. ``Decision.reason`` / ``skip_reason`` 永不为空**

日志里要能看出「为什么没回」。空原因会让排查变成猜谜，所以
:meth:`Decision.skip` 在构造期就拒掉空白理由，而不是等到写日志时才发现。

**3. 顺序有依赖，且依赖是**真实**的**

- 否决之间：**先命中者决定理由**。``deny`` 排在 ``group_guard`` 之前，
  所以「被拉黑的人在被禁用的群里」报 ``denied``；反过来会报
  ``group_disabled``。
- 接受之间：**先命中者决定理由**。``mention`` 排在 ``command`` 之前，
  所以同时满足时报「被点名」（更具体）。
- 否决与接受之间：否决无条件赢。循环里的消息几乎必然带 @，
  所以 ``loop_guard`` 必须先于 ``mention`` —— 不是「谁先谁赢」的问题，
  而是「不能让提名人先接受」的问题。

为什么不用一个大函数
--------------------
现有 ``decide()`` 的顺序依赖是**隐式**的（只能靠读代码看出来）。
拆成策略 + 链之后，顺序变成配置里的一行字符串，
且 :data:`DEFAULT_POLICY_CHAIN` 与旧 ``decide()`` **逐字等价**
（见 ``tests/test_reply_policies.py::TestEquivalence``）。
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable, Iterable, Sequence

from .message import IncomingMessage

if TYPE_CHECKING:  # pragma: no cover - 仅供类型检查，运行期不导入（避免循环导入）
    from .identity import Member
    from .loop_guard import LoopGuard
    from .router import BehaviorConfig, Decision

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# 上下文
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class DecisionContext:
    """一次判定需要的全部输入。

    为什么把参数打成一个对象而不是继续往 ``decide()`` 上加关键字参数：
    策略是**第三方可写**的（换规则不改管线），每加一个判定维度就要改一次
    函数签名等于每次都要碰内核。上下文对象让新维度变成「加一个带默认值的
    字段」，旧策略一行都不用动。

    ``frozen + slots``：判定过程不该改输入。有状态的旁路（``loop_guard``）
    自己管自己的锁，不需要在这里给它留写入口。
    """

    msg: IncomingMessage
    """待判定的消息。"""

    config: "BehaviorConfig"
    """行为配置（白名单、群规则、循环阈值……）。"""

    loop_guard: "LoopGuard | None" = None
    """循环保护。``None`` = 不做循环检测（单测、离线回放）。

    **有副作用**：``is_looping()`` 每次调用都会记一笔到达时间。
    所以一条消息在一次判定里只能被查一次 —— 这也是
    :class:`LoopGuardPolicy` 必须单独存在的原因之一
    （链里重复出现两次会重复记账）。
    """

    member: "Member | None" = None
    """发言者的名册快照。规则判定可以忽略，按角色/发言次数定制的策略会用。"""

    recent: tuple[IncomingMessage, ...] = ()
    """本会话最近 N 条历史（旧 → 新）。

    给 :class:`LlmPolicy` 用：判断「这句是不是在跟我说话」需要上文。
    规则类策略一律忽略它；``()`` 是合法值（首条消息、或没开 LLM 判定）。
    """

    bot_self_id: str = ""
    """机器人自己的 id。空串 = 本插件没有自报 id 的机制（跳过自消息判断）。

    为什么放进上下文而不是 ``IncomingMessage``：它是**部署事实**
    （这个号是谁），不是这条消息的属性。同一个 ``msg`` 换个 bot 实例
    判定结果就该不同。
    """


# --------------------------------------------------------------------------- #
# 策略基类
# --------------------------------------------------------------------------- #


class ReplyPolicy(ABC):
    """要不要回这条消息。

    为什么做成插件：判定规则因部署而异 —— 客服号要回所有私聊，
    公告号只回命令，而某些场景想用 LLM 判断「这条是不是在跟我说话」。
    把规则抽出来，换策略不用改管线。

    实现约定
    --------
    - **纯函数**：除了 :class:`LoopGuardPolicy` 对 ``loop_guard`` 的记账，
      同一份 :class:`DecisionContext` 必然得到同一个 :class:`Decision`。
      单测不需要事件循环，日志回放可重放。
    - **不抛异常**是理想，**抛了就炸得响**是底线：配置写错要在启动/首条
      消息时立刻可见，而不是被上层 ``except`` 吞成「不回」。
      唯一的例外是 :class:`LlmPolicy`（外部服务不可用不该让 bot 变哑巴），
      它自己把异常降级成「弃权」并记日志。
    """

    @abstractmethod
    def decide(self, ctx: DecisionContext) -> "Decision | None":
        """返回判定结果。

        - ``Decision``：本条策略有结论（接受 / 否决 / 软拒绝，见模块文档）。
        - ``None``：弃权 —— 这条消息不归我管（比如群级策略遇到私聊）。
          弃权与「接受」是两件事：弃权让后面的策略继续说话。

        ``Decision.skip`` 必须带非空的 ``reason`` 与稳定的 ``skip_reason``：
        日志里要能看出「为什么没回」。空原因会让排查变成猜谜。
        """

    @property
    def name(self) -> str:
        """配置里用的稳定标识（``reply_policies = ["loop_guard", ...]``）。

        默认取类名的蛇形，但**子类应当显式覆盖**：改名会让用户配置失效，
        而类名重构是随时会发生的。
        """
        cls = type(self).__name__
        out: list[str] = []
        for idx, ch in enumerate(cls):
            if ch.isupper() and idx > 0:
                out.append("_")
            out.append(ch.lower())
        return "".join(out)

    def describe(self) -> str:
        """一行人话，进日志/doctor。"""
        return self.name

    def __repr__(self) -> str:  # pragma: no cover - 只为排障可读
        return f"<{type(self).__name__} {self.describe()}>"


# --------------------------------------------------------------------------- #
# 1. 空正文
# --------------------------------------------------------------------------- #


class EmptyPolicy(ReplyPolicy):
    """正文为空就跳过。

    排第一的理由：一条纯图片消息在群里被 @ 了，日志里应该写 ``empty``
    （用户发了空内容）而不是 ``group_not_mentioned``（判定逻辑错了）。
    日志的原因要指向真正的事实。

    它是一道**否决**（不是兜底）：空消息没有任何后续策略该去救它。
    """

    @property
    def name(self) -> str:
        return "empty"

    def decide(self, ctx: DecisionContext) -> "Decision | None":
        from .router import Decision, SkipReason

        if not ctx.msg.text.strip():
            return Decision.skip("空消息", SkipReason.EMPTY)
        return None


# --------------------------------------------------------------------------- #
# 2. 自己发的
# --------------------------------------------------------------------------- #


class BotSelfPolicy(ReplyPolicy):
    """自己发的消息一律不回。

    这道闸一旦漏了，bot 会和**自己**对喷到平台风控 —— 这是所有适配器
    最经典的线上事故，所以它紧跟「空正文」之后。

    ``bot_self_id`` 为空时**弃权**（不是放行，也不是否决）：那是刻意的降级，
    宁可漏挡一次，也不能因为插件没填这个参数就把所有消息都挡掉。
    """

    @property
    def name(self) -> str:
        return "bot_self"

    def decide(self, ctx: DecisionContext) -> "Decision | None":
        from .router import Decision, SkipReason

        if ctx.bot_self_id and ctx.msg.user_id == ctx.bot_self_id:
            return Decision.skip("自己发的消息", SkipReason.BOT_SELF)
        return None


# --------------------------------------------------------------------------- #
# 3. 黑白名单
# --------------------------------------------------------------------------- #


class AllowListPolicy(ReplyPolicy):
    """白名单/黑名单。``deny`` 优先于 ``allow``。

    分两半，粒度不同：

    - ``deny_from``：**人的粒度**，私聊群聊都生效。优先级高于一切「允许」类
      判断，否则会出现「把人拉黑了，但那个群开了全量响应，于是照样回」。
    - ``allow_from``：**只管私聊**。群里谁被允许说话由群规则管。
      空 = 全部允许（保持旧行为：绝大多数部署是「自己的 bot 自己用」，
      不该被新版本突然锁死）。

    私聊里先白名单、再循环保护（后者在 :class:`LoopGuardPolicy`）：
    白名单是「这个人根本不该被服务」，循环保护是「这个人现在不该被服务」；
    前者更根本，先报它日志才准确。
    """

    @property
    def name(self) -> str:
        return "allow_list"

    def decide(self, ctx: DecisionContext) -> "Decision | None":
        from .router import Decision, SkipReason

        msg, cfg = ctx.msg, ctx.config
        if msg.user_id in cfg.deny_from:
            return Decision.skip("在拒绝列表", SkipReason.DENIED)
        if not msg.is_group and cfg.allow_from and msg.user_id not in cfg.allow_from:
            return Decision.skip("不在允许列表", SkipReason.NOT_ALLOWED)
        return None


# --------------------------------------------------------------------------- #
# 4. 群级闸门 / 5. 循环保护 / 6. 点名 / 7. 指令 / 8. 群兜底
# --------------------------------------------------------------------------- #


class GroupGuardPolicy(ReplyPolicy):
    """群级闸门：``enabled = false`` 的群，任何消息都不回。

    为什么和「群兜底」(:class:`GroupFallbackPolicy`) 分成两个策略：
    它们的**位置不同**。``enabled`` 是管理员明确的意志，必须排在循环保护
    **之前**（被关掉的群与循环无关，报 ``loop`` 会误导运维）；
    而「没点名」是默认值，必须排在**最后**。同一个类做不到两处，
    硬塞在一起就只能靠一个 ``if`` 判断「我是不是最后一轮」——那正是
    我们要消灭的隐式顺序。
    """

    @property
    def name(self) -> str:
        return "group_guard"

    def _rule(self, ctx: DecisionContext):
        cfg = ctx.config
        return cfg.group_rules.get(ctx.msg.channel_id, cfg.default_group_rule)

    def decide(self, ctx: DecisionContext) -> "Decision | None":
        from .router import Decision, SkipReason

        if not ctx.msg.is_group:
            return None  # 私聊没有群规则的概念
        if not self._rule(ctx).enabled:
            return Decision.skip("该群已禁用", SkipReason.GROUP_DISABLED)
        return None


class LoopGuardPolicy(ReplyPolicy):
    """循环保护：同 session 短时间内重复到达。

    **有副作用**（``is_looping()`` 每次调用都记账），所以整条链里只能出现
    一次。这也是它必须是独立策略而不是被别的策略内联的原因：
    多个策略都去查，等于把命中数算成两倍，阈值会提前触发。

    位置：群聊里必须早于「被点名」—— 循环里的消息几乎必然带 @，
    先让 mention 接受就永远拦不住了。私聊里必须晚于白名单
    （更根本的拒绝先报）。
    """

    @property
    def name(self) -> str:
        return "loop_guard"

    def decide(self, ctx: DecisionContext) -> "Decision | None":
        from .router import Decision, SkipReason

        guard = ctx.loop_guard
        if guard is None:
            return None
        if guard.is_looping(ctx.msg):
            return Decision.skip("循环保护触发", SkipReason.LOOP)
        return None


class MentionPolicy(ReplyPolicy):
    """群聊要不要 @。私聊恒通过。

    「私聊恒通过」放在这里而不是单开一个 ``private`` 策略：私聊的接受理由就是
    「私聊」，而它必须发生在白名单与循环保护**之后** —— 那条位置正好是
    mention 的位置。单开一个策略只是把同一件事换个名字，还会多出一个
    用户想从链里删掉它时必须回答的问题（「删了私聊怎么办」）。
    """

    @property
    def name(self) -> str:
        return "mention"

    def decide(self, ctx: DecisionContext) -> "Decision | None":
        from .router import Decision

        msg = ctx.msg
        if not msg.is_group:
            return Decision.reply("私聊")
        if msg.mentions_me:
            return Decision.reply("被点名")
        return None


class CommandPolicy(ReplyPolicy):
    """命令前缀匹配（``/help``、``!ping`` 之类，由插件算好 ``is_command``）。

    排在 mention **之后**：两个都满足时报更具体的原因（``被点名``）。
    私聊里不参与（私聊已经由 mention 接受了，指令前缀没有额外含义）。
    """

    @property
    def name(self) -> str:
        return "command"

    def decide(self, ctx: DecisionContext) -> "Decision | None":
        from .router import Decision

        msg = ctx.msg
        if msg.is_group and msg.is_command:
            return Decision.reply("指令前缀")
        return None


class GroupFallbackPolicy(ReplyPolicy):
    """群聊兜底：全量响应 或 未点名。

    两个出口，语义完全不同：

    - ``ACCEPT``：该群配了「不要求 @」，或全局开了 ``group_respond_all``。
    - **软拒绝**：「群里随便聊天，不插嘴」。它是**默认值**而不是禁令 ——
      前面一旦有人接受（被点名 / 指令前缀），它必须让位。
      写成硬否决会让「群里发 /help」变成不回。

    这也是唯一产生软拒绝的内置策略。软拒绝必须排在链的最后：
    它表达的是「没人认领，那就不回」。
    """

    @property
    def name(self) -> str:
        return "group_fallback"

    def decide(self, ctx: DecisionContext) -> "Decision | None":
        from .router import Decision, SkipReason

        cfg, msg = ctx.config, ctx.msg
        if not msg.is_group:
            return None
        rule = cfg.group_rules.get(msg.channel_id, cfg.default_group_rule)
        if not rule.require_mention or cfg.group_respond_all:
            return Decision.reply("群全量响应")
        return Decision.skip("群聊未点名", SkipReason.GROUP_NOT_MENTIONED, soft=True)


# --------------------------------------------------------------------------- #
# 9. LLM 判定
# --------------------------------------------------------------------------- #


class LlmPolicy(ReplyPolicy):
    """用 LLM 判断要不要回。

    代价：每条消息一次 LLM 调用。只在「值得」的场景开
    （比如群里消息量大但真正叫它的很少）。

    为什么把 ``judge`` 注入而不是在这里直接调 ``BrainClient``：

    - 判定是**同步纯函数**（见 ``router`` 模块文档：不 async、可在回放里重放），
      而客户端是 async 的。让调用方在构造前把「怎么问模型」封装成一个同步
      可调用对象，比让整个判定链变 async 便宜得多。
    - 单测不需要起 HTTP 服务。

    ``judge`` 的约定
    ----------------
    签名为 ``judge(ctx) -> (should_reply, reason) | None``：

    - ``(True, "在叫我")`` → 接受
    - ``(False, "只是群友闲聊")`` → 否决（``SkipReason.LLM_DECLINED``）
    - ``None`` → 弃权，交给链上后面的策略

    **异常降级成弃权**：模型超时 / 额度用尽不该让 bot 变哑巴 ——
    降级后链会继续往下走，最终结果与「没配 LLM 判定」一致。
    """

    def __init__(
        self,
        judge: Callable[[DecisionContext], "tuple[bool, str] | None"],
        *,
        name: str = "llm",
    ) -> None:
        if not callable(judge):
            raise TypeError(f"judge 必须可调用，收到 {type(judge).__name__}")
        self._judge = judge
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    def describe(self) -> str:
        return f"{self._name}(judge)" if self._name != "llm" else "llm"

    def decide(self, ctx: DecisionContext) -> "Decision | None":
        from .router import Decision, SkipReason

        try:
            verdict = self._judge(ctx)
        except Exception:
            # 刻意宽：判定服务不可用是**运行期**问题，与这条消息无关。
            logger.exception(
                "LLM 判定失败（已弃权，交给后续策略）channel=%s", ctx.msg.channel_id
            )
            return None
        if verdict is None:
            return None
        should_reply, reason = verdict
        text = (reason or "").strip()
        if not text:
            # 空原因 = 判定函数没遵守约定。不当场炸，但要留下痕迹：
            # 否则日志里会出现一堆「为什么不回」的空白。
            text = "LLM 判定（未给理由）"
            logger.warning("LLM 判定未给理由，已填默认文案 channel=%s", ctx.msg.channel_id)
        if should_reply:
            return Decision.reply(text)
        return Decision.skip(text, SkipReason.LLM_DECLINED)


# --------------------------------------------------------------------------- #
# 10. 链
# --------------------------------------------------------------------------- #


class ChainPolicy(ReplyPolicy):
    """把多个策略串起来。

    为什么用组合而不是一个大函数：现有逻辑的**判定顺序有依赖**
    （deny 必须赢过 allow，loop 检查必须早于 mention ——
    循环消息几乎都带 @，先查 mention 会把它当正常消息）。
    用 Chain 能把顺序写进配置，而不是埋在代码里。

    求值规则（三态，见模块文档）
    ----------------------------
    1. 依次问每个策略；弃权（``None``）跳过。
    2. **否决立即返回**（``soft=False`` 的 ``Decision.skip``）。
       所以「任一拒绝即拒绝」与「链有多长」无关。
    3. 接受记下**第一个**，继续往后问 —— 后面的否决仍然有效。
    4. 软拒绝也记下第一个，同上。
    5. 走完：有接受就返回第一个接受；否则返回第一个软拒绝；
       都没有则 ``NOT_MATCHED``。

    第 3 步为什么不停下来：一条策略接受之后，后面的**否决**仍然必须生效。
    「被点名了但正在循环」就是这种组合 —— 停在接受那一步会把循环放进来。

    正因为「否决无条件赢」，``ChainPolicy`` 在构造期会校验危险顺序
    （见 :func:`_validate_order`）：语义上已经安全的东西，仍然要求配置
    顺序正确 —— 理由是理由归因、未来优化、以及 LLM 的调用成本，
    不是「否则算错」。
    """

    def __init__(self, policies: Sequence[ReplyPolicy]) -> None:
        items = list(policies)
        if not items:
            raise ValueError("ChainPolicy 至少需要一个策略（空链等于没有任何判定）")
        for p in items:
            if not isinstance(p, ReplyPolicy):
                raise TypeError(f"链里出现非 ReplyPolicy：{p!r}")
        self._policies = tuple(items)
        names = [p.name for p in self._policies]
        if len(set(names)) != len(names):
            # 重复几乎一定是配置写错（比如 loop_guard 写了两遍），
            # 而 loop_guard 重复会**重复记账**，阈值提前触发。
            raise ValueError(f"策略链里出现重复项 {names}，每一项只能出现一次")
        _validate_order(names)

    @property
    def name(self) -> str:
        return "chain"

    @property
    def policies(self) -> tuple[ReplyPolicy, ...]:
        return self._policies

    def describe(self) -> str:
        return " -> ".join(p.name for p in self._policies)

    def decide(self, ctx: DecisionContext) -> "Decision | None":
        from .router import Decision, SkipReason

        accepted: "Decision | None" = None
        soft_skipped: "Decision | None" = None

        for policy in self._policies:
            try:
                d = policy.decide(ctx)
            except Exception:
                # 策略写错（配置/第三方插件）必须炸得响：静默变成「不回」
                # 会让一条本来能回的消息消失，且没人知道为什么。
                logger.exception("策略 %s 判定失败", policy.name)
                raise
            if d is None:
                continue
            if d.should_reply:
                if accepted is None:
                    accepted = d
                continue
            if d.soft:
                if soft_skipped is None:
                    soft_skipped = d
                continue
            return d  # 否决：立即生效

        if accepted is not None:
            return accepted
        if soft_skipped is not None:
            return soft_skipped
        return Decision.skip(
            f"没有策略认领这条消息（链 {self.describe()}）", SkipReason.NOT_MATCHED
        )


# --------------------------------------------------------------------------- #
# 注册表与缺省链
# --------------------------------------------------------------------------- #

#: 策略名 -> 工厂。需要外部依赖的策略（``llm``）不进这里 ——
#: 它没有「默认构造」这回事（judge 必须由调用方给）。
BUILTIN_POLICIES: dict[str, type[ReplyPolicy]] = {
    "empty": EmptyPolicy,
    "bot_self": BotSelfPolicy,
    "allow_list": AllowListPolicy,
    "group_guard": GroupGuardPolicy,
    "loop_guard": LoopGuardPolicy,
    "mention": MentionPolicy,
    "command": CommandPolicy,
    "group_fallback": GroupFallbackPolicy,
}

#: 缺省策略链 —— **与旧 ``decide()`` 逐字等价**（见 TestEquivalence）。
#: 顺序逐条理由::
#:
#:     empty -> bot_self -> allow_list -> group_guard -> loop_guard
#:           -> mention -> command -> group_fallback
#:
#: - ``empty`` 第一：纯图片消息的理由要报 ``empty``，不能报成别的。
#: - ``bot_self`` 第二：漏了就是自问自答死循环。
#: - ``allow_list`` 第三：黑名单是显式意志，必须赢过一切「允许」。
#: - ``group_guard`` 第四：被管理员关掉的群，理由要报 ``group_disabled``；
#:   排在 loop 之前，否则群消息会先撞上循环保护、报一个误导人的原因。
#: - ``loop_guard`` 第五：之后才是「允许」类判定（点名/指令/全量）。
#: - ``mention`` 第六：私聊在这里接受；群聊先看 @。
#: - ``command`` 第七：都满足时报更具体的「被点名」。
#: - ``group_fallback`` 最后：全量响应 / 未点名，兜底必须最后。
DEFAULT_POLICY_CHAIN: tuple[str, ...] = (
    "empty",
    "bot_self",
    "allow_list",
    "group_guard",
    "loop_guard",
    "mention",
    "command",
    "group_fallback",
)

#: 所有可在配置里出现的策略名（含需要注入依赖的 ``llm``）。
#:
#: 报错文案要用它列「可选项」，所以必须包含 ``llm`` —— 用户看到
#: 「可选 [… llm]」却写不进去，比看到未知策略名还困惑。
KNOWN_POLICY_NAMES: tuple[str, ...] = tuple(BUILTIN_POLICIES) + ("llm",)


#: 顺序约束：``(必须在前, 必须在后, 为什么)``。
#:
#: 为什么要在构造期校验而不是靠文档：顺序是配置项，配置项会被写错，
#: 而写错的后果**不报错、只是行为悄悄变了** —— 最难查的一类故障。
#: 每一条约束都对应一个具体的坏结果，报错时把它原文写出来。
_ORDER_RULES: tuple[tuple[str, str, str], ...] = (
    (
        "empty",
        "loop_guard",
        "空消息不该被循环保护记账：记账次数一变，阈值就会提前触发",
    ),
    (
        "bot_self",
        "loop_guard",
        "自己发的消息同样不该记账；而且它的理由要报 bot_self 而不是 loop",
    ),
    (
        "allow_list",
        "loop_guard",
        "黑名单是更根本的拒绝：被拉黑的人在循环里，理由该报 denied",
    ),
    (
        "group_guard",
        "loop_guard",
        "被管理员关掉的群与循环无关，理由该报 group_disabled",
    ),
    (
        "loop_guard",
        "mention",
        "循环消息几乎必然带 @；判定顺序倒过来后，日志会把每一次循环都记成「被点名」，"
        "排查时看不出真实原因（且未来若把 loop 降级成软拒绝，就再也拦不住）",
    ),
    ("mention", "command", "两个都满足时理由该报更具体的「被点名」"),
    ("command", "group_fallback", "兜底是「没人认领」，必须排在所有接受之后"),
    ("mention", "group_fallback", "同上；否则群里 @ 的消息会被记成「群全量响应」"),
)


def _validate_order(names: Sequence[str]) -> None:
    """校验链里已知策略的相对顺序。

    只校验**两者都在场**的约束 —— 用户删掉一个策略是合法的（比如
    「这个部署不用循环保护」），不该因此报错。
    """
    index = {n: i for i, n in enumerate(names)}
    problems: list[str] = []
    for before, after, why in _ORDER_RULES:
        i, j = index.get(before), index.get(after)
        if i is None or j is None:
            continue
        if i > j:
            problems.append(f"  {before} 必须排在 {after} 之前 —— {why}")
    if problems:
        raise ValueError(
            "策略链顺序不安全（当前 "
            f"{' -> '.join(names)}）：\n" + "\n".join(problems)
        )


def build_policy(name: str) -> ReplyPolicy:
    """按名字造一个内置策略。

    ``llm`` 不在这里 —— 它需要 ``judge`` 可调用对象，没有「按名字白手起家」
    的形态。要用 LLM 判定显式构造 :class:`LlmPolicy` 并放进链里
    （:func:`build_chain` 的 ``custom`` 参数就是给它留的）。
    """
    key = (name or "").strip().lower()
    cls = BUILTIN_POLICIES.get(key)
    if cls is None:
        if key == "llm":
            raise ValueError(
                "策略 'llm' 需要注入 judge，不能用名字直接构造；"
                "请显式 ChainPolicy([..., LlmPolicy(judge=...), ...])"
            )
        raise ValueError(
            f"未知策略名 {name!r}，可选 {sorted(KNOWN_POLICY_NAMES)}"
            "（llm 需显式构造后手动组链）"
        )
    return cls()


#: 链缓存：策略是无状态的（配置都从 ``DecisionContext`` 来），
#: 所以同样的名字序列可以复用同一个 ChainPolicy 实例。
#:
#: 键是 ``(名字序列, custom 的 id)``：同一个名字序列配不同的 judge
#: 是两条不同的链，不能混用同一份缓存。值里同时存一份 ``custom`` 引用 ——
#: 缓存持有它，``id`` 就不会被 GC 复用后撞车。
#:
#: 为什么不缓存到 ``BehaviorConfig`` 上：``frozen + slots`` 的 dataclass
#: 塞不进可变缓存，而给配置加一把锁只为省几次对象构造不值得。
_CHAIN_CACHE: dict[tuple[tuple[str, ...], int], tuple[ReplyPolicy | None, ChainPolicy]] = {}


def build_chain(
    names: Iterable[str] | None = None,
    *,
    custom: ReplyPolicy | None = None,
) -> ChainPolicy:
    """按配置里的名字序列组一条链（带缓存）。

    ``custom`` 用来注入需要依赖的策略（目前只有 :class:`LlmPolicy`）：
    它的名字在链里写 ``"llm"``，实例由调用方给。**不给** ``custom`` 却
    在名字里写 ``llm`` 会报错 —— 而不是静默跳过那一段。
    """
    key = tuple(names) if names is not None else DEFAULT_POLICY_CHAIN
    # 缓存键要带上 custom：同一个名字序列配不同的 judge 是两条不同的链。
    cache_key = (key, id(custom) if custom is not None else 0)
    cached = _CHAIN_CACHE.get(cache_key)
    if cached is not None:
        # 命中缓存前先核对 custom 身份：``id`` 在对象被回收后可能被复用，
        # 光靠整数键有极小概率把两条不同的链混成一条。
        cached_custom, cached_chain = cached
        if cached_custom is custom:
            return cached_chain

    items: list[ReplyPolicy] = []
    for name in key:
        if name == "llm":
            if custom is None or custom.name != "llm":
                raise ValueError(
                    "链里有 'llm' 但没有对应的 custom=LlmPolicy(...)；"
                    "LlmPolicy 需要注入 judge，无法按名字构造"
                )
            items.append(custom)
            continue
        if custom is not None and custom.name == name:
            # 自定义策略占了某个内置策略的名字：允许，但只有它自己那一项。
            items.append(custom)
            continue
        items.append(build_policy(name))

    chain = ChainPolicy(items)
    _CHAIN_CACHE[cache_key] = (custom, chain)
    return chain


def normalize_policy_names(value: object, *, field_name: str = "reply_policies") -> tuple[str, ...]:
    """把配置里的「一串策略名」归一成 ``tuple[str, ...]`` 并校验。

    接受 list/tuple/str（逗号或空白分隔，环境变量只能给串）。
    归一化：小写、去空白、去中划线（``loop-guard`` 是从 URL/CLI 抄来的形态）。
    保序、**不去重** —— 重复项要被 :class:`ChainPolicy` 报出来，
    而不是被悄悄吃掉（``loop_guard`` 写两遍会让阈值提前触发）。
    """
    if value is None:
        return DEFAULT_POLICY_CHAIN
    if isinstance(value, str):
        raw: list[object] = value.replace(",", " ").split()
    elif isinstance(value, (list, tuple, set, frozenset)):
        raw = list(value)
    else:
        raise TypeError(
            f"{field_name} 必须是字符串/字符串序列，收到 {type(value).__name__}"
        )

    out: list[str] = []
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, (str, int)):
            raise TypeError(f"{field_name} 里出现非法元素 {item!r}（只接受 str/int）")
        text = str(item).strip().strip("'\"").lower().replace("-", "_")
        if not text:
            continue
        out.append(text)

    if not out:
        raise ValueError(f"{field_name} 不能为空（空链等于没有任何判定）")

    unknown = [n for n in out if n not in KNOWN_POLICY_NAMES]
    if unknown:
        raise ValueError(
            f"{field_name} 含未知策略名 {unknown}，"
            f"可选 {sorted(KNOWN_POLICY_NAMES)}"
            "（llm 需要注入 judge，只能显式构造后组链）"
        )
    return tuple(out)


def chain_needs_recent(chain: ChainPolicy | Sequence[ReplyPolicy]) -> bool:
    """这条链里有没有策略需要会话历史（目前只有 :class:`LlmPolicy`）。

    管线用它决定「要不要维护一份滚动窗口」—— 规则链不需要，
    白维护一份 deque 只是白占内存。
    """
    items = chain.policies if isinstance(chain, ChainPolicy) else tuple(chain)
    for p in items:
        if isinstance(p, LlmPolicy):
            return True
    return False


__all__ = [
    "BUILTIN_POLICIES",
    "DEFAULT_POLICY_CHAIN",
    "KNOWN_POLICY_NAMES",
    "AllowListPolicy",
    "BotSelfPolicy",
    "ChainPolicy",
    "CommandPolicy",
    "DecisionContext",
    "EmptyPolicy",
    "GroupFallbackPolicy",
    "GroupGuardPolicy",
    "LlmPolicy",
    "LoopGuardPolicy",
    "MentionPolicy",
    "ReplyPolicy",
    "build_chain",
    "build_policy",
    "chain_needs_recent",
    "normalize_policy_names",
]
