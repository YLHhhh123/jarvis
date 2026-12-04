"""会话成员目录：记住「谁是谁」。

为什么需要
----------
``IncomingMessage`` 只描述「这一条消息」，但模型经常需要回答两类问题：

- 「刚才说话那个人是谁」（他有句柄吗、是不是机器人、发过几次言）
- 「群里有没有管理员」（我这个回答要不要更客气/更谨慎）

这些信息**每条消息都带着**（同一个人的 role 不会变），但把它们散在
每条消息里模型读不出来——它需要的是一个「成员清单」。所以框架记一份
进程内的名册，按 ``(platform, channel_id)`` 分组。

为什么不做持久化
----------------
跨会话的长期记忆归 Jarvis 记忆库管（那边有真正的存储、去重、检索）。
这里只管**本次进程内**「这次对话里出现过谁」，重启归零是可接受的：
名册的用途是「辅助当前这轮对话」，不是「记住用户档案」。

把它持久化反而有害：Jarvis 记忆库里的结论是经过模型提炼的，而这里的
裸记录（说过几次话）会随时间无限陈旧，两者并存时模型不知道该信哪个。

为什么按 channel 而不是按平台全局分
-----------------------------------
同一个人在 A 群是管理员、在 B 群可能是普通成员；在私聊里没有角色概念。
按 channel 分开才能让「本群成员」这份上下文是准确的。代价是同一个人
在多群会存多份，成员数按「群 × 人」增长——所以有 LRU 上限（见下）。

淘汰策略
--------
每个 channel 一个 ``OrderedDict``，超限时淘汰**最久未被发言激活**的那个
（LRU，``move_to_end`` + ``popitem(last=False)``）。

为什么按「最后发言时间」而不是「首次出现时间」：几百人的群里，活跃的
永远是那几十个。按首次出现淘汰会把刚进来发言的新人挤掉、留下一年前
说过一句话的僵尸——而新人恰恰是当前对话最需要的那一位。

为什么淘汰不通知任何人：``Member`` 是快照（frozen），谁拿到过就归谁，
目录里删掉不影响已经发出去的那份。下次他再说话会被当成新成员重建，
``message_count`` 从 1 开始——这是已知的、可接受的失真。

线程安全
--------
适配器是 asyncio 单线程，但**媒体加工、插件回调、管理接口**可能在不同
线程碰同一个目录（比如运维脚本查 ``stats()``），而且测试里会并发压。
所以全部读写走一把 ``threading.Lock``。

为什么是 ``threading.Lock`` 而不是 ``asyncio.Lock``：这里的临界区是一段
纯内存字典操作（微秒级），没有任何 ``await``，用 ``asyncio.Lock`` 反而
要求调用方必须处在事件循环里。``threading.Lock`` 在两种场景都成立。
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Iterator

from .message import IncomingMessage, MemberRole

#: 每个会话默认最多记多少个成员。
#:
#: 500 的依据：Jarvis 侧真正会看到的群，活跃人数很少超过这个量级；而
#: ``format_context()`` 只取前 20 个，再多也只是占内存。超过就 LRU 淘汰，
#: 不会报错、不会拒绝新成员——「记不下」永远不该变成「服务不可用」。
DEFAULT_MAX_MEMBERS_PER_CHANNEL = 500

#: 会话键：``(platform, channel_id)``。用元组而不是拼字符串，
#: 免得 ``("a:b", "c")`` 与 ``("a", "b:c")`` 撞成同一个键。
ChannelKey = tuple[str, str]


def _now_ms() -> int:
    """当前时间（毫秒，整数）。

    用 ``time.time()`` 而不是 ``time.monotonic()``：这个时间戳会跟
    ``IncomingMessage.timestamp_ms``（墙钟）比较，两者必须是同一套时钟，
    否则「消息比成员记录更新」这类判断会荒谬地恒真或恒假。
    """
    return int(time.time() * 1000)


@dataclass(frozen=True, slots=True)
class Member:
    """一个成员的档案快照。

    **frozen + slots**：与 ``IncomingMessage`` 同样的理由——这是「已经发生
    的事实」，谁拿到都不该改。想更新就由 :meth:`MemberDirectory.remember`
    造一个新的替换掉旧的，目录里的状态因此永远只有一个写入点。
    """

    platform: str
    """平台名，与 ``IncomingMessage.platform`` 一致。"""

    channel_id: str
    """会话 id。群聊是群号，私聊是对方 id。"""

    user_id: str
    """发言者 id。与 ``channel_id`` 一起构成唯一键。"""

    user_name: str
    """最近一次发言时的显示名。

    **会被后来的消息覆盖**：群名片/昵称是可以改的，名册要跟着变。
    所以「按名字找人」找到的是**当前**叫这个名字的人，符合直觉。
    """

    role: MemberRole
    """最近一次见到的角色。同样会被后来的消息覆盖（有人被提拔成管理员）。"""

    handle: str
    """平台侧稳定句柄（``@username`` / Discord username）。空 = 没有。"""

    first_seen_ms: int
    """第一次见到他的时间（毫秒）。**不会被后续消息改动**。"""

    last_seen_ms: int
    """最后一次发言的时间（毫秒）。LRU 淘汰按它排序。"""

    message_count: int
    """在这个会话里说过几句话。只统计被框架接住的（插件层丢掉的不算）。"""

    @property
    def display_name(self) -> str:
        """显示名：``user_name`` 优先，空则回落 ``user_id``。

        与 ``IncomingMessage.display_name`` 同一规则——两处必须是同一套，
        否则「本群成员」清单和消息前缀里会出现两个不同的名字。
        """
        name = (self.user_name or "").strip()
        return name or self.user_id


class MemberDirectory:
    """进程内的成员名册。一个实例可以管所有平台、所有会话。"""

    def __init__(self, *, max_members_per_channel: int = DEFAULT_MAX_MEMBERS_PER_CHANNEL) -> None:
        """构造。

        ``max_members_per_channel`` 小于 1 时按 1 处理：0 或负数会让
        ``popitem()`` 在空字典上抛 ``KeyError``，而「配置写错」不该
        变成「框架崩掉」。夹到 1 的语义是「每个群只记最后说话的那一个」，
        荒诞但可用。
        """
        self._max = max(1, int(max_members_per_channel))
        #: ``{(platform, channel_id): OrderedDict[user_id, Member]}``。
        #: OrderedDict 的键序就是 LRU 序：最左最旧，最右最新。
        self._channels: dict[ChannelKey, OrderedDict[str, Member]] = {}
        self._lock = threading.Lock()

    # -- 写入 -------------------------------------------------------------- #

    def remember(self, msg: IncomingMessage) -> Member:
        """记录发言者，返回其档案（首次见则创建）。

        **名字与角色总是以最新一条消息为准**，``first_seen_ms`` 与
        ``message_count`` 则累加/保留。这一条决定了「有人改了群名片」
        之后清单里显示的是新名字。

        为什么用 ``msg.user_id`` 而不是 ``display_name`` 做键：名字会变、
        会重名，id 才是稳定锚点。名字只用于展示与模糊查找。
        """
        now = _now_ms()
        key: ChannelKey = (msg.platform, msg.channel_id)
        user_id = msg.user_id

        with self._lock:
            members = self._channels.get(key)
            if members is None:
                members = OrderedDict()
                self._channels[key] = members

            existing = members.get(user_id)
            if existing is None:
                member = Member(
                    platform=msg.platform,
                    channel_id=msg.channel_id,
                    user_id=user_id,
                    user_name=msg.user_name,
                    role=msg.role,
                    handle=msg.handle,
                    first_seen_ms=now,
                    last_seen_ms=now,
                    message_count=1,
                )
            else:
                member = Member(
                    platform=existing.platform,
                    channel_id=existing.channel_id,
                    user_id=existing.user_id,
                    user_name=msg.user_name,
                    role=msg.role,
                    handle=msg.handle,
                    first_seen_ms=existing.first_seen_ms,
                    last_seen_ms=now,
                    message_count=existing.message_count + 1,
                )

            members[user_id] = member
            # 移到最右 = 「刚活跃过」。LRU 淘汰靠这个顺序。
            members.move_to_end(user_id)

            # 超限淘汰最久未发言的。``while`` 而不是 ``if``：
            # 万一 max 被改成非正数（构造时已夹到 1，但防御性写 while），
            # 单次 ``if`` 会留下超限状态。
            while len(members) > self._max:
                members.popitem(last=False)

            return member

    def forget_channel(self, platform: str, channel_id: str) -> int:
        """清掉某个会话的成员记录，返回清了几个。

        为什么要这个方法：群被解散、bot 被移出群、或者「清空会话」时，
        名册里的旧数据已经没有任何意义。留着它只会让下一次
        ``format_context()`` 把一年前的人列成「本群成员」。
        """
        with self._lock:
            members = self._channels.pop((platform, channel_id), None)
            return 0 if members is None else len(members)

    # -- 读取 -------------------------------------------------------------- #

    def get(self, platform: str, channel_id: str, user_id: str) -> Member | None:
        """查一个人。没见过（或已被 LRU 淘汰）返回 ``None``。

        **不更新 LRU 序**：查询是旁观行为，不该让一个只被运维脚本翻过的
        僵尸成员挤掉真正在说话的人。
        """
        with self._lock:
            members = self._channels.get((platform, channel_id))
            if members is None:
                return None
            return members.get(user_id)

    def list_members(self, platform: str, channel_id: str) -> list[Member]:
        """按发言次数降序列出成员。

        次数相同时按 ``last_seen_ms`` 降序（更近说话的在前），再按
        ``user_id`` 升序兜底。**必须有确定的最终排序**：否则两次调用的
        顺序可能不同，写进提示词的「本群成员」就会莫名其妙地抖动，
        测试也会间歇性失败。
        """
        with self._lock:
            members = self._channels.get((platform, channel_id))
            if not members:
                return []
            return sorted(
                members.values(),
                key=lambda m: (-m.message_count, -m.last_seen_ms, m.user_id),
            )

    def find_by_name(self, platform: str, channel_id: str, name: str) -> list[Member]:
        """模糊找人：名字**大小写不敏感的子串**匹配。

        为什么是子串而不是精确匹配/前缀：用户在群里叫「张三（产品）」，
        模型或人可能只记得「张三」。子串最贴近「我记不清全名」这个真实
        场景，代价是会多命中——所以返回的是**列表**，由调用方决定怎么办。

        也匹配 ``handle``：Telegram 用户常被按 ``@username`` 称呼。

        ``name`` 为空串或纯空白时返回空列表：空串是所有字符串的子串，
        放行等于「列出所有人」，那是 ``list_members()`` 的活。
        """
        needle = (name or "").strip().casefold()
        if not needle:
            return []
        out: list[Member] = []
        with self._lock:
            members = self._channels.get((platform, channel_id)) or {}
            for member in members.values():
                haystack = f"{member.display_name}\n{member.handle}\n{member.user_id}"
                if needle in haystack.casefold():
                    out.append(member)
        # 与 list_members 同一套排序：越活跃越靠前，结果稳定。
        out.sort(key=lambda m: (-m.message_count, -m.last_seen_ms, m.user_id))
        return out

    def admins(self, platform: str, channel_id: str) -> list[Member]:
        """列出有管理权限的成员（``OWNER`` + ``ADMIN``）。

        注意这只覆盖**说过话的**管理员：名册是被动记录的，没发言的
        管理员不在里面。要拿全量成员列表得调平台 API（那是每个平台的
        事，不是框架的）。这个限制写在 ``format_context`` 的注释里。
        """
        return [
            m
            for m in self.list_members(platform, channel_id)
            if m.role in (MemberRole.OWNER, MemberRole.ADMIN)
        ]

    def stats(self) -> dict[str, int]:
        """``{'channels': n, 'members': n}``。

        ``members`` 是**累计条目数**（同一人在两个群算两个），与
        ``list_members()`` 的语义一致。运维看这个数是为了确认「名册没
        无限膨胀」，而不是「有多少真实用户」。
        """
        with self._lock:
            channels = len(self._channels)
            members = sum(len(bucket) for bucket in self._channels.values())
        return {"channels": channels, "members": members}

    # -- 内部便捷 ---------------------------------------------------------- #

    def __len__(self) -> int:
        """成员条目总数（等于 ``stats()['members']``）。"""
        return self.stats()["members"]

    def channels(self) -> Iterator[ChannelKey]:
        """遍历已知的会话键。测试与运维用；返回的是快照，可安全迭代。"""
        with self._lock:
            keys = list(self._channels.keys())
        return iter(keys)


__all__ = [
    "DEFAULT_MAX_MEMBERS_PER_CHANNEL",
    "ChannelKey",
    "Member",
    "MemberDirectory",
]
