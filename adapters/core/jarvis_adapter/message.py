"""框架与插件之间唯一的消息契约。

两件事在这里被定死：
1. **字段形状**（对应设计文档 3.2 / 3.3）。插件把任意协议的字节翻译成
   :class:`IncomingMessage`，框架只认这个。
2. **字段合法性**。构造即校验，坏数据在插件边界就被挡住，不会带着
   ``channel_id=""`` 一路流到 Jarvis 才炸。

设计取舍
--------
**为什么 ``is_group`` / ``mentions_me`` / ``is_command`` 是布尔而不是判断逻辑**

框架不该知道 Telegram 怎么 @ 人、QQ 群名片长什么样。插件把这些算成
True/False 交上来，Router 就是平台无关的一段 if。需要原始信息（被 @ 了谁、
消息段结构）时走 ``raw``，那是插件自己的地盘。

**为什么 ``frozen=True``**

一条消息进了框架就是只读的历史事实。如果允许中途改 ``text``，那「日志里
记的」和「真正发给 Jarvis 的」就可能不是一回事，排查时序问题会非常痛苦。
需要改文本（比如给群聊加发言者前缀）时由 ``format_for_brain()`` 生成新字符串，
而不是就地改对象。

**为什么 ``slots=True``**

适配器是常驻进程，高峰期每秒可能构造几十上百个消息对象。``slots`` 省掉
每实例的 ``__dict__``，顺手还能防止有人往消息对象上挂临时属性（那是
隐式全局状态，最难的 bug 来源）。

**为什么 ``text`` 允许为空串**

纯图片 / 纯表情 / 纯贴纸的消息转文本后就是空。这是合法输入，由
``router.decide()`` 判成 ``SkipReason.EMPTY`` 跳过。如果在这里抛错，
插件就得自己写一遍「这条要不要上交」的分支——那正是我们想收进框架的
判断。**必填但不允许空**的只有 ``platform`` / ``channel_id`` / ``user_id``：
这三个空掉，消息连「是谁在哪儿说的」都不知道，session_id 都拼不出来。

**为什么媒体是 ``attachments`` 而不是把 URL 塞进 ``text``**

骨架期的占位符方案（``[语音]`` / ``[图片]``）只有一个作用：让模型知道
「这里有个东西」。它丢了最关键的信息——语音里说的是什么。

把媒体拆成结构化的 :class:`MediaAttachment` 之后：

- **插件只负责搬运元信息**（url / bytes / key / MIME），不判断怎么用；
- **框架的 :class:`~jarvis_adapter.media.MediaProcessor` 决定怎么用**
  （语音转写、图片留给大脑层的多模态）；
- ``text`` 里的占位符**仍然保留**，所以老插件不填 ``attachments`` 时
  行为一字不变，新插件则能在不破坏兼容的前提下补上结构化信息。

这是本文件里唯一一处「同一份事实有两个表示」的地方（``text`` 里的
``[语音]`` 与 ``attachments`` 里的 audio 条目），代价是必须接受它俩可能
不同步。选它的理由：向后兼容的价值高于「形状纯净」，而不同步的最坏
后果只是「模型看到占位符但没听到内容」，仍然是今天的行为。

**为什么 ``attachments`` 用 ``tuple`` 而不是 ``list``**

消息是只读事实（见 ``frozen=True`` 那段）。``list`` 意味着拿到消息的人
可以 ``msg.attachments.append(...)``，而那会绕开「构造即校验」。用 tuple
后想让媒体生效的唯一办法是重新构造一条消息，与 ``text`` 的处理方式一致。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from .errors import InvalidMessageError

#: 合法的媒体类型集合。插件填别的值会被 :class:`MediaAttachment` 挡住。
#:
#: 只留这四个：``image`` / ``audio`` / ``video`` / ``file``。刻意不像 MIME
#: 那样细分（``image/gif`` / ``audio/ogg`` 之类走 ``content_type``），因为
#: 框架对媒体的**处理方式**只按这四类分：语音转写、图片交给多模态、
#: 视频与文件暂时只占位。分类太细会让 ``if kind == ...`` 长成一棵树。
MEDIA_KINDS: frozenset[str] = frozenset({"image", "audio", "video", "file"})


class MemberRole(str, Enum):
    """成员在会话里的角色。

    为什么用 ``str`` 混入而不是纯 ``Enum``
    --------------------------------------
    角色最终要变成一段文本（``format_for_brain`` 的 ``admin 张三(1)``），
    也要能被序列化进日志。``str`` 混入让 ``MemberRole.ADMIN`` 直接就是
    ``"admin"``，``f"{role}"`` / ``json.dumps`` 都不用额外转换。

    为什么有 ``GUEST`` 和 ``UNKNOWN`` 两个「非成员」
    ------------------------------------------------
    ``GUEST`` 是**确定的**外部人员（平台的访客/陌生人，语义明确）；
    ``UNKNOWN`` 是**没拿到**（Telegram/Discord 要额外一次 API 才知道权限，
    第一版不查）。把两者合并会让「不知道」被当成「知道他是外人」，
    下游就没法区分「应该去查」和「就是访客」。默认值是 ``UNKNOWN``。
    """

    OWNER = "owner"
    """群主 / 服务器所有者。"""
    ADMIN = "admin"
    """管理员。"""
    MEMBER = "member"
    """普通成员 / 私聊对象 / 无群概念的平台（企业微信、iLink）。"""
    GUEST = "guest"
    """外部访客。平台明确说是外部人时用；拿不到权限信息时用 ``UNKNOWN``。"""
    BOT = "bot"
    """机器人。"""
    UNKNOWN = "unknown"
    """平台没给，或第一版没去查。"""



def _require_non_empty(value: str, field_name: str, cls_name: str) -> None:
    """必填字符串字段校验：必须是 str 且 strip 后非空。"""
    if not isinstance(value, str):
        raise InvalidMessageError(
            f"{cls_name}.{field_name} 必须是字符串，收到 {type(value).__name__}"
        )
    if not value.strip():
        raise InvalidMessageError(f"{cls_name}.{field_name} 不能为空")


@dataclass(frozen=True, slots=True)
class MediaAttachment:
    """一条消息里的媒体附件。

    设计成「要么给 url、要么给 data」的双通道，是因为两条路径各有硬约束：

    - **url**：大文件（视频、几十 MB 的音频）只能走它。框架自己去下载，
      插件不必把整个文件读进内存。
    - **data**：小文件（贴纸、几秒的语音）直接给字节更省事，插件手里本来
      就有；走一次 URL 反而多一跳网络。

    两者可以同时有（``data`` 优先，避免重复下载）。两个都空时这条附件
    仍然是合法的：它至少告诉框架「用户发了个语音」，占位符行为不受影响。

    **不加校验的部分**：``url`` / ``data`` / ``key`` 三者允许全空。
    理由见上——「知道有媒体但拿不到」是真实存在的降级状态（QQ 的语音
    file_id 过期了就是这样），不该让构造成立不了。
    """

    kind: str
    """``"image"`` | ``"audio"`` | ``"video"`` | ``"file"``。见 :data:`MEDIA_KINDS`。"""

    url: str = ""
    """下载地址。插件填，框架用它取字节。空表示拿不到直链。"""

    data: bytes = b""
    """插件已经拿到的字节。非空时框架**不再下载**（省一次往返）。"""

    content_type: str = ""
    """MIME，如 ``"audio/silk"`` / ``"image/jpeg"``。空表示未知。"""

    filename: str = ""
    """原始文件名（有就用）。转写接口靠它判断容器格式，所以值得填。"""

    key: str = ""
    """平台侧的唯一 id（QQ 的 ``file_id``、Telegram 的 ``file_id``）。

    框架不用它做任何判断，留给插件做「重新下载 / 去重 / 日志关联」。
    """

    duration_ms: int = 0
    """时长（音频/视频），毫秒。0 表示未知。"""

    size: int = 0
    """大小，字节。0 表示未知（不拿 ``len(data)`` 自动填——那会让「未知」
    与「刚好这么长」混在一起）。"""

    def __post_init__(self) -> None:
        cls = type(self).__name__
        if not isinstance(self.kind, str):
            raise InvalidMessageError(
                f"{cls}.kind 必须是字符串，收到 {type(self.kind).__name__}"
            )
        if self.kind not in MEDIA_KINDS:
            raise InvalidMessageError(
                f"{cls}.kind = {self.kind!r} 非法，可选 {sorted(MEDIA_KINDS)}"
            )
        for name in ("url", "content_type", "filename", "key"):
            value = getattr(self, name)
            if not isinstance(value, str):
                raise InvalidMessageError(
                    f"{cls}.{name} 必须是字符串，收到 {type(value).__name__}"
                )
        if not isinstance(self.data, (bytes, bytearray)):
            raise InvalidMessageError(
                f"{cls}.data 必须是 bytes，收到 {type(self.data).__name__}"
            )
        # bytearray 是可变对象，进 frozen 数据类会留一个后门（能就地改字节）。
        # 统一转成不可变 bytes，代价是一次拷贝，换来的是「消息是只读事实」成立。
        if isinstance(self.data, bytearray):
            object.__setattr__(self, "data", bytes(self.data))
        for name in ("duration_ms", "size"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool):
                raise InvalidMessageError(
                    f"{cls}.{name} 必须是整数，收到 {type(value).__name__}"
                )
            if value < 0:
                raise InvalidMessageError(f"{cls}.{name} 不能为负，收到 {value}")

    # -- 便捷视图 ---------------------------------------------------------- #

    @property
    def has_bytes(self) -> bool:
        """插件是否已经把字节塞进来了（此时框架不需要下载）。"""
        return bool(self.data)

    @property
    def is_fetchable(self) -> bool:
        """框架能否拿到这条附件的字节（有 data 或有 url）。"""
        return bool(self.data) or bool(self.url)

    def describe(self) -> str:
        """一行摘要，进日志用。**不含 URL 全文**（可能带签名参数）。"""
        where = "bytes" if self.has_bytes else ("url" if self.url else "none")
        return (
            f"{self.kind}({self.content_type or '?'} "
            f"{self.size or len(self.data) or '?'}B via={where})"
        )


@dataclass(frozen=True, slots=True)
class IncomingMessage:
    """一条进站消息。插件产出，框架消费。

    字段分三组（组与组之间只是语义分区，不影响数据行为）：

    - **必填**：``platform`` / ``channel_id`` / ``user_id`` / ``text``
    - **框架语义标记**：``is_group`` / ``mentions_me`` / ``is_command``
    - **插件可选补充**：``user_name`` / ``message_id`` / ``reply_to_id`` /
      ``raw`` / ``timestamp_ms`` / ``attachments``
    """

    # ---- 必填 ----
    platform: str
    """插件名，如 ``"telegram"``。session_id 的第一段，也是日志前缀。"""

    channel_id: str
    """会话所在位置：群 id / 频道 id / 用户 id。

    群聊时这是**群**的 id，不是发言者；发言者在 ``user_id``。
    """

    user_id: str
    """发言者 id。"""

    text: str
    """已转成纯文本的正文。可以是空串（纯图片/表情），Router 会跳过。"""

    # ---- 框架用的语义标记 ----
    is_group: bool = False
    """群 / 频道（True）还是私聊（False）。"""

    mentions_me: bool = False
    """是否点名了机器人。**插件负责算**：@ 提醒、回复机器人、命中昵称都算。"""

    is_command: bool = False
    """是否带指令前缀（``/help``、``!ping`` 之类）。同样由插件算。"""

    # ---- 插件可选的补充 ----
    user_name: str = ""
    """显示名。群名片优先于昵称；空则框架回落到 ``user_id``。"""

    message_id: str = ""
    """原消息 id，用于回复引用。"""

    reply_to_id: str = ""
    """被回复的那条消息 id。"""

    raw: Any = field(default=None, repr=False)
    """原始事件对象，插件自用。框架完全不看它。

    ``repr=False`` 是因为这可能是几十 KB 的协议结构，一旦进日志就会把
    一行 INFO 撑成几百行，反而看不到有用信息。
    """

    timestamp_ms: int = 0
    """消息时间戳（毫秒）。0 表示插件没提供。"""

    attachments: tuple[MediaAttachment, ...] = ()
    """媒体附件。**向后兼容**：老插件不填，``text`` 里还是占位符，行为不变。

    顺序与消息里的出现顺序一致（一条消息可能既有图又有语音）。框架不保证
    按 kind 排序——某些场景下顺序本身就是信息（"先看这张图再听这段"）。
    """

    # ---- 成员身份（追加在末尾，全部有默认值，不破坏位置参数调用） ----

    role: MemberRole = MemberRole.UNKNOWN
    """结构化角色。平台不给就 ``UNKNOWN``。

    **为什么是 ``Enum`` 而不是裸字符串**：角色的取值集合是封闭的
    （六种），字符串会让 ``"管理员"`` / ``"Admin"`` / ``"administrator"``
    这类同义词悄悄扩散，下游每个 ``if`` 都要各猜一遍。枚举让「不知道」
    （``UNKNOWN``）变成一个显式值而不是「空串」，比 ``""`` 更难被忽略。

    **为什么追加在最后**：这个类是按位置参数构造的（插件与测试都这么写），
    把新字段插在中间会让 ``IncomingMessage("p", "c", "u", "t", True)``
    的含义整体错位一格——那种 bug 不会报错，只会静默地把 ``is_group``
    读成别的字段。
    """

    handle: str = ""
    """平台侧稳定句柄（Telegram 的 ``@username``、Discord 的 ``username``）。

    空串表示「这个平台没有 / 这家伙没设」。QQ 与微信系平台恒空——
    它们的 id 本身就是人话（QQ 号），再存一份句柄只是重复。
    """

    is_bot: bool = False
    """发言者是不是另一个机器人。

    与 ``role == MemberRole.BOT`` 的关系：``is_bot`` 是**平台事实**
    （``author.bot`` / ``from.is_bot``），``role`` 是**权限判断**。
    两者可能不同步：Telegram 的 bot 没有 role 信息（``UNKNOWN``）但
    ``is_bot`` 一定准。所以判断「是不是 bot」看 ``is_bot``，
    判断「他有没有权限」看 ``role``。

    注意：真正的 bot 消息大多在插件层就被丢掉了（防循环），
    走到框架的 ``is_bot=True`` 属于少见但合法的情形（比如白名单放行）。
    """

    def __post_init__(self) -> None:
        cls = type(self).__name__
        _require_non_empty(self.platform, "platform", cls)
        _require_non_empty(self.channel_id, "channel_id", cls)
        _require_non_empty(self.user_id, "user_id", cls)
        # text 不校验：空文本是合法输入，判不判由 Router 决定。
        if not isinstance(self.text, str):
            raise InvalidMessageError(
                f"{cls}.text 必须是字符串，收到 {type(self.text).__name__}"
            )
        # attachments 容忍 list/tuple 混入（插件很自然会传 list），
        # 但落到对象上必须是 tuple：见模块注释「为什么用 tuple」。
        if isinstance(self.attachments, (list, tuple)):
            for item in self.attachments:
                if not isinstance(item, MediaAttachment):
                    raise InvalidMessageError(
                        f"{cls}.attachments 里只能是 MediaAttachment，"
                        f"收到 {type(item).__name__}"
                    )
            if not isinstance(self.attachments, tuple):
                object.__setattr__(self, "attachments", tuple(self.attachments))
        else:
            raise InvalidMessageError(
                f"{cls}.attachments 必须是列表或元组，"
                f"收到 {type(self.attachments).__name__}"
            )

        # 身份字段。role 容忍字符串（插件很自然会写 ``role="admin"``），
        # 统一收敛成枚举；枚举化失败说明值本身非法，当场拒绝——
        # 让它一路流到 format_for_brain 才出错，排查成本高得多。
        role = self.role
        if not isinstance(role, MemberRole):
            if isinstance(role, str):
                try:
                    object.__setattr__(self, "role", MemberRole(role.strip().lower()))
                except ValueError as exc:
                    raise InvalidMessageError(
                        f"{cls}.role = {role!r} 非法，可选 "
                        f"{sorted(r.value for r in MemberRole)}"
                    ) from exc
            else:
                raise InvalidMessageError(
                    f"{cls}.role 必须是 MemberRole，收到 {type(role).__name__}"
                )
        if not isinstance(self.handle, str):
            raise InvalidMessageError(
                f"{cls}.handle 必须是字符串，收到 {type(self.handle).__name__}"
            )
        if not isinstance(self.is_bot, bool):
            raise InvalidMessageError(
                f"{cls}.is_bot 必须是布尔，收到 {type(self.is_bot).__name__}"
            )

    # -- 便捷视图 ---------------------------------------------------------- #

    @property
    def display_name(self) -> str:
        """用于「谁说的」的显示名：``user_name`` 优先，空则回落 ``user_id``。"""
        name = (self.user_name or "").strip()
        return name or self.user_id

    @property
    def is_empty(self) -> bool:
        """正文是否为空（等价于 Router 的 EMPTY 判定，供插件自检用）。"""
        return not self.text.strip()

    @property
    def is_privileged(self) -> bool:
        """发言者有没有管理权限（群主 / 管理员）。

        单独给个属性而不是让调用方写 ``role in (...)``：这个判断会在
        提示词注入、权限门禁、审计日志三处各写一遍，写第三遍时就会有人
        忘了 ``OWNER`` 也算管理员。
        """
        return self.role in (MemberRole.OWNER, MemberRole.ADMIN)

    def attachments_of(self, kind: str) -> tuple[MediaAttachment, ...]:
        """取某一类附件（按出现顺序）。``kind`` 见 :data:`MEDIA_KINDS`。"""
        return tuple(a for a in self.attachments if a.kind == kind)

    @property
    def has_voice(self) -> bool:
        """这条消息里有没有语音（``audio`` 附件）。

        语音回复策略（``voice_reply = "when_input_is_voice"``）靠它判断。
        **不看 ``text`` 里的 ``[语音]``**：占位符是给人看的，判断要走结构化数据，
        否则一条正文里碰巧写了「[语音]」的文本消息会被误判。
        """
        return any(a.kind == "audio" for a in self.attachments)

    def replace_text(self, text: str) -> "IncomingMessage":
        """复制一条消息，只换正文。

        转写之后需要「原文 + 转写结果」，而消息是 frozen 的。用
        :func:`dataclasses.replace` 的语义在这里手写一遍，是为了显式列出
        被复制的字段——将来加字段时忘在这里会立刻被类型检查/测试发现，
        而不是被 ``replace()`` 悄悄带过去。
        """
        return IncomingMessage(
            platform=self.platform,
            channel_id=self.channel_id,
            user_id=self.user_id,
            text=text,
            is_group=self.is_group,
            mentions_me=self.mentions_me,
            is_command=self.is_command,
            user_name=self.user_name,
            message_id=self.message_id,
            reply_to_id=self.reply_to_id,
            raw=self.raw,
            timestamp_ms=self.timestamp_ms,
            attachments=self.attachments,
            role=self.role,
            handle=self.handle,
            is_bot=self.is_bot,
        )


@dataclass(frozen=True, slots=True)
class OutgoingMedia:
    """一条**出站**媒体。与入站的 :class:`MediaAttachment` 刻意分成两个类。

    # 为什么不复用 ``MediaAttachment``

    两者的字段集合几乎一样，但**语义方向相反**：

    - ``MediaAttachment.data`` 是「插件已经拿到的字节，框架**不要**再下载」；
    - ``OutgoingMedia.data`` 是「框架要发出去的字节」。

    复用同一个类会让 ``is_fetchable`` 这种**入站专用**的便捷视图出现在
    出站对象上，而它的判断（有 data 或有 url）在出站语境里没有任何意义。
    更糟的是 ``duration_ms`` / ``key`` 这类字段在出站侧永远是 0/空 ——
    一个恒为默认值的字段是「这里有个东西但其实没有」的经典陷阱。

    分成两个类之后，出站侧只需要回答一个问题：**这段媒体的字节从哪来**。

    # 三个载体的优先级

    ``data`` > ``path`` > ``url``。理由与入站侧一致（``data`` 优先避免
    一次多余往返），但多了一个 ``path``：动作通道的调用方手里常有本地文件
    （`media.download` 下来的头像），把它重新读成 bytes 再塞进 JSON 帧
    是纯浪费 —— 适配器进程与宿主同机时直接给路径最省。

    ``kind`` 只允许 :data:`MEDIA_KINDS` 里的四类，与入站同一份集合：
    平台的发送能力也只按这四类分。
    """

    kind: str
    """``"image"`` | ``"audio"`` | ``"video"`` | ``"file"``。见 :data:`MEDIA_KINDS`。"""

    url: str = ""
    """远端地址（http(s)）。平台自己去取。"""

    path: str = ""
    """本地文件路径。与宿主同机时用它省一次读+编码。"""

    data: bytes = b""
    """已经拿到的字节。非空时优先级最高。"""

    filename: str = ""
    """文件名。平台用它决定上传时的名字与（有时）MIME。"""

    content_type: str = ""
    """MIME。空表示未知，由平台自己嗅探。"""

    caption: str = ""
    """随媒体一起发的说明文字。空表示只有媒体。"""

    def __post_init__(self) -> None:
        cls = type(self).__name__
        if not isinstance(self.kind, str):
            raise InvalidMessageError(
                f"{cls}.kind 必须是字符串，收到 {type(self.kind).__name__}"
            )
        if self.kind not in MEDIA_KINDS:
            raise InvalidMessageError(
                f"{cls}.kind = {self.kind!r} 非法，可选 {sorted(MEDIA_KINDS)}"
            )
        for name in ("url", "path", "filename", "content_type", "caption"):
            value = getattr(self, name)
            if not isinstance(value, str):
                raise InvalidMessageError(
                    f"{cls}.{name} 必须是字符串，收到 {type(value).__name__}"
                )
        if not isinstance(self.data, (bytes, bytearray)):
            raise InvalidMessageError(
                f"{cls}.data 必须是 bytes，收到 {type(self.data).__name__}"
            )
        if isinstance(self.data, bytearray):
            object.__setattr__(self, "data", bytes(self.data))
        # 三个载体全空是**非法**的（与入站相反）：入站的「知道有媒体但拿不到」
        # 是真实降级状态，出站的「要发一个既没字节、没路径、也没 URL 的东西」
        # 只可能是调用方写错了 —— 让它在这里就炸，比在平台 SDK 里炸清楚得多。
        if not (self.data or self.path or self.url):
            raise InvalidMessageError(
                f"{cls} 必须给出 data / path / url 之一（kind={self.kind!r}）："
                f"三者全空的媒体发不出去"
            )

    @property
    def has_bytes(self) -> bool:
        return bool(self.data)

    def describe(self) -> str:
        """一行摘要，进日志用。**不含完整 URL**（可能带签名参数）。"""
        where = "bytes" if self.data else ("path" if self.path else "url")
        return f"{self.kind}({self.content_type or '?'} via={where})"


@dataclass(frozen=True, slots=True)
class OutgoingMessage:
    """一条出站消息。框架分段后产出，插件负责真正发出去。

    这里**不带 platform**：框架是按插件回调的（``plugin.send(msg)``），
    插件自己知道自己是哪个平台，再带一个字段只会出现「填错了平台」的新 bug。
    """

    channel_id: str
    """发到哪：群 id / 频道 id / 用户 id，与 IncomingMessage 的语义一致。"""

    text: str
    """要发的这一段正文。长度已由 ``router.split_text()`` 保证不超过
    ``max_reply_chars``。"""

    is_group: bool = False
    """走群发还是私聊。插件据此选 API（``send_group_msg`` vs
    ``send_private_msg``）。"""

    reply_to_id: str = ""
    """想引用回复时填原消息 id；空表示普通发送。"""

    as_voice: bool = False
    """要发语音而不是文字。

    这条标记只表达**意图**，音频字节由管线在发送前生成并交给
    ``plugin.send_voice()``。为什么不在消息里带音频：同一段文字可能被
    分段成多条，而语音只对最后一段有意义；把字节塞进消息对象会让
    「这条到底是文字还是语音」在分段逻辑里变成两套分支。

    ``send()`` 的实现**应当忽略**这个字段（它只发文字）。想支持语音的插件
    覆盖 ``send_voice()``，框架会优先走那条路。
    """

    media: tuple[OutgoingMedia, ...] = ()
    """要随这条消息一起发出去的媒体（图 / 音频 / 视频 / 文件）。

    # 为什么是「追加在最后」而不是加在 ``text`` 后面

    本类是**按位置参数**构造的（``OutgoingMessage("c", "hi")``，
    测试与插件都这么写）。把新字段插在中间会让
    ``OutgoingMessage("c", "hi", True)`` 的含义整体错位一格 —— 那种
    bug 不报错，只是静默地把 ``is_group`` 读成别的东西。

    # 为什么是 tuple

    与 ``IncomingMessage.attachments`` 同一条理由：出站消息一旦构造就是
    「要发出去的事实」，允许 ``append`` 会让「日志里记的」和「真正发的」
    分叉。

    # 空 tuple 的含义

    「这条消息没有媒体」—— 也就是 ``message.send_text`` 的全部历史行为。
    老插件不填它，行为一字不变（这是它能安全加进来的前提）。
    """

    def __post_init__(self) -> None:
        cls = type(self).__name__
        _require_non_empty(self.channel_id, "channel_id", cls)
        if not isinstance(self.text, str):
            raise InvalidMessageError(
                f"{cls}.text 必须是字符串，收到 {type(self.text).__name__}"
            )
        if isinstance(self.media, (list, tuple)):
            for item in self.media:
                if not isinstance(item, OutgoingMedia):
                    raise InvalidMessageError(
                        f"{cls}.media 里只能是 OutgoingMedia，"
                        f"收到 {type(item).__name__}"
                    )
            if not isinstance(self.media, tuple):
                object.__setattr__(self, "media", tuple(self.media))
        else:
            raise InvalidMessageError(
                f"{cls}.media 必须是列表或元组，收到 {type(self.media).__name__}"
            )

    # -- 便捷视图 ---------------------------------------------------------- #

    @property
    def has_media(self) -> bool:
        """这条消息是不是带媒体。平台实现的 ``send`` 用它选分支。"""
        return bool(self.media)

    def media_of(self, kind: str) -> tuple[OutgoingMedia, ...]:
        """取某一类媒体（按顺序）。"""
        return tuple(m for m in self.media if m.kind == kind)


__all__ = [
    "MEDIA_KINDS",
    "IncomingMessage",
    "MediaAttachment",
    "MemberRole",
    "OutgoingMedia",
    "OutgoingMessage",
]
