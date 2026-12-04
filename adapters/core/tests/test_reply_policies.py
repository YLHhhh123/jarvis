"""``ReplyPolicy`` / ``ChainPolicy`` / 缺省链等价性。

四组：

1. 每个内置策略单独测（空 / 自己 / 名单 / 群闸门 / 循环 / 点名 / 指令 / 兜底）
2. ``ChainPolicy`` 的顺序语义（loop 早于 mention、任一拒绝即拒绝）
3. **缺省链 vs 改造前的硬编码 ``decide()``：逐字等价**（同一批消息跑两遍）
4. 配置解析与错误文案

第 3 组是这次改造的验收核心：把改造前的实现整段抄进 ``_legacy_decide()``，
对同一批 ``(msg, cfg, guard 状态)`` 两个实现必须给出**完全相同**的
``(should_reply, reason, skip_reason)``。任何一条不同都说明拆策略时
动了语义 —— 那是最难在线上发现的一类回归（看起来都「能回」，
但理由变了、或某个边界漏了）。
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from typing import Any

import pytest

from jarvis_adapter.loop_guard import LoopGuard
from jarvis_adapter.policies import (
    BUILTIN_POLICIES,
    DEFAULT_POLICY_CHAIN,
    KNOWN_POLICY_NAMES,
    AllowListPolicy,
    BotSelfPolicy,
    ChainPolicy,
    CommandPolicy,
    DecisionContext,
    EmptyPolicy,
    GroupFallbackPolicy,
    GroupGuardPolicy,
    LlmPolicy,
    LoopGuardPolicy,
    MentionPolicy,
    ReplyPolicy,
    build_chain,
    build_policy,
    chain_needs_recent,
    normalize_policy_names,
)
from jarvis_adapter.router import (
    BehaviorConfig,
    Decision,
    GroupRule,
    SkipReason,
    decide,
)
from jarvis_adapter.session import make_session_id

from .conftest import make_incoming

CFG = BehaviorConfig()


def ctx(msg: Any, cfg: BehaviorConfig | None = None, **kw: Any) -> DecisionContext:
    """造一个判定上下文，只填要测的字段。"""
    return DecisionContext(msg=msg, config=cfg or CFG, **kw)


# --------------------------------------------------------------------------- #
# 改造前的实现 —— 逐字抄自 router.py（commit 前的 decide()）
# --------------------------------------------------------------------------- #
#
# 为什么要把旧实现抄一份而不是从 git 里 import：这个测试的价值在于
# 「两条独立路径给出同一个答案」。如果新实现是唯一实现，等价性就成了
# 同义反复。抄一份是刻意的重复 —— 它在这里的作用是**规格**，不是代码。
#
# 这段代码从此不再修改。它代表「改造前的行为」这个事实。


def _legacy_decide(
    msg: Any,
    cfg: BehaviorConfig,
    *,
    bot_self_id: str = "",
    loop_guard: Any = None,
) -> Decision:
    if not msg.text.strip():
        return Decision.skip("空消息", SkipReason.EMPTY)

    if bot_self_id and msg.user_id == bot_self_id:
        return Decision.skip("自己发的消息", SkipReason.BOT_SELF)

    if msg.user_id in cfg.deny_from:
        return Decision.skip("在拒绝列表", SkipReason.DENIED)

    if not msg.is_group:
        if cfg.allow_from and msg.user_id not in cfg.allow_from:
            return Decision.skip("不在允许列表", SkipReason.NOT_ALLOWED)
        if loop_guard is not None and loop_guard.is_looping(msg):
            return Decision.skip("循环保护触发", SkipReason.LOOP)
        return Decision.reply("私聊")

    rule = cfg.group_rules.get(msg.channel_id, cfg.default_group_rule)
    if not rule.enabled:
        return Decision.skip("该群已禁用", SkipReason.GROUP_DISABLED)

    if loop_guard is not None and loop_guard.is_looping(msg):
        return Decision.skip("循环保护触发", SkipReason.LOOP)

    if msg.mentions_me:
        return Decision.reply("被点名")

    if msg.is_command:
        return Decision.reply("指令前缀")

    if not rule.require_mention or cfg.group_respond_all:
        return Decision.reply("群全量响应")

    return Decision.skip("群聊未点名", SkipReason.GROUP_NOT_MENTIONED)


# --------------------------------------------------------------------------- #
# 1. 每个策略单独测
# --------------------------------------------------------------------------- #


class TestEmptyPolicy:
    def test_empty_text_vetoes(self) -> None:
        d = EmptyPolicy().decide(ctx(make_incoming(text="")))
        assert d is not None and d.should_reply is False
        assert d.skip_reason is SkipReason.EMPTY

    def test_whitespace_only_vetoes(self) -> None:
        d = EmptyPolicy().decide(ctx(make_incoming(text="  \n\t ")))
        assert d is not None and d.skip_reason is SkipReason.EMPTY

    def test_non_empty_abstains(self) -> None:
        """有正文就弃权——空判定不该替别的策略做决定。"""
        assert EmptyPolicy().decide(ctx(make_incoming(text="hi"))) is None

    def test_name_is_stable(self) -> None:
        assert EmptyPolicy().name == "empty"


class TestBotSelfPolicy:
    def test_self_message_vetoes(self) -> None:
        d = BotSelfPolicy().decide(ctx(make_incoming(user_id="999"), bot_self_id="999"))
        assert d is not None and d.skip_reason is SkipReason.BOT_SELF

    def test_empty_bot_id_abstains(self) -> None:
        """没自报 id 时**弃权**，不是放行也不是否决——不能让所有消息都被挡。"""
        assert BotSelfPolicy().decide(ctx(make_incoming(user_id="1"), bot_self_id="")) is None

    def test_other_user_abstains(self) -> None:
        assert (
            BotSelfPolicy().decide(ctx(make_incoming(user_id="1"), bot_self_id="999")) is None
        )


class TestAllowListPolicy:
    def test_deny_wins_over_allow(self) -> None:
        cfg = BehaviorConfig(allow_from=("u1",), deny_from=("u1",))
        d = AllowListPolicy().decide(ctx(make_incoming(user_id="u1", is_group=False), cfg))
        assert d is not None and d.skip_reason is SkipReason.DENIED

    def test_deny_applies_in_group(self) -> None:
        cfg = BehaviorConfig(deny_from=("bad",), group_respond_all=True)
        d = AllowListPolicy().decide(
            ctx(make_incoming(user_id="bad", is_group=True, mentions_me=True), cfg)
        )
        assert d is not None and d.skip_reason is SkipReason.DENIED

    def test_private_stranger_blocked(self) -> None:
        cfg = BehaviorConfig(allow_from=("111",))
        d = AllowListPolicy().decide(ctx(make_incoming(user_id="999", is_group=False), cfg))
        assert d is not None and d.skip_reason is SkipReason.NOT_ALLOWED

    def test_empty_allow_list_means_everyone(self) -> None:
        assert AllowListPolicy().decide(ctx(make_incoming(is_group=False))) is None

    def test_allow_list_does_not_affect_groups(self) -> None:
        """allow_from 只管私聊：群里发言人不在白名单也该正常走后续判定。"""
        cfg = BehaviorConfig(allow_from=("111",))
        d = AllowListPolicy().decide(
            ctx(make_incoming(user_id="999", is_group=True, mentions_me=True), cfg)
        )
        assert d is None


class TestMentionPolicy:
    def test_private_accepts(self) -> None:
        d = MentionPolicy().decide(ctx(make_incoming(is_group=False)))
        assert d is not None and d.should_reply and d.reason == "私聊"

    def test_group_mentioned_accepts(self) -> None:
        d = MentionPolicy().decide(ctx(make_incoming(is_group=True, mentions_me=True)))
        assert d is not None and d.reason == "被点名"

    def test_group_not_mentioned_abstains(self) -> None:
        """没点名**弃权**（不是拒绝）——拒绝是 GroupFallbackPolicy 的活。"""
        assert MentionPolicy().decide(ctx(make_incoming(is_group=True))) is None


class TestCommandPolicy:
    def test_command_accepts(self) -> None:
        d = CommandPolicy().decide(
            ctx(make_incoming(is_group=True, is_command=True, text="/help"))
        )
        assert d is not None and d.reason == "指令前缀"

    def test_private_command_abstains(self) -> None:
        """私聊里指令前缀没有额外含义，已由 mention 接受。"""
        assert (
            CommandPolicy().decide(
                ctx(make_incoming(is_group=False, is_command=True, text="/help"))
            )
            is None
        )


class TestGroupGuardPolicy:
    def test_disabled_group_vetoes(self) -> None:
        cfg = BehaviorConfig(group_rules={"g1": GroupRule(enabled=False)})
        d = GroupGuardPolicy().decide(ctx(make_incoming(channel_id="g1", is_group=True), cfg))
        assert d is not None and d.skip_reason is SkipReason.GROUP_DISABLED

    def test_disabled_group_blocks_even_mention(self) -> None:
        cfg = BehaviorConfig(group_rules={"g1": GroupRule(enabled=False)})
        d = GroupGuardPolicy().decide(
            ctx(make_incoming(channel_id="g1", is_group=True, mentions_me=True), cfg)
        )
        assert d is not None and d.skip_reason is SkipReason.GROUP_DISABLED

    def test_private_abstains(self) -> None:
        assert GroupGuardPolicy().decide(ctx(make_incoming(is_group=False))) is None


class TestLoopGuardPolicy:
    def test_looping_vetoes(self) -> None:
        class Always:
            def is_looping(self, msg: object) -> bool:
                return True

        d = LoopGuardPolicy().decide(ctx(make_incoming(), loop_guard=Always()))
        assert d is not None and d.skip_reason is SkipReason.LOOP

    def test_none_guard_abstains(self) -> None:
        assert LoopGuardPolicy().decide(ctx(make_incoming())) is None

    def test_real_guard_records_each_call(self) -> None:
        """``is_looping`` 有副作用：调一次记一笔。所以它只能出现在链里一次。"""
        now = [0.0]
        guard = LoopGuard(threshold=2, window_seconds=10.0, clock=lambda: now[0])
        msg = make_incoming()
        guard.record_reply(make_session_id(msg))
        policy = LoopGuardPolicy()

        now[0] = 0.1
        assert policy.decide(ctx(msg, loop_guard=guard)) is None  # 第 1 条，未到阈值
        now[0] = 0.2
        d = policy.decide(ctx(msg, loop_guard=guard))  # 第 2 条，触发
        assert d is not None and d.skip_reason is SkipReason.LOOP


class TestGroupFallbackPolicy:
    def test_not_mentioned_is_soft_skip(self) -> None:
        d = GroupFallbackPolicy().decide(ctx(make_incoming(is_group=True)))
        assert d is not None
        assert d.should_reply is False
        assert d.skip_reason is SkipReason.GROUP_NOT_MENTIONED
        assert d.soft is True, "兜底必须是软拒绝，否则「群里发 /help」会被它否决"

    def test_group_respond_all_accepts(self) -> None:
        cfg = BehaviorConfig(group_respond_all=True)
        d = GroupFallbackPolicy().decide(ctx(make_incoming(is_group=True), cfg))
        assert d is not None and d.should_reply and d.reason == "群全量响应"

    def test_require_mention_false_accepts(self) -> None:
        cfg = BehaviorConfig(group_rules={"g1": GroupRule(require_mention=False)})
        d = GroupFallbackPolicy().decide(ctx(make_incoming(channel_id="g1", is_group=True), cfg))
        assert d is not None and d.reason == "群全量响应"

    def test_private_abstains(self) -> None:
        assert GroupFallbackPolicy().decide(ctx(make_incoming(is_group=False))) is None


class TestLlmPolicy:
    def test_judge_accept(self) -> None:
        p = LlmPolicy(judge=lambda c: (True, "在叫我"))
        d = p.decide(ctx(make_incoming()))
        assert d is not None and d.should_reply and d.reason == "在叫我"

    def test_judge_decline(self) -> None:
        p = LlmPolicy(judge=lambda c: (False, "只是群友闲聊"))
        d = p.decide(ctx(make_incoming()))
        assert d is not None and d.skip_reason is SkipReason.LLM_DECLINED
        assert d.reason == "只是群友闲聊"

    def test_judge_abstain(self) -> None:
        assert LlmPolicy(judge=lambda c: None).decide(ctx(make_incoming())) is None

    def test_judge_exception_degrades_to_abstain(self) -> None:
        """判定服务不可用不该让 bot 变哑巴。"""

        def boom(c: DecisionContext) -> None:
            raise RuntimeError("模型超时")

        assert LlmPolicy(judge=boom).decide(ctx(make_incoming())) is None

    def test_empty_reason_filled(self) -> None:
        """判定函数没给理由时填默认文案——不能让日志出现空原因。"""
        p = LlmPolicy(judge=lambda c: (False, "   "))
        d = p.decide(ctx(make_incoming()))
        assert d is not None and d.reason.strip()

    def test_needs_callable(self) -> None:
        with pytest.raises(TypeError):
            LlmPolicy(judge="not callable")  # type: ignore[arg-type]

    def test_chain_needs_recent(self) -> None:
        rule_chain = build_chain()
        assert chain_needs_recent(rule_chain) is False
        llm_chain = ChainPolicy([EmptyPolicy(), LlmPolicy(judge=lambda c: None)])
        assert chain_needs_recent(llm_chain) is True


# --------------------------------------------------------------------------- #
# 2. ChainPolicy 的顺序语义
# --------------------------------------------------------------------------- #


class _Fixed(ReplyPolicy):
    """测试用：固定返回某个结果。"""

    def __init__(self, name_: str, decision: Decision | None) -> None:
        self._n = name_
        self._d = decision

    @property
    def name(self) -> str:
        return self._n

    def decide(self, ctx: DecisionContext) -> Decision | None:
        return self._d


class TestChainOrder:
    def test_loop_before_mention(self) -> None:
        """循环消息几乎必然带 @。loop 在 mention 之前才拦得住。

        这条也是「为什么顺序必须可配置」的证据：把它俩换个位置，
        同一个 always-looping 的 guard 就再也拦不住 @ 了。
        """
        msg = make_incoming(is_group=True, mentions_me=True)
        chain = ChainPolicy([LoopGuardPolicy(), MentionPolicy()])
        d = chain.decide(ctx(msg, loop_guard=_AlwaysLooping()))
        assert d is not None and d.skip_reason is SkipReason.LOOP

    def test_reversed_order_is_rejected_at_construction(self) -> None:
        """反证：把 mention 排在 loop 前面**在构造期就被拒**。

        为什么不是「能构造出来但行为不同」：那种写法会静默把每一次循环
        都记成「被点名」，日志里看不出真实原因；而且它挡住了将来
        把 loop 降级成软拒绝的可能性（软拒绝会让位给接受）。
        配置写错要在启动期炸，不在线上悄悄变行为。
        """
        with pytest.raises(ValueError, match="loop_guard 必须排在 mention 之前"):
            ChainPolicy([MentionPolicy(), LoopGuardPolicy()])

    def test_missing_loop_guard_is_allowed(self) -> None:
        """删掉 loop_guard 是合法的（这个部署不用循环保护），不该报顺序错。"""
        ChainPolicy([EmptyPolicy(), MentionPolicy(), GroupFallbackPolicy()])

    def test_any_veto_wins(self) -> None:
        """任一（硬）拒绝即拒绝，且**先命中者**决定理由。"""
        accept = _Fixed("a", Decision.reply("接受"))
        veto1 = _Fixed("v1", Decision.skip("否1", SkipReason.EMPTY))
        veto2 = _Fixed("v2", Decision.skip("否2", SkipReason.DENIED))
        d = ChainPolicy([accept, veto1, veto2]).decide(ctx(make_incoming()))
        assert d is not None and d.skip_reason is SkipReason.EMPTY

    def test_veto_after_accept_still_wins(self) -> None:
        """接受之后照样要问后面的策略——「被点名了但正在循环」必须拦。"""
        accept = _Fixed("a", Decision.reply("接受"))
        veto = _Fixed("v", Decision.skip("否", SkipReason.LOOP))
        d = ChainPolicy([accept, veto]).decide(ctx(make_incoming()))
        assert d is not None and d.skip_reason is SkipReason.LOOP

    def test_first_accept_wins_reason(self) -> None:
        """多个接受时，理由取**第一个**（更具体的那个排在前面）。"""
        first = _Fixed("a", Decision.reply("被点名"))
        second = _Fixed("b", Decision.reply("指令前缀"))
        d = ChainPolicy([first, second]).decide(ctx(make_incoming()))
        assert d is not None and d.reason == "被点名"

    def test_soft_skip_yields_to_accept(self) -> None:
        """软拒绝让位给接受——这是「群聊里发 /help」的全部机制。"""
        soft = _Fixed("s", Decision.skip("群聊未点名", SkipReason.GROUP_NOT_MENTIONED, soft=True))
        accept = _Fixed("a", Decision.reply("指令前缀"))
        d = ChainPolicy([soft, accept]).decide(ctx(make_incoming()))
        assert d is not None and d.should_reply is True

    def test_hard_skip_beats_soft(self) -> None:
        soft = _Fixed("s", Decision.skip("软", SkipReason.GROUP_NOT_MENTIONED, soft=True))
        hard = _Fixed("h", Decision.skip("硬", SkipReason.DENIED))
        d = ChainPolicy([soft, hard]).decide(ctx(make_incoming()))
        assert d is not None and d.skip_reason is SkipReason.DENIED

    def test_all_abstain_gives_not_matched(self) -> None:
        """全弃权不该静默不回：要有可读的 NOT_MATCHED。"""
        chain = ChainPolicy([_Fixed("x", None)])
        d = chain.decide(ctx(make_incoming()))
        assert d is not None
        assert d.skip_reason is SkipReason.NOT_MATCHED
        assert d.reason.strip()

    def test_duplicate_names_rejected(self) -> None:
        """重复项要报错：loop_guard 写两遍会重复记账，阈值提前触发。"""
        with pytest.raises(ValueError, match="重复"):
            ChainPolicy([LoopGuardPolicy(), LoopGuardPolicy()])

    def test_empty_chain_rejected(self) -> None:
        with pytest.raises(ValueError, match="至少"):
            ChainPolicy([])

    def test_non_policy_rejected(self) -> None:
        with pytest.raises(TypeError):
            ChainPolicy([object()])  # type: ignore[list-item]

    def test_policy_exception_propagates(self) -> None:
        """策略写错要炸得响，不能被吞成「不回」。"""

        def boom(c: DecisionContext) -> Decision | None:
            raise RuntimeError("配置写错")

        class Bad(ReplyPolicy):
            name = "bad"  # type: ignore[assignment]

            def decide(self, c: DecisionContext) -> Decision | None:
                return boom(c)

        with pytest.raises(RuntimeError, match="配置写错"):
            ChainPolicy([Bad()]).decide(ctx(make_incoming()))


class _AlwaysLooping:
    def is_looping(self, msg: object) -> bool:  # noqa: ARG002
        return True


# --------------------------------------------------------------------------- #
# 3. 缺省链 vs 旧 decide()：逐字等价
# --------------------------------------------------------------------------- #


def _message_matrix() -> list[dict[str, Any]]:
    """覆盖面尽量全的消息矩阵。

    维度：空/非空、私聊/群聊、点名/未点名、指令/非指令、
    发言者是否在黑白名单里。取它们的笛卡尔积 —— 2^5 × 名单组合
    足够覆盖 ``decide()`` 的每一个分支（每一条 if 的每条边）。
    """
    out: list[dict[str, Any]] = []
    for text in ("", "你好", "   "):
        for is_group in (False, True):
            for mentions_me in (False, True):
                for is_command in (False, True):
                    for user_id in ("user-1", "999", "bad", "111"):
                        out.append(
                            {
                                "text": text,
                                "is_group": is_group,
                                "mentions_me": mentions_me,
                                "is_command": is_command,
                                "user_id": user_id,
                                "channel_id": "g1" if is_group else "dm-1",
                            }
                        )
    return out


def _config_matrix() -> list[BehaviorConfig]:
    """配置矩阵：每一条都在测一个具体的语义分支。"""
    return [
        BehaviorConfig(),
        BehaviorConfig(group_respond_all=True),
        BehaviorConfig(allow_from=("111",)),
        BehaviorConfig(deny_from=("bad",)),
        BehaviorConfig(allow_from=("111", "999"), deny_from=("bad",)),
        BehaviorConfig(group_rules={"g1": GroupRule(enabled=False)}),
        BehaviorConfig(group_rules={"g1": GroupRule(require_mention=False)}),
        BehaviorConfig(group_rules={"g1": GroupRule(require_mention=True)}),
        BehaviorConfig(default_group_rule=GroupRule(enabled=False)),
        BehaviorConfig(
            default_group_rule=GroupRule(enabled=False),
            group_rules={"g1": GroupRule(enabled=True, require_mention=False)},
        ),
        BehaviorConfig(group_respond_all=True, deny_from=("bad",)),
        BehaviorConfig(loop_guard_threshold=7),
    ]


@dataclass(frozen=True)
class _Verdict:
    """可比较的判定快照（只取对外承诺的三个字段）。"""

    should_reply: bool
    reason: str
    skip_reason: str | None

    @classmethod
    def of(cls, d: Decision) -> "_Verdict":
        return cls(
            should_reply=d.should_reply,
            reason=d.reason,
            skip_reason=d.skip_reason.value if d.skip_reason else None,
        )


#: bot_self_id 的取值矩阵：空（插件没自报）与命中矩阵里的两个 id。
_BOT_IDS = ("", "999", "user-1")


class TestEquivalence:
    """**验收核心**：缺省链必须与改造前的 ``decide()`` 逐字一致。"""

    def test_default_chain_is_the_documented_order(self) -> None:
        assert DEFAULT_POLICY_CHAIN == (
            "empty",
            "bot_self",
            "allow_list",
            "group_guard",
            "loop_guard",
            "mention",
            "command",
            "group_fallback",
        )

    def test_no_guard_equivalence(self) -> None:
        """不带 loop_guard（``None``）时的全矩阵比对。"""
        mismatches: list[str] = []
        total = 0
        for spec in _message_matrix():
            msg = make_incoming(**spec)
            for cfg in _config_matrix():
                for bot_id in _BOT_IDS:
                    total += 1
                    old = _Verdict.of(_legacy_decide(msg, cfg, bot_self_id=bot_id))
                    new = _Verdict.of(decide(msg, cfg, bot_self_id=bot_id))
                    if old != new:
                        mismatches.append(
                            f"msg={spec} bot={bot_id!r} cfg={cfg!r}\n"
                            f"    旧={old}\n    新={new}"
                        )
        assert not mismatches, "缺省链与旧 decide() 不等价：\n" + "\n".join(mismatches[:10])
        assert total > 1000, f"矩阵太小（{total}），覆盖不足"

    def test_with_real_loop_guard_equivalence(self) -> None:
        """带真 ``LoopGuard`` 时的全矩阵比对。

        每个用例都给两个实现一套**独立但同构**的 guard：``is_looping()``
        有副作用（记账），共用一套会让第二条判定读到第一条的痕迹，
        那测的就不是等价性而是记账顺序。
        """
        mismatches: list[str] = []
        total = 0
        for spec in _message_matrix():
            msg = make_incoming(**spec)
            for cfg in _config_matrix():
                for bot_id in _BOT_IDS:
                    total += 1
                    g_old = LoopGuard(threshold=cfg.loop_guard_threshold)
                    g_new = LoopGuard(threshold=cfg.loop_guard_threshold)
                    # 先记一次「刚回过」，让到达有锚点、能累计命中
                    from jarvis_adapter.session import make_session_id

                    sid = make_session_id(msg)
                    g_old.record_reply(sid)
                    g_new.record_reply(sid)

                    old = _Verdict.of(
                        _legacy_decide(msg, cfg, bot_self_id=bot_id, loop_guard=g_old)
                    )
                    new = _Verdict.of(
                        decide(msg, cfg, bot_self_id=bot_id, loop_guard=g_new)
                    )
                    if old != new:
                        mismatches.append(
                            f"msg={spec} bot={bot_id!r} cfg={cfg!r}\n"
                            f"    旧={old}\n    新={new}"
                        )
        assert not mismatches, "带 guard 时不等价：\n" + "\n".join(mismatches[:10])
        assert total > 1000

    def test_loop_guard_side_effect_count_matches(self) -> None:
        """两个实现对 guard 的**记账次数**必须一致。

        次数不同意味着某条路径上多查/漏查了一次 —— 那种偏移在单条消息上
        看不出来，但会让阈值在实际运行里提前或推迟触发。
        """
        cfg = BehaviorConfig()
        specs = [
            {"text": "hi", "is_group": False},  # 私聊：查一次
            {"text": "hi", "is_group": True, "mentions_me": True},  # 群：查一次
            {"text": "", "is_group": True},  # 空：一次都不查
            {"text": "hi", "is_group": True},  # 群未点名：查一次
        ]
        cfg_dead = BehaviorConfig(group_rules={"g1": GroupRule(enabled=False)})

        for spec in specs:
            msg = make_incoming(channel_id=spec.get("channel_id", "chan-1"), **spec)
            for c in (cfg, cfg_dead):
                class Counting:
                    def __init__(self) -> None:
                        self.calls = 0

                    def is_looping(self, m: object) -> bool:  # noqa: ARG002
                        self.calls += 1
                        return False

                a, b = Counting(), Counting()
                _legacy_decide(msg, c, loop_guard=a)
                decide(msg, c, loop_guard=b)
                assert a.calls == b.calls, f"{spec} / {c!r}: 旧查 {a.calls} 次，新查 {b.calls} 次"

    def test_bot_self_id_keyword_only_still(self) -> None:
        """改造不能顺手把 ``decide(msg, cfg, "123")`` 变成合法调用。"""
        with pytest.raises(TypeError):
            decide(make_incoming(), CFG, "123")  # type: ignore[misc]


# --------------------------------------------------------------------------- #
# 4. 配置解析
# --------------------------------------------------------------------------- #


class TestPolicyConfig:
    def test_default_is_default_chain(self) -> None:
        assert BehaviorConfig().reply_policies == DEFAULT_POLICY_CHAIN

    def test_custom_chain_accepted(self) -> None:
        cfg = BehaviorConfig(reply_policies=["empty", "bot_self", "mention"])
        assert cfg.reply_policies == ("empty", "bot_self", "mention")

    def test_comma_string_accepted(self) -> None:
        """环境变量只能给串，所以逗号分隔必须认。"""
        cfg = BehaviorConfig(reply_policies="empty, bot_self ,mention")
        assert cfg.reply_policies == ("empty", "bot_self", "mention")

    def test_hyphen_and_case_normalized(self) -> None:
        cfg = BehaviorConfig(reply_policies=["ALLOW_LIST", "Loop-Guard"])
        assert cfg.reply_policies == ("allow_list", "loop_guard")

    def test_unknown_policy_lists_choices(self) -> None:
        """未知名字报错必须**列出可选项**——那是用户唯一能看到的「该写什么」。"""
        with pytest.raises(ValueError) as ei:
            BehaviorConfig(reply_policies=["loop_guard", "typo_policy"])
        msg = str(ei.value)
        assert "typo_policy" in msg
        assert "loop_guard" in msg and "mention" in msg
        assert "可选" in msg

    def test_empty_chain_rejected(self) -> None:
        with pytest.raises(ValueError, match="不能为空"):
            BehaviorConfig(reply_policies=[])

    def test_duplicate_in_config_rejected(self) -> None:
        with pytest.raises(ValueError, match="重复"):
            BehaviorConfig(reply_policies=["loop_guard", "loop_guard"])

    def test_llm_without_custom_policy_rejected(self) -> None:
        with pytest.raises(ValueError, match="custom_policy"):
            BehaviorConfig(reply_policies=["llm"])

    def test_llm_with_custom_policy_accepted(self) -> None:
        cfg = BehaviorConfig(
            reply_policies=["empty", "llm", "group_fallback"],
            custom_policy=LlmPolicy(judge=lambda c: (True, "在叫我")),
        )
        assert cfg.policy_chain().describe() == "empty -> llm -> group_fallback"

    def test_custom_policy_must_be_a_policy(self) -> None:
        with pytest.raises(TypeError, match="ReplyPolicy"):
            BehaviorConfig(reply_policies=["llm"], custom_policy=object())

    def test_custom_policy_must_be_in_chain(self) -> None:
        """注入了却没写进链 = 配置写漏，要报出来。"""
        with pytest.raises(ValueError, match="不在 reply_policies"):
            BehaviorConfig(
                reply_policies=["empty"],
                custom_policy=LlmPolicy(judge=lambda c: None),
            )

    def test_custom_policy_cannot_shadow_builtin(self) -> None:
        class Fake(LlmPolicy):
            @property
            def name(self) -> str:
                return "mention"

        with pytest.raises(ValueError, match="不能用内置策略名"):
            BehaviorConfig(
                reply_policies=["mention"],
                custom_policy=Fake(judge=lambda c: None),
            )

    def test_llm_chain_runs_end_to_end(self) -> None:
        """LLM 策略真的参与了判定（不是只挂在配置里）。"""
        cfg = BehaviorConfig(
            reply_policies=["empty", "llm"],
            custom_policy=LlmPolicy(judge=lambda c: (False, "群友闲聊")),
        )
        d = decide(make_incoming(text="今天天气不错"), cfg)
        assert d.skip_reason is SkipReason.LLM_DECLINED
        assert d.reason == "群友闲聊"

    def test_all_builtin_names_constructible(self) -> None:
        """``BUILTIN_POLICIES`` 里的每个名字都必须能按名字造出来。"""
        for name in BUILTIN_POLICIES:
            p = build_policy(name)
            assert isinstance(p, ReplyPolicy)
            assert p.name == name, f"{name} 的策略自报名字是 {p.name}"

    def test_known_names_include_llm(self) -> None:
        assert "llm" in KNOWN_POLICY_NAMES
        assert set(BUILTIN_POLICIES) <= set(KNOWN_POLICY_NAMES)

    def test_build_policy_llm_special_message(self) -> None:
        with pytest.raises(ValueError, match="judge"):
            build_policy("llm")

    def test_build_chain_is_cached(self) -> None:
        """同一条链反复构造要复用——``decide()`` 是每条消息都跑的。"""
        assert build_chain() is build_chain()

    def test_normalize_none_returns_default(self) -> None:
        assert normalize_policy_names(None) == DEFAULT_POLICY_CHAIN

    def test_normalize_rejects_bad_type(self) -> None:
        with pytest.raises(TypeError):
            normalize_policy_names({"a": 1})  # type: ignore[arg-type]

    def test_normalize_rejects_bool_element(self) -> None:
        with pytest.raises(TypeError):
            normalize_policy_names([True])  # type: ignore[list-item]


# --------------------------------------------------------------------------- #
# 5. Decision 的不变量（skipped 永不为空）
# --------------------------------------------------------------------------- #


class TestDecisionInvariants:
    def test_skip_requires_non_empty_reason(self) -> None:
        with pytest.raises(ValueError, match="不能为空"):
            Decision.skip("", SkipReason.EMPTY)
        with pytest.raises(ValueError, match="不能为空"):
            Decision.skip("   \n", SkipReason.EMPTY)

    def test_skip_requires_skip_reason(self) -> None:
        with pytest.raises(ValueError, match="skip_reason"):
            Decision(should_reply=False, reason="有理由")  # type: ignore[call-arg]

    def test_reply_must_not_have_skip_reason(self) -> None:
        with pytest.raises(ValueError, match="skip_reason"):
            Decision(should_reply=True, reason="接受", skip_reason=SkipReason.EMPTY)

    def test_reply_cannot_be_soft(self) -> None:
        with pytest.raises(ValueError, match="soft"):
            Decision(should_reply=True, reason="接受", soft=True)

    def test_every_builtin_policy_skip_has_reason(self) -> None:
        """所有内置策略产生的 skip 都必须带非空理由与非空 skip_reason。"""
        cases: list[tuple[str, DecisionContext]] = [
            ("empty", ctx(make_incoming(text=""))),
            ("bot_self", ctx(make_incoming(user_id="1"), bot_self_id="1")),
            (
                "allow_list",
                ctx(make_incoming(user_id="x", is_group=False), BehaviorConfig(deny_from=("x",))),
            ),
            (
                "group_guard",
                ctx(
                    make_incoming(is_group=True, channel_id="g1"),
                    BehaviorConfig(group_rules={"g1": GroupRule(enabled=False)}),
                ),
            ),
            ("loop_guard", ctx(make_incoming(), loop_guard=_AlwaysLooping())),
            ("group_fallback", ctx(make_incoming(is_group=True))),
        ]
        for name, c in cases:
            d = build_policy(name).decide(c)
            assert d is not None and d.should_reply is False
            assert d.reason.strip(), f"{name} 的 skip 理由为空"
            assert d.skip_reason is not None, f"{name} 缺 skip_reason"

    def test_skip_reason_values_are_stable(self) -> None:
        assert SkipReason.LLM_DECLINED == "llm_declined"
        assert SkipReason.NOT_MATCHED == "not_matched"
