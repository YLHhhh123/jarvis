"""会话 id 与「喂给大脑的文本」。

这是整个框架里唯一决定**记忆隔离**的地方。改错一行就会导致
A 的私聊内容漏给 B，或者两个群共享同一份上下文。

规则（设计文档第七节）::

    私聊：  {platform}:private:{user_id}
    群聊：  {platform}:group:{channel_id}

**为什么群聊用 channel_id 而不是 user_id**

群里的 bot 应该像「群成员」而不是「同时和 50 个人各聊各的客服」。
如果按人隔离，它对张三说过的话李四完全不知道，表现出来就是
「刚说的事它立刻忘了」。

**为什么私聊必须隔离**

私聊不隔离就是隐私事故，不是体验问题。

**为什么群聊要把发言者写进文本**

群会话共享一份历史，但 Jarvis 看到的是纯文本，它不知道这句话是谁说的。
于是「我明天请假」和「我也请假」会变成两个无主的句子。
框架在群聊里统一加 ``[显示名(user_id)] `` 前缀（:func:`format_for_brain`），
用**文本**承载发言者身份——不改 session 语义，也不依赖模型去猜。

**为什么 id 里不加消息类型以外的任何东西**

session_id 会进 ``DELETE /v1/session/{session_id}`` 的 URL 路径。加时间戳、
加随机后缀都会让「清空会话」变成「清空一个不存在的会话」。
稳定 + 唯一，就这两个要求。
"""

from __future__ import annotations

from .identity import Member, MemberDirectory
from .message import IncomingMessage, MemberRole

#: 分隔符。用 ``:`` 是因为 Jarvis 侧按它切三段，且平台名/user_id 里不会出现。
SEP = ":"

SCOPE_PRIVATE = "private"
SCOPE_GROUP = "group"

#: ``format_context()`` 里默认列多少个成员。
#:
#: 20 的依据：再多的名字也读不出信息，只会把提示词里真正的内容挤下去。
#: 成员越多，这份上下文越该按「谁最活跃 + 谁是管理员」挑，而不是全列。
DEFAULT_CONTEXT_MEMBERS = 20

#: 角色 → 中文标签。``MEMBER`` 刻意**不在**表里（见 :func:`format_context`）。
ROLE_LABELS: dict[MemberRole, str] = {
    MemberRole.OWNER: "群主",
    MemberRole.ADMIN: "管理员",
    MemberRole.BOT: "机器人",
    MemberRole.GUEST: "访客",
}


def make_session_id(msg: IncomingMessage) -> str:
    """由一条消息推出稳定的 session_id。

    - 私聊用 ``user_id``（每人一份独立记忆）
    - 群聊用 ``channel_id``（整群共享一份）

    ``channel_id`` 在群聊场景里是**群**的 id，发言者在 ``user_id``。
    这个约定由 :class:`~jarvis_adapter.message.IncomingMessage` 的字段注释定死，
    插件必须遵守，否则群聊会退化成「按人隔离」（体验问题）或者更糟——
    私聊拿到群 id（隐私问题）。
    """
    scope = SCOPE_GROUP if msg.is_group else SCOPE_PRIVATE
    target = msg.channel_id if msg.is_group else msg.user_id
    return f"{msg.platform}{SEP}{scope}{SEP}{target}"


def format_for_brain(msg: IncomingMessage, *, roles: bool = True) -> str:
    """把消息正文转成喂给 Jarvis 的文本。

    - 群聊：``[角色?显示名(user_id)] 原文``
    - 私聊：原文（一对一没有歧义，加前缀只是噪音）

    显示名优先 ``user_name``，空则用 ``user_id``。

    为什么前缀里同时放名字和 id：名字可以重名（群里两个「小明」），
    也可以改（今天叫「小明」明天叫「明哥」）。id 是稳定锚点，
    模型引用「谁说的」时不会指错人。

    **为什么 ``MEMBER`` 不带角色标记**：如果每句话都变成
    ``[member 小明(1)] 你好``，那条前缀里有一半是「他是普通人」这个
    零信息量的重复。角色标记只在**真的改变含义**时出现——群主和管理员
    说话分量不同，机器人说话要打折。``GUEST`` 同理不标：陌生人不需要
    每句提醒。

    ``roles=False`` 退回旧行为（``[显示名(user_id)] 原文``）：给那些
    「模型被角色前缀搞糊涂了」的场景留一条退路，也是向后兼容的证明。

    为什么正文不做 ``strip()``：插件已经转过一次文本，额外的空白可能是
    代码块缩进或有意的空行。分段那边同理（见 ``router.split_text``）。
    """
    if not msg.is_group:
        return msg.text
    tag = ""
    if roles:
        if msg.role in (MemberRole.OWNER, MemberRole.ADMIN):
            tag = f"{msg.role.value} "
        elif msg.is_bot:
            # ``is_bot`` 优先于 role：平台的 bot 事实比权限判断更可靠
            # （Telegram 的 bot 角色恒 UNKNOWN，但 is_bot 一定准）。
            tag = "bot "
    return f"[{tag}{msg.display_name}({msg.user_id})] {msg.text}"


