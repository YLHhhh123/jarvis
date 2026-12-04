"""``router.py``：要不要回 + 分段。"""

from __future__ import annotations

import pytest

from jarvis_adapter.router import BehaviorConfig, Decision, SkipReason, decide, split_text

from .conftest import make_incoming


CFG = BehaviorConfig()


# --------------------------------------------------------------------------- #
# 判定顺序
# --------------------------------------------------------------------------- #


class TestDecide:
    def test_empty_text_skipped(self) -> None:
        d = decide(make_incoming(text=""), CFG)
        assert d.should_reply is False
        assert d.skip_reason is SkipReason.EMPTY
        assert bool(d) is False

    def test_whitespace_text_skipped(self) -> None:
        d = decide(make_incoming(text="   \n "), CFG)
        assert d.skip_reason is SkipReason.EMPTY

    def test_bot_self_skipped(self) -> None:
        """自己发的消息必须挡住——漏了会和平台风控对喷。"""
        d = decide(make_incoming(user_id="999", text="hi"), CFG, bot_self_id="999")
        assert d.should_reply is False
        assert d.skip_reason is SkipReason.BOT_SELF

    def test_bot_self_skipped_even_in_private(self) -> None:
        d = decide(
            make_incoming(user_id="999", text="hi", is_group=False),
            CFG,
            bot_self_id="999",
        )
        assert d.skip_reason is SkipReason.BOT_SELF

    def test_bot_self_skipped_before_group_check(self) -> None:
        """自己发的群消息，即使没 @ 也要报 bot_self 而不是 group_not_mentioned。"""
        d = decide(
            make_incoming(user_id="999", text="hi", is_group=True),
            CFG,
            bot_self_id="999",
        )
        assert d.skip_reason is SkipReason.BOT_SELF

    def test_empty_checked_before_bot_self(self) -> None:
        """空正文优先报 empty——日志的原因要指向真正的事实。"""
        d = decide(make_incoming(user_id="999", text=""), CFG, bot_self_id="999")
        assert d.skip_reason is SkipReason.EMPTY

    def test_empty_bot_self_id_disables_check(self) -> None:
        """插件没自报 bot id 时不能让所有消息都被挡掉。"""
        d = decide(make_incoming(user_id="1", text="hi"), CFG, bot_self_id="")
        assert d.should_reply is True

    def test_private_always_replies(self) -> None:
        d = decide(make_incoming(text="hi", is_group=False), CFG)
        assert d.should_reply is True
        assert d.reason == "私聊"
        assert d.skip_reason is None

    def test_group_mentioned_replies(self) -> None:
        d = decide(make_incoming(text="hi", is_group=True, mentions_me=True), CFG)
        assert d.should_reply is True
        assert d.reason == "被点名"

    def test_group_command_replies(self) -> None:
        d = decide(make_incoming(text="/help", is_group=True, is_command=True), CFG)
        assert d.should_reply is True
        assert d.reason == "指令前缀"

    def test_group_respond_all_replies(self) -> None:
        cfg = BehaviorConfig(group_respond_all=True)
        d = decide(make_incoming(text="随便聊聊", is_group=True), cfg)
        assert d.should_reply is True
        assert d.reason == "群全量响应"

    def test_group_without_mention_skipped(self) -> None:
        d = decide(make_incoming(text="随便聊聊", is_group=True), CFG)
        assert d.should_reply is False
        assert d.skip_reason is SkipReason.GROUP_NOT_MENTIONED

    def test_mentioned_before_command(self) -> None:
        """同时满足时，理由报「被点名」——那个原因更具体。"""
        d = decide(
            make_incoming(text="/help", is_group=True, mentions_me=True, is_command=True),
            CFG,
        )
        assert d.reason == "被点名"

    def test_skip_reason_is_str_enum(self) -> None:
        """值稳定，可以直接当 dict key 做指标聚合。"""
        assert SkipReason.EMPTY == "empty"
        assert SkipReason.GROUP_NOT_MENTIONED.value == "group_not_mentioned"

    def test_decision_helpers(self) -> None:
        r = Decision.reply("私聊")
        assert r.should_reply and r.skip_reason is None
        s = Decision.skip("空", SkipReason.EMPTY)
        assert not s.should_reply and s.skip_reason is SkipReason.EMPTY

    def test_bot_self_id_is_keyword_only(self) -> None:
        """防止 decide(msg, cfg, "123") 把消息 id 当 bot id。"""
        with pytest.raises(TypeError):
            decide(make_incoming(), CFG, "123")  # type: ignore[misc]


class TestBehaviorConfig:
    def test_defaults(self) -> None:
        cfg = BehaviorConfig()
        assert cfg.group_respond_all is False
        assert cfg.max_reply_chars == 1500
        assert cfg.max_concurrency == 8

    def test_reject_bad_limits(self) -> None:
        with pytest.raises(ValueError):
            BehaviorConfig(max_reply_chars=0)
        with pytest.raises(ValueError):
            BehaviorConfig(max_concurrency=0)


# --------------------------------------------------------------------------- #
# 分段
# --------------------------------------------------------------------------- #


