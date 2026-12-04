"""会话 id 生成测试。

重点：群聊共享、私聊隔离、不同群不冲突、非法输入必须报错而不是静默兜底。
"""

from __future__ import annotations

import pytest

from jarvis_qq_adapter.session import (
    PLATFORM_QQ,
    SessionId,
    SessionIdCache,
    SessionIdError,
    group_session_id,
    parse_session_id,
    private_session_id,
    session_id_for_event,
)


def test_group_session_id_format() -> None:
    sid = group_session_id(123456)
    assert str(sid) == "qq:group:123456"
    assert sid.is_group is True
    assert sid.is_private is False
    assert sid.platform == PLATFORM_QQ


def test_private_session_id_format() -> None:
    sid = private_session_id(10001)
    assert str(sid) == "qq:private:10001"
    assert sid.is_private is True
    assert sid.is_group is False


def test_group_and_private_never_collide() -> None:
    """同一个数字，群和私聊必须是两个不同的 session。"""
    assert str(group_session_id(10001)) != str(private_session_id(10001))


def test_different_groups_do_not_collide() -> None:
    assert str(group_session_id(111)) != str(group_session_id(222))


def test_different_users_do_not_collide() -> None:
    assert str(private_session_id(111)) != str(private_session_id(222))


def test_string_and_int_ids_normalize_to_same_session() -> None:
    """NapCat 有时给 int，有时给 str；必须归一。"""
    assert str(group_session_id("123")) == str(group_session_id(123))
    assert str(private_session_id("10001")) == str(private_session_id(10001))


def test_leading_zeros_normalized() -> None:
    assert str(group_session_id("00123")) == "qq:group:123"


def test_session_id_for_group_event() -> None:
    event = {
        "post_type": "message",
        "message_type": "group",
        "group_id": 888888,
        "user_id": 10001,
    }
    sid = session_id_for_event(event)
    assert str(sid) == "qq:group:888888"
    # 群 session 里不含 user_id —— 这是「整群共享」的直接体现
    assert "10001" not in str(sid)


def test_session_id_for_private_event() -> None:
    event = {
        "post_type": "message",
        "message_type": "private",
        "user_id": 10001,
    }
    sid = session_id_for_event(event)
    assert str(sid) == "qq:private:10001"


def test_private_sessions_are_isolated_per_user() -> None:
    a = session_id_for_event(
        {"post_type": "message", "message_type": "private", "user_id": 10001}
    )
    b = session_id_for_event(
        {"post_type": "message", "message_type": "private", "user_id": 10002}
    )
    assert str(a) != str(b)


def test_group_session_shared_across_members() -> None:
    """同一个群里两个人说话 → 同一个 session。"""
    a = session_id_for_event(
        {
            "post_type": "message",
            "message_type": "group",
            "group_id": 888,
            "user_id": 10001,
        }
    )
    b = session_id_for_event(
        {
            "post_type": "message",
            "message_type": "group",
            "group_id": 888,
            "user_id": 10002,
        }
    )
    assert str(a) == str(b)


# --------------------------------------------------------------------------- #
# 非法输入：必须显式失败
# --------------------------------------------------------------------------- #


def test_group_id_missing_raises() -> None:
    with pytest.raises(SessionIdError):
        group_session_id(None)  # type: ignore[arg-type]


def test_group_id_zero_raises() -> None:
    with pytest.raises(SessionIdError):
        group_session_id(0)


def test_group_id_negative_raises() -> None:
    with pytest.raises(SessionIdError):
        group_session_id(-1)


def test_group_id_non_numeric_raises() -> None:
    with pytest.raises(SessionIdError):
        group_session_id("abc")


def test_non_message_event_raises() -> None:
    with pytest.raises(SessionIdError):
        session_id_for_event({"post_type": "notice", "notice_type": "notify"})


def test_unsupported_message_type_raises() -> None:
    """讨论组/频道不能静默降级到某个默认 session。"""
    with pytest.raises(SessionIdError):
        session_id_for_event(
            {"post_type": "message", "message_type": "discuss", "discuss_id": 1}
        )


def test_missing_group_id_in_event_raises() -> None:
    with pytest.raises(SessionIdError):
        session_id_for_event({"post_type": "message", "message_type": "group"})


# --------------------------------------------------------------------------- #
# 解析
# --------------------------------------------------------------------------- #


def test_parse_roundtrip_group() -> None:
    sid = group_session_id(555)
    assert parse_session_id(str(sid)) == sid


def test_parse_roundtrip_private() -> None:
    sid = private_session_id(556)
    assert parse_session_id(str(sid)) == sid


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "qq",
        "qq:group",
        "qq:group:",
        "qq:group:abc!",
        "telegram:channel:1",  # kind 不在白名单
        "QQ:group:1",  # 平台名必须小写
    ],
)
def test_parse_rejects_bad_input(bad: str) -> None:
    with pytest.raises(SessionIdError):
        parse_session_id(bad)


def test_numeric_target() -> None:
    assert group_session_id(777).numeric_target() == 777


# --------------------------------------------------------------------------- #
# 缓存
# --------------------------------------------------------------------------- #


def test_cache_returns_same_object() -> None:
    cache = SessionIdCache()
    a = cache.get("group", 100)
    b = cache.get("group", "100")
    assert a is b
    assert len(cache) == 1


def test_cache_separates_group_and_private() -> None:
    cache = SessionIdCache()
    cache.get("group", 100)
    cache.get("private", 100)
    assert len(cache) == 2


def test_cache_for_event() -> None:
    cache = SessionIdCache()
    sid = cache.for_event(
        {"post_type": "message", "message_type": "private", "user_id": 42}
    )
    assert str(sid) == "qq:private:42"


def test_cache_unknown_kind_raises() -> None:
    cache = SessionIdCache()
    with pytest.raises(SessionIdError):
        cache.get("channel", 1)


def test_cache_clear() -> None:
    cache = SessionIdCache()
    cache.get("group", 1)
    cache.clear()
    assert len(cache) == 0


def test_session_id_is_hashable_and_frozen() -> None:
    """冻结 + 可哈希：可以安全地当 dict key（dispatcher 用它做锁索引）。"""
    sid = group_session_id(1)
    assert sid == group_session_id(1)
    assert hash(sid) == hash(group_session_id(1))
    with pytest.raises(Exception):
        sid.target = "2"  # type: ignore[misc]


def test_session_id_str_stability() -> None:
    """字符串形式必须稳定：它是 Jarvis 侧记忆的主键，变一次就丢一次记忆。"""
    expected = "qq:group:123456"
    assert str(SessionId("qq", "group", "123456")) == expected
    assert str(group_session_id(123456)) == expected
