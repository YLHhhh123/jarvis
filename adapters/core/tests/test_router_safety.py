"""``router.decide()`` 的访问控制与群级规则：判定顺序逐条钉死。

这里的每个用例对应需求里「判断顺序」的一行。顺序是安全边界的一部分，
所以哪怕实现看起来一样，也要逐条写死——将来有人调换两个 ``if``，
必须有一个测试立刻红。
"""

from __future__ import annotations

import pytest

from jarvis_adapter.router import (
    BehaviorConfig,
    GroupRule,
    SkipReason,
    decide,
)

from .conftest import make_incoming


CFG = BehaviorConfig()


# --------------------------------------------------------------------------- #
# 1. 空消息优先于一切
# --------------------------------------------------------------------------- #


class TestOrder_1_Empty:
    def test_empty_before_everything(self) -> None:
        """空消息优先于「自己发的」和「拒绝列表」。"""
        cfg = BehaviorConfig(deny_from=("u1",))
        d = decide(
            make_incoming(text="  ", user_id="u1"),
            cfg,
            bot_self_id="u1",
        )
        assert d.skip_reason is SkipReason.EMPTY


# --------------------------------------------------------------------------- #
# 2. 自己发的
# --------------------------------------------------------------------------- #


class TestOrder_2_BotSelf:
    def test_bot_self_before_deny(self) -> None:
        """自己发的消息即使也在 deny_from 里，理由要报 bot_self（更根本的事实）。"""
        cfg = BehaviorConfig(deny_from=("999",))
        d = decide(make_incoming(user_id="999"), cfg, bot_self_id="999")
        assert d.skip_reason is SkipReason.BOT_SELF


# --------------------------------------------------------------------------- #
# 3. deny 优先于 allow
# --------------------------------------------------------------------------- #


class TestOrder_3_Deny:
    def test_deny_wins_over_allow(self) -> None:
        """同时在两个列表 → DENIED。拉黑是显式意志，不能被白名单覆盖。"""
        cfg = BehaviorConfig(allow_from=("u1", "u2"), deny_from=("u1",))
        d = decide(make_incoming(user_id="u1", is_group=False), cfg)
        assert d.should_reply is False
        assert d.skip_reason is SkipReason.DENIED

    def test_deny_wins_over_group_respond_all(self) -> None:
        """开了群全量响应，被拉黑的人照样不回。"""
        cfg = BehaviorConfig(group_respond_all=True, deny_from=("bad",))
        d = decide(
            make_incoming(user_id="bad", is_group=True, mentions_me=True), cfg
        )
        assert d.skip_reason is SkipReason.DENIED

    def test_deny_applies_to_group_too(self) -> None:
        cfg = BehaviorConfig(deny_from=("bad",))
        d = decide(make_incoming(user_id="bad", is_group=True, mentions_me=True), cfg)
        assert d.skip_reason is SkipReason.DENIED


# --------------------------------------------------------------------------- #
# 4~6. 私聊白名单
# --------------------------------------------------------------------------- #


class TestOrder_4to6_PrivateAllowList:
    def test_private_stranger_blocked_when_allow_list_set(self) -> None:
        cfg = BehaviorConfig(allow_from=("111", "222"))
        d = decide(make_incoming(user_id="999", is_group=False), cfg)
        assert d.should_reply is False
        assert d.skip_reason is SkipReason.NOT_ALLOWED

    def test_private_empty_allow_list_means_everyone(self) -> None:
        """默认值保持旧行为：没配白名单 = 谁都回。"""
        d = decide(make_incoming(user_id="谁是陌生人", is_group=False), CFG)
        assert d.should_reply is True
        assert d.reason == "私聊"

    def test_private_in_allow_list_allowed(self) -> None:
        cfg = BehaviorConfig(allow_from=("111",))
        d = decide(make_incoming(user_id="111", is_group=False), cfg)
        assert d.should_reply is True

    def test_allow_list_does_not_block_groups(self) -> None:
        """allow_from 只管私聊：群里的发言人不在白名单也该正常响应。

        反例一旦成立，白名单会变成「群里只有白名单的人能触发 bot」，
        那是另一条语义（而且会让人以为 bot 坏了）。
        """
        cfg = BehaviorConfig(allow_from=("111",))
        d = decide(
            make_incoming(user_id="999", is_group=True, mentions_me=True), cfg
        )
        assert d.should_reply is True


