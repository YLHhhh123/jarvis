"""会话 id 生成与映射。

这是整个适配器里**唯一**决定「记忆是否隔离」的地方，改错一行就会导致
A 的私聊内容漏给 B，或者群里的上下文串到别的群。

规则
----
================  =========================  ==================================
场景               session_id                 记忆语义
================  =========================  ==================================
群聊              ``qq:group:{group_id}``     整群共享一份，像一个群成员
私聊              ``qq:private:{user_id}``    每人独立，绝不串
================  =========================  ==================================

为什么群聊共享、私聊隔离：

- 群里如果按人隔离，bot 就成了「同时和 50 个人各聊各的」，它对张三说过的
  内容李四完全不知道，表现出来就是「刚说的事它立刻忘了」——不像群里的一个人。
- 反过来，私聊如果不隔离，A 跟它说的私事会出现在 B 的对话里，这是隐私事故，
  不是体验问题。

所以这两种语义必须分开，而且在字节层面就不能出现「私聊 session 用了群 id」
这种错误。本模块用显式构造 + 校验把这条路堵死。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping

#: 平台前缀。将来接别的平台（discord/telegram）时靠它区分命名空间。
PLATFORM_QQ = "qq"

_KIND_GROUP = "group"
_KIND_PRIVATE = "private"

#: session_id 的合法形状。用于 parse 与「从外部传入时」的校验。
_SESSION_RE = re.compile(
    r"^(?P<platform>[a-z][a-z0-9_]*)"
    r":(?P<kind>group|private)"
    r":(?P<target>[0-9A-Za-z_\-]+)$"
)


class SessionIdError(ValueError):
    """session_id 生成失败（通常是事件缺字段）。"""


@dataclass(frozen=True, slots=True)
class SessionId:
    """结构化 session id。

    ``str(sid)`` 得到下发给 Jarvis 的字符串。保存成对象而不是裸字符串，
    是为了让「群聊 / 私聊」这个语义在类型层面无法被搞混——裸字符串一多，
    迟早会有人把 group_id 传给私聊分支。
    """

    platform: str
    kind: str
    target: str

    def __str__(self) -> str:
        return f"{self.platform}:{self.kind}:{self.target}"

    @property
    def is_group(self) -> bool:
        return self.kind == _KIND_GROUP

    @property
    def is_private(self) -> bool:
        return self.kind == _KIND_PRIVATE

    def numeric_target(self) -> int:
        """target 转 int（QQ 号/群号都是数字）。非数字时抛错。"""
        try:
            return int(self.target)
        except ValueError as exc:
            raise SessionIdError(f"target 不是数字: {self.target!r}") from exc


def _require_positive_int(event: Mapping[str, Any], key: str) -> str:
    value = event.get(key)
    if value is None or value == "":
        raise SessionIdError(f"事件缺少字段 {key!r}")
    text = str(value).strip()
    if not text:
        raise SessionIdError(f"事件字段 {key!r} 为空")
    # QQ 号一定是正整数；负数/0 说明上游数据有问题，不能静默接受，
    # 否则会生成出一批互相覆盖的 session（-1 和 0 都是「非法但唯一」）。
    try:
        num = int(text)
    except ValueError as exc:
        raise SessionIdError(f"事件字段 {key!r} 不是整数: {text!r}") from exc
    if num <= 0:
        raise SessionIdError(f"事件字段 {key!r} 非正数: {num}")
    return str(num)


def group_session_id(group_id: int | str) -> SessionId:
    """群聊 session：整群共享。"""
    return SessionId(PLATFORM_QQ, _KIND_GROUP, _require_positive_int(
        {"group_id": group_id}, "group_id"
    ))


def private_session_id(user_id: int | str) -> SessionId:
    """私聊 session：每人独立。"""
    return SessionId(PLATFORM_QQ, _KIND_PRIVATE, _require_positive_int(
        {"user_id": user_id}, "user_id"
    ))


def session_id_for_event(event: Mapping[str, Any]) -> SessionId:
    """从一条 OneBot message 事件推导 session_id。

    只处理 ``post_type == "message"``。群聊用 ``group_id``，私聊用 ``user_id``。
    其它 ``message_type``（讨论组、频道）统一抛错——静默降级到某个默认
    session 会让不同来源的消息混进同一份记忆，比直接失败更糟。
    """
    ptype = event.get("post_type")
    if ptype != "message":
        raise SessionIdError(f"不是 message 事件: post_type={ptype!r}")

    message_type = event.get("message_type")
    if message_type == "group":
        return group_session_id(event.get("group_id"))  # type: ignore[arg-type]
    if message_type == "private":
        return private_session_id(event.get("user_id"))  # type: ignore[arg-type]
    raise SessionIdError(f"不支持的 message_type: {message_type!r}")


def parse_session_id(value: str) -> SessionId:
    """解析字符串 session id；格式不对抛 ``SessionIdError``。

    用于把外部（比如运维脚本、日志回放工具）传进来的 id 还原成对象。
    """
    m = _SESSION_RE.match(value)
    if not m:
        raise SessionIdError(f"session_id 格式非法: {value!r}")
    kind = m.group("kind")
    return SessionId(m.group("platform"), kind, m.group("target"))


class SessionIdCache:
    """轻量缓存：把 (message_type, target) 映射到已构造好的 SessionId。

    QQ 号/群号是有限集合，重复构造的开销可以忽略，但缓存能保证**同一个
    群在整个进程生命周期里拿到同一个对象**，方便将来做按 session 的
    指标统计（比如 pending 计数）时用对象身份做 key。缓存没有淘汰逻辑是
    刻意的：一个 QQ 号顶多几十字节，10 万个也不到 10MB。
    """

    def __init__(self) -> None:
        self._store: dict[tuple[str, str], SessionId] = {}

    def get(self, kind: str, target: int | str) -> SessionId:
        key = (kind, str(target))
        cached = self._store.get(key)
        if cached is not None:
            return cached
        if kind == _KIND_GROUP:
            sid = group_session_id(target)
        elif kind == _KIND_PRIVATE:
            sid = private_session_id(target)
        else:
            raise SessionIdError(f"未知 kind: {kind!r}")
        self._store[key] = sid
        return sid

    def for_event(self, event: Mapping[str, Any]) -> SessionId:
        sid = session_id_for_event(event)
        return self.get(sid.kind, sid.target)

    def __len__(self) -> int:
        return len(self._store)

    def clear(self) -> None:
        self._store.clear()