def _check_invariants(text: str, limit: int) -> list[str]:
    """每个分段用例都要过的三条硬性质。"""
    parts = split_text(text, limit)
    # 1. 拼接等于原文（一字不丢）
    assert "".join(parts) == text, f"拼接不等于原文: {parts!r}"
    # 2. 每段都不超限
    for seg in parts:
        assert len(seg) <= limit, f"段超长 {len(seg)} > {limit}: {seg!r}"
    # 3. 每段都是完整 UTF-8（能独立 encode/decode，且不含替换符）
    for seg in parts:
        assert "\ufffd" not in seg
        seg.encode("utf-8").decode("utf-8")
    return parts


class TestSplitText:
    def test_short_text_not_split(self) -> None:
        assert split_text("你好世界", 100) == ["你好世界"]

    def test_exact_limit_not_split(self) -> None:
        text = "a" * 50
        assert split_text(text, 50) == [text]

    def test_empty(self) -> None:
        assert split_text("", 10) == []

    def test_limit_must_be_positive(self) -> None:
        with pytest.raises(ValueError):
            split_text("abc", 0)
        with pytest.raises(ValueError):
            split_text("abc", -1)

    def test_split_by_period(self) -> None:
        text = "第一句。第二句。第三句。"
        parts = _check_invariants(text, 10)
        # 「第一句。」5 字符，「第二句。」+ 就超 10 了 -> 两句一段
        assert parts == ["第一句。第二句。", "第三句。"] or parts == [
            "第一句。",
            "第二句。",
            "第三句。",
        ]
        assert len(parts) >= 2

    def test_split_by_newline(self) -> None:
        text = "line one\nline two\nline three\n"
        parts = _check_invariants(text, 12)
        assert all("\n" in p or p.endswith("line three\n") for p in parts)

    def test_split_english_period(self) -> None:
        text = "Hello there. How are you? Fine!"
        parts = _check_invariants(text, 15)
        assert len(parts) >= 3

    def test_packs_multiple_sentences(self) -> None:
        """装箱：能塞就塞，不要一句一条气泡。"""
        text = "一。二。三。"
        parts = split_text(text, 100)
        assert parts == [text]

    def test_long_sentence_split_by_comma(self) -> None:
        text = "这是很长的一句，" * 6 + "结尾。"
        parts = _check_invariants(text, 20)
        assert len(parts) >= 3
        # 至少有一个断点落在逗号后（而不是纯硬切）
        assert any(p.endswith("，") for p in parts)

    def test_no_punctuation_hard_split(self) -> None:
        text = "a" * 100
        parts = _check_invariants(text, 30)
        assert [len(p) for p in parts] == [30, 30, 30, 10]

    def test_chinese_multibyte_never_broken(self) -> None:
        """按字符切不按字节切：每段必须是完整汉字。

        如果实现里写成 ``text.encode()[:limit]``，这里会得到
        ``UnicodeDecodeError``（或段尾出现替换符），因为一个汉字是 3 字节。
        """
        text = "中文测试" * 20  # 80 字符，240 UTF-8 字节
        parts = _check_invariants(text, 7)
        assert len(parts) >= 11
        for p in parts:
            # 每一段都只含「中文测试」四个字里的字，缺一个都说明切坏了
            assert set(p) <= {"中", "文", "测", "试"}

    def test_emoji_not_broken(self) -> None:
        """emoji 是 4 字节 UTF-8，按字节切会切坏。"""
        text = "😀" * 30
        parts = _check_invariants(text, 7)
        assert len(parts) == 5
        for p in parts:
            assert all(ch == "😀" for ch in p)

    def test_mixed_content_invariants(self) -> None:
        text = (
            "这是一段中文，with English words mixed in。"
            "第二段有一个很长的无标点串 " + "x" * 200 + " 结尾！"
        )
        parts = _check_invariants(text, 40)
        assert len(parts) >= 5

    def test_many_punctuation_variants(self) -> None:
        text = "甲！乙？丙.丁?戊!己。"
        parts = _check_invariants(text, 4)
        # 6 个 2 字的原子装箱进上限 4 → 3 段
        assert parts == ["甲！乙？", "丙.丁?", "戊!己。"]

    def test_leading_and_trailing_spaces_preserved(self) -> None:
        """需求：保留原文不丢字。空白也要留着（否则 'a.  B' 会粘成 'a.B'）。"""
        text = "aaaa。    bbbb。"
        parts = _check_invariants(text, 8)
        assert "".join(parts) == text

    def test_single_giant_token(self) -> None:
        """base64/URL 那种一个超长 token。"""
        text = "https://example.com/" + "a" * 300
        parts = _check_invariants(text, 50)
        assert len(parts) >= 7

    def test_semicolon_not_a_break(self) -> None:
        """分号连接同一口气，不该断。"""
        text = "因为甲；所以乙。"
        parts = split_text(text, 100)
        assert parts == [text]

    def test_realistic_long_reply(self) -> None:
        sentence = "这一句有二十个字符左右吧。"
        text = sentence * 100  # 1300 字符
        parts = _check_invariants(text, 200)
        assert all(len(p) <= 200 for p in parts)
        assert "".join(parts) == text