# --------------------------------------------------------------------------- #
# 7~11. 群级规则
# --------------------------------------------------------------------------- #


class TestOrder_7to11_GroupRules:
    def test_disabled_group_blocks_even_mention(self) -> None:
        cfg = BehaviorConfig(group_rules={"g1": GroupRule(enabled=False)})
        d = decide(
            make_incoming(channel_id="g1", is_group=True, mentions_me=True), cfg
        )
        assert d.should_reply is False
        assert d.skip_reason is SkipReason.GROUP_DISABLED

    def test_disabled_group_blocks_command(self) -> None:
        cfg = BehaviorConfig(group_rules={"g1": GroupRule(enabled=False)})
        d = decide(
            make_incoming(
                channel_id="g1", is_group=True, is_command=True, text="/help"
            ),
            cfg,
        )
        assert d.skip_reason is SkipReason.GROUP_DISABLED

    def test_unlisted_group_uses_default_rule_require_mention(self) -> None:
        cfg = BehaviorConfig()  # default_group_rule = enabled + require_mention
        d = decide(make_incoming(channel_id="不在表里的群", is_group=True), cfg)
        assert d.skip_reason is SkipReason.GROUP_NOT_MENTIONED

    def test_group_require_mention_false_responds_all(self) -> None:
        cfg = BehaviorConfig(group_rules={"g1": GroupRule(require_mention=False)})
        d = decide(make_incoming(channel_id="g1", is_group=True), cfg)
        assert d.should_reply is True
        assert d.reason == "群全量响应"

    def test_group_mention_allowed_when_require_mention(self) -> None:
        cfg = BehaviorConfig(group_rules={"g1": GroupRule(require_mention=True)})
        d = decide(
            make_incoming(channel_id="g1", is_group=True, mentions_me=True), cfg
        )
        assert d.should_reply is True
        assert d.reason == "被点名"

    def test_group_command_allowed_when_require_mention(self) -> None:
        cfg = BehaviorConfig(group_rules={"g1": GroupRule(require_mention=True)})
        d = decide(
            make_incoming(
                channel_id="g1", is_group=True, is_command=True, text="/help"
            ),
            cfg,
        )
        assert d.should_reply is True
        assert d.reason == "指令前缀"

    def test_default_group_rule_can_disable_everything(self) -> None:
        """默认规则也支持整类关闭：适合「先装好、逐个群开通」的部署。"""
        cfg = BehaviorConfig(default_group_rule=GroupRule(enabled=False))
        d = decide(make_incoming(is_group=True, mentions_me=True), cfg)
        assert d.skip_reason is SkipReason.GROUP_DISABLED

    def test_group_rule_overrides_default(self) -> None:
        cfg = BehaviorConfig(
            default_group_rule=GroupRule(enabled=False),
            group_rules={"g1": GroupRule(enabled=True, require_mention=False)},
        )
        assert decide(make_incoming(channel_id="g1", is_group=True), cfg).should_reply
        assert (
            decide(make_incoming(channel_id="g2", is_group=True), cfg).skip_reason
            is SkipReason.GROUP_DISABLED
        )

    def test_global_respond_all_still_works_with_rules(self) -> None:
        """旧开关不被群规则架空：没给它 require_mention=false 时，全局开关仍然生效。"""
        cfg = BehaviorConfig(group_respond_all=True)
        d = decide(make_incoming(channel_id="g1", is_group=True), cfg)
        assert d.should_reply is True


# --------------------------------------------------------------------------- #
# 循环保护的接线位置
# --------------------------------------------------------------------------- #