def _role_label(member: Member) -> str:
    """成员的角色标签。空串 = 不需要标（普通成员 / 未知）。

    ``UNKNOWN`` 与 ``MEMBER`` 都不标：两者对模型来说是同一件事
    ——「按普通成员对待」。把 UNKNOWN 标成「未知」只会让模型在
    回答时加一句「我不确定你有没有权限」，那是最讨厌的那种废话。
    """
    return ROLE_LABELS.get(member.role, "")


def format_context(
    msg: IncomingMessage,
    directory: MemberDirectory,
    *,
    max_members: int = DEFAULT_CONTEXT_MEMBERS,
) -> str:
    """生成「本群成员」上下文段，供注入提示词。

    返回空串表示不需要注入（私聊、或成员太少）。

    为什么要有：模型看到「张三(10001)」不知道他是管理员。
    给它一份成员清单，它才能判断「这个人的话要不要听」。

    为什么私聊返回空串
    ------------------
    一对一里没有「成员」这个概念：``channel_id == user_id``，
    清单只会有一行「你自己」，纯噪音。

    为什么成员太少也返回空串
    ------------------------
    只有一个人在说话的群，清单就是当前发言者的复制粘贴。既然
    ``format_for_brain()`` 已经在消息前缀里给了名字和 id，
    再贴一遍清单只是浪费 token。**阈值是 2**：出现第二个人才说明
    「这里有别人」，清单才开始有信息量。

    格式::

        【本群成员】
        - 张三(10001) 群主 发言 42 次
        - 李四(10002) 管理员 发言 15 次
        - 王五(10003) 发言 3 次

        【当前发言者】张三(10001) 群主

    已知限制：名册是**被动记录**的，只包含说过的成员。没发过言的管理员
    不在清单里——要拿全量得调平台 API，那是各插件的事。
    """
    if not msg.is_group:
        return ""

    # 先取全量再截断：要先知道「总共有几个人」才能判断要不要注入。
    everyone = directory.list_members(msg.platform, msg.channel_id)
    if len(everyone) < 2:
        return ""

    limit = max(1, int(max_members))
    shown = everyone[:limit]

    lines: list[str] = ["【本群成员】"]
    for member in shown:
        label = _role_label(member)
        tail = f" 发言 {member.message_count} 次"
        if label:
            lines.append(f"- {member.display_name}({member.user_id}) {label}{tail}")
        else:
            lines.append(f"- {member.display_name}({member.user_id}){tail}")

    if len(everyone) > len(shown):
        # 明确写出「还有几个没列」：否则模型会以为清单是完整的，
        # 进而自信地说「群里只有这 20 个人」。
        lines.append(f"（另有 {len(everyone) - len(shown)} 人未列出）")

    # 当前发言者单独一段。他一定在 everyone 里（他刚说完话），
    # 但可能在 max_members 截断之外，所以角色标签直接从消息本身取，
    # 不依赖他有没有出现在清单里。
    speaker_label = ROLE_LABELS.get(msg.role, "")
    if not speaker_label and msg.is_bot:
        speaker_label = ROLE_LABELS[MemberRole.BOT]
    lines.append("")
    speaker = f"{msg.display_name}({msg.user_id})"
    lines.append(f"【当前发言者】{speaker} {speaker_label}".rstrip())

    return "\n".join(lines)


__all__ = [
    "DEFAULT_CONTEXT_MEMBERS",
    "ROLE_LABELS",
    "SCOPE_GROUP",
    "SCOPE_PRIVATE",
    "SEP",
    "format_context",
    "format_for_brain",
    "make_session_id",
]