class TestLoopGuardWiring:
    def test_loop_checked_before_mention_in_group(self) -> None:
        """群聊里循环保护必须早于「被点名」——循环消息几乎必然带 @。"""

        class AlwaysLooping:
            def is_looping(self, msg: object) -> bool:  # noqa: ARG002
                return True

        d = decide(
            make_incoming(is_group=True, mentions_me=True),
            BehaviorConfig(),
            loop_guard=AlwaysLooping(),  # type: ignore[arg-type]
        )
        assert d.skip_reason is SkipReason.LOOP

    def test_loop_checked_after_allow_list_in_private(self) -> None:
        """白名单是更根本的拒绝，先报 NOT_ALLOWED；
        但白名单通过后，私聊也要过循环保护。"""

        class AlwaysLooping:
            def is_looping(self, msg: object) -> bool:  # noqa: ARG002
                return True

        cfg = BehaviorConfig(allow_from=("other",))
        d = decide(
            make_incoming(user_id="u1", is_group=False),
            cfg,
            loop_guard=AlwaysLooping(),  # type: ignore[arg-type]
        )
        assert d.skip_reason is SkipReason.NOT_ALLOWED

        allowed = decide(
            make_incoming(user_id="other", is_group=False),
            cfg,
            loop_guard=AlwaysLooping(),  # type: ignore[arg-type]
        )
        assert allowed.skip_reason is SkipReason.LOOP

    def test_disabled_group_checked_before_loop(self) -> None:
        """群被禁用时，理由报 group_disabled 而不是 loop——管理员关的群与循环无关。"""

        class AlwaysLooping:
            def is_looping(self, msg: object) -> bool:  # noqa: ARG002
                return True

        cfg = BehaviorConfig(group_rules={"g1": GroupRule(enabled=False)})
        d = decide(
            make_incoming(channel_id="g1", is_group=True),
            cfg,
            loop_guard=AlwaysLooping(),  # type: ignore[arg-type]
        )
        assert d.skip_reason is SkipReason.GROUP_DISABLED

    def test_none_guard_means_no_check(self) -> None:
        d = decide(make_incoming(is_group=True, mentions_me=True), CFG, loop_guard=None)
        assert d.should_reply is True


# --------------------------------------------------------------------------- #
# 配置对象本身的校验
# --------------------------------------------------------------------------- #


class TestBehaviorConfigSafety:
    def test_new_defaults_keep_old_behavior(self) -> None:
        """向后兼容的硬指标：不写新字段时，四个新开关都是「不拦人」。"""
        cfg = BehaviorConfig()
        assert cfg.allow_from == ()
        assert cfg.deny_from == ()
        assert cfg.loop_guard_threshold == 3
        assert cfg.group_rules == {}
        assert cfg.default_group_rule == GroupRule(enabled=True, require_mention=True)

    def test_ids_normalized_to_str_tuple(self) -> None:
        """TOML 里写整数 QQ 号、代码里写字符串，比较时必须同形。"""
        cfg = BehaviorConfig(allow_from=[123, " 456 ", 123, ""])
        assert cfg.allow_from == ("123", "456")

    def test_comma_string_accepted(self) -> None:
        cfg = BehaviorConfig(deny_from="1,2 3")
        assert cfg.deny_from == ("1", "2", "3")

    def test_bad_id_type_rejected(self) -> None:
        with pytest.raises(TypeError):
            BehaviorConfig(allow_from=[True])  # type: ignore[list-item]

    def test_threshold_must_be_positive(self) -> None:
        with pytest.raises(ValueError):
            BehaviorConfig(loop_guard_threshold=0)

    def test_group_rules_are_read_only(self) -> None:
        """``frozen`` 挡不住 dict 内部修改，这里补了一层 MappingProxyType。"""
        cfg = BehaviorConfig(group_rules={"g1": GroupRule()})
        with pytest.raises(TypeError):
            cfg.group_rules["g2"] = GroupRule()  # type: ignore[index]

    def test_group_rule_type_checked(self) -> None:
        with pytest.raises(TypeError):
            BehaviorConfig(group_rules={"g1": {"enabled": True}})  # type: ignore[dict-item]

    def test_skip_reason_values_stable(self) -> None:
        """新增值也要是稳定的短串，方便做指标聚合。"""
        assert SkipReason.DENIED == "denied"
        assert SkipReason.NOT_ALLOWED == "not_allowed"
        assert SkipReason.LOOP == "loop"
        assert SkipReason.GROUP_DISABLED == "group_disabled"
