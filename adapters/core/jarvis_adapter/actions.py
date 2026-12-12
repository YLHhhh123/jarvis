"""平台动作分发器：把 ``platform_api.CATALOG`` 的动作名映射到插件的既有方法。

# 为什么在框架层做，而不是 9 个平台各写一份

适配器框架已经有 9 个平台实现（QQ / Telegram / Discord / Slack / Lark /
钉钉 / 企业微信 / Matrix / iLink），它们各自实现了 ``send``：把一条
``OutgoingMessage`` 发出去。**「发文本」这件事的能力已经存在**，缺的只是
一个「按动作名调用它」的入口。

如果在 9 个平台里各写一份 ``/action`` 的分发，会得到：

- 9 份近乎相同的 ``if action == "message.send_text": await self.send(...)``；
- 9 份各自的错误文案（于是运维看到 9 种「消息发不出去」）；
- 平台新增能力时要改 9 个文件，而**漏掉一个不会有任何症状** ——
  那个平台的插件只是静默地不支持该动作。

# 两层：翻译在这里，传输在平台

拆成两层之后平台只需要实现**两个窄接口，且都带默认实现**：

| 层 | 做什么 | 谁写 |
| --- | --- | --- |
| **翻译**（本文件） | 动作名 + 参数 → 平台的参数形状、参数校验、错误文案 | 框架，一次 |
| **传输**（平台） | ``send_media(msg)``：把带媒体的消息发出去；``call_action(name, params)``：发一个平台原生 action | 平台，各自一次 |

``call_action`` 刻意做成**一个通用方法**而不是「每个动作一个方法」：
QQ 走 OneBot 的 ``call_action``、Telegram 走 ``_post(method, payload)``，
两者都是「发一个具名请求 + 一个参数对象」——那正是同一个形状。
于是框架里的映射表（``QQ_ACTIONS`` / ``TELEGRAM_ACTIONS``）能覆盖十几个
动作，而平台侧只多了一个薄包装。

# 契约

```text
POST /v1/adapter/{id}/action
{"action": "message.send_text", "params": {"chat_id": "123", "text": "hi"}}
→ {"ok": true, "result": {...}}
→ {"ok": false, "error": "..."}
```

# 不支持的动作

``PlatformCapabilityMissing``。这与 ``platform_api`` 的默认客户端同一条
口径：**缺能力必须是显式的、带动作名的异常**，不能静默返回空结果。

# 为什么 ``send_text`` 走 ``plugin.send()`` 而不是新加一个发送方法

``AdapterPlugin.send`` 是所有平台已经实现的东西，而且它处理了框架层
需要的一切（分段由 pipeline 做，重试也在那里）。动作通道只需要构造一条
``OutgoingMessage`` 并调 ``send`` —— 那正是 ``pipeline._deliver`` 在做的事
（见 ``pipeline.py`` 的 ``_send_with_retry``）。

带媒体的消息走 ``plugin.send_media()``（而不是 ``send``）：后者在 9 个平台
里都只发文本，把媒体硬塞进去会让「平台悄悄丢掉图片」变成默认行为。
``send_media`` 的默认实现是**明确报错**，所以不支持的平台会在调用时就
说清楚，而不是发出一条没有图的空消息。
"""

from __future__ import annotations

import inspect
from typing import Any, Awaitable, Callable, Mapping, Protocol

from .message import IncomingMessage, MemberRole, OutgoingMedia, OutgoingMessage
from .session import SCOPE_GROUP, SCOPE_PRIVATE, SEP, make_session_id

__all__ = [
    "ActionContext",
    "ActionHandler",
    "GENERIC_ACTIONS",
    "PLATFORM_ACTION_GROUPS",
    "PlatformActionError",
    "PlatformCapabilityMissing",
    "PlatformActionHandler",
    "QQ_ACTIONS",
    "SUPPORTED_FRAMEWORK_ACTIONS",
    "TELEGRAM_ACTIONS",
    "WEIXIN_ACTIONS",
    "describe_supported_actions",
    "parse_session_id",
]


class PlatformCapabilityMissing(RuntimeError):
    """适配器不支持某个平台动作。

    与 ``platform_api.PlatformCapabilityMissing`` 是**两个不同的异常**：
    那个在插件进程里（面向插件作者），这个在适配器进程里（面向执行部）。
    两者同名是故意的 —— 它们表达的是同一件事，只是处在链路的两端。

    ``missing`` 是本次缺的**具体那一样东西**（平台能力 / 配置 / 协议细节），
    ``hint`` 是插件该怎么降级。两者都进 message，因为「不支持」这句话本身
    对排查没有价值。
    """

    def __init__(
        self,
        action: str,
        *,
        platform: str = "",
        detail: str = "",
        missing: str = "",
        hint: str = "",
    ) -> None:
        self.action = action
        self.platform = platform
        self.detail = detail
        self.missing = missing
        self.hint = hint
        parts = [f"适配器（平台 {platform or '?'}）不支持动作 {action}"]
        if missing:
            parts.append(f"缺什么：{missing}")
        if hint:
            parts.append(f"插件该怎么降级：{hint}")
        if detail:
            parts.append(detail)
        super().__init__("；".join(parts))


class PlatformActionError(RuntimeError):
    """动作执行失败（参数不对、平台拒绝、网络错误）。

    与 ``PlatformCapabilityMissing`` 的区别：
    - **缺能力**是不可恢复的（改代码才行），报错要能指向「谁没实现」；
    - **执行失败**是可重试或可改参数的，报错要带平台给的原始原因。
    """

    def __init__(self, action: str, reason: str) -> None:
        self.action = action
        self.reason = reason
        super().__init__(f"动作 {action} 执行失败：{reason}")


class ActionContext(Protocol):
    """分发器需要的「宿主能力」。由 ``AdapterPlugin`` 满足。"""

    name: str
    is_attached: bool

    async def send(self, msg: OutgoingMessage) -> None: ...


#: 框架层**无条件实现**的通用动作（只依赖 ``plugin.send()`` 与会话 id）。
GENERIC_ACTIONS: tuple[str, ...] = (
    "message.send_text",
    "session.context",
)

#: 框架层实现、但**需要平台提供 ``send_media``** 的通用动作。
MEDIA_ACTIONS: tuple[str, ...] = (
    "message.send_image",
    "message.send_file",
)
#: 框架层实现、但**需要平台提供 ``call_action``** 的平台专属动作。
#:
#: 键是 ``platform_api.CATALOG`` 里的动作名，值是「发给平台的请求」：
#: ``(原生方法名, 参数翻译函数 | None)``。翻译函数拿 ``params``、返回
#: 平台要的参数对象；``None`` 表示原样透传（参数已经同形）。
QQ_ACTIONS: dict[str, tuple[str, Callable[[Mapping[str, Any]], dict[str, Any]] | None]] = {
    "qq.send_group_at_all": (
        "send_group_msg",
        lambda p: {
            "group_id": p["group_id"],
            "message": [
                {"type": "at", "data": {"qq": "all"}},
                {"type": "text", "data": {"text": p["text"]}},
            ],
        },
    ),
    "qq.get_group_member_role": (
        "get_group_member_info",
        lambda p: {"group_id": p["group_id"], "user_id": p["user_id"], "no_cache": True},
    ),
    "qq.send_like": (
        "send_like",
        lambda p: {"user_id": p["user_id"], "times": p["times"]},
    ),
    "qq.get_stranger_info": (
        "get_stranger_info",
        lambda p: {"user_id": p["user_id"]},
    ),
    "qq.get_profile_like": ("get_profile_like", lambda p: {}),
    "qq.set_qq_avatar": (
        "set_qq_avatar",
        # OneBot 这个 action 的参数名是 ``file``（URL / 路径 / base64://）。
        lambda p: {"file": p["image"]},
    ),
    "qq.set_qq_profile": (
        "set_qq_profile",
        lambda p: {"nickname": p["nickname"]},
    ),
    "qq.set_self_longnick": (
        "set_self_longnick",
        lambda p: {"longNick": p["longnick"]},
    ),
    "qq.set_online_status": (
        "set_online_status",
        lambda p: {"status": p["status"], "ext_status": p["ext_status"]},
    ),
}

#: 需要**后处理平台响应**的 QQ 动作：原生 action → 取哪个字段。
QQ_RESULT_FIELDS: dict[str, str] = {
    "qq.get_group_member_role": "role",
}

TELEGRAM_ACTIONS: dict[str, tuple[str, Callable[[Mapping[str, Any]], dict[str, Any]] | None]] = {
    "telegram.set_message_reaction": (
        "setMessageReaction",
        # emoji 为空 = 撤销本 bot 加过的反应，Bot API 用**空数组**表达。
        lambda p: {
            "chat_id": p["chat_id"],
            "message_id": p["message_id"],
            "reaction": (
                [{"type": "emoji", "emoji": p["emoji"]}] if p.get("emoji") else []
            ),
        },
    ),
    "telegram.send_poll": (
        "sendPoll",
        lambda p: {
            "chat_id": p["chat_id"],
            "question": p["question"],
            "options": [{"text": str(x)} for x in p["options"]],
        },
    ),
    "telegram.pin_chat_message": (
        "pinChatMessage",
        # 静默置顶是 Telegram 的常规做法：群里置顶不弹通知。
        lambda p: {
            "chat_id": p["chat_id"],
            "message_id": p["message_id"],
            "disable_notification": True,
        },
    ),
    "telegram.unpin_chat_message": (
        "unpinChatMessage",
        lambda p: {"chat_id": p["chat_id"]},
    ),
    "telegram.create_forum_topic": (
        "createForumTopic",
        lambda p: {"chat_id": p["chat_id"], "name": p["name"]},
    ),
    "telegram.send_url_button": (
        "sendMessage",
        lambda p: {
            "chat_id": p["chat_id"],
            "text": p["text"],
            "reply_markup": {"inline_keyboard": [[{"text": p["text"], "url": p["url"]}]]},
        },
    ),
    "telegram.delete_my_commands": (
        "deleteMyCommands",
        lambda p: {"scope": {"type": "default"}},
    ),
    "telegram.set_my_commands": (
        "setMyCommands",
        lambda p: {
            "commands": [
                {"command": str(item["command"]), "description": str(item["description"])}
                for item in p["commands"]
            ],
            "scope": {"type": "default"},
        },
    ),
}

#: 微信（iLink 扫码登录）动作：与 QQ/TG 同一个 ``call_action`` 机制，
#: 但**方法名就是动作名**（iLink 适配器自己认得这三个），所以翻译是恒等。
WEIXIN_ACTIONS: dict[str, tuple[str, Callable[[Mapping[str, Any]], dict[str, Any]] | None]] = {
    "weixin.request_login_qr": ("weixin.request_login_qr", None),
    "weixin.poll_login": ("weixin.poll_login", None),
    "weixin.create_bot": ("weixin.create_bot", None),
}

#: 平台名 → 该平台的专属动作表。注册时上报用它算「我这个平台支持什么」。
PLATFORM_ACTION_GROUPS: dict[str, dict[str, Any]] = {
    "qq": QQ_ACTIONS,
    "telegram": TELEGRAM_ACTIONS,
    "ilink": WEIXIN_ACTIONS,
}

#: 各平台专属动作的**必需参数**。校验在框架层做（见 ``_check_params``），
#: 这样 9 个平台不用各写一遍 ``if not chat_id``。
ACTION_PARAMS: dict[str, tuple[str, ...]] = {
    # QQ
    "qq.send_group_at_all": ("group_id", "text"),
    "qq.get_group_member_role": ("group_id", "user_id"),
    "qq.send_like": ("user_id", "times"),
    "qq.get_stranger_info": ("user_id",),
    "qq.get_profile_like": (),
    "qq.set_qq_avatar": ("image",),
    "qq.set_qq_profile": ("nickname",),
    "qq.set_self_longnick": ("longnick",),
    "qq.set_online_status": ("status", "ext_status"),
    # Telegram
    "telegram.set_message_reaction": ("chat_id", "message_id", "emoji"),
    "telegram.send_poll": ("chat_id", "question", "options"),
    "telegram.pin_chat_message": ("chat_id", "message_id"),
    "telegram.unpin_chat_message": ("chat_id",),
    "telegram.create_forum_topic": ("chat_id", "name"),
    "telegram.send_url_button": ("chat_id", "text", "url"),
    "telegram.delete_my_commands": (),
    "telegram.set_my_commands": ("commands",),
    # 微信
    "weixin.request_login_qr": ("bot_type",),
    "weixin.poll_login": ("qrcode",),
    "weixin.create_bot": ("config",),
}

#: 「空串是合法值」的参数：(动作名, 参数名) 集合。
#:
#: ``_check_params`` 默认把「缺失 / None / 空串」都判成没给 —— 那对绝大多数
#: 参数是对的（``chat_id=""`` 一定是写错了）。但有几个参数**空串本身就是
#: 语义**：
#:
#: - ``telegram.set_message_reaction`` 的 ``emoji``：目录里写得很清楚
#:   「emoji 为 None 表示撤销本机器人加过的反应」。Bot API 用**空数组**表达
#:   撤销，所以这里必须允许空值，否则「撤销反应」这个功能根本调不到。
#:
#: 这种例外必须**登记**而不是靠 ``params.get(k) is not None`` 之类的宽松判据：
#: 宽松判据会让 ``chat_id=None`` 也溜过去，然后在平台 SDK 里炸出一个
#: 与真实原因无关的错。
OPTIONAL_EMPTY_PARAMS: frozenset[tuple[str, str]] = frozenset(
    {
        ("telegram.set_message_reaction", "emoji"),
    }
)
#:
#: 它只装**不需要平台多写一行代码**的两个：``send`` 是每个插件都必须实现的。
#: 带媒体的两个动作**不在这里**（它们需要平台实现 ``supports_media`` /
#: ``send_media``），但框架同样已经把翻译与校验做好了 —— 见 :data:`MEDIA_ACTIONS`。
#:
#: 为什么分成两个常量而不是合成一个：``SUPPORTED_FRAMEWORK_ACTIONS`` 的语义是
#: 「任何平台都立刻能用」，这个语义被注册逻辑与既有测试依赖。把有前置条件的
#: 动作混进去，会让「为什么这个适配器报了它做不了的动作」变成一个新谜题。
SUPPORTED_FRAMEWORK_ACTIONS: tuple[str, ...] = GENERIC_ACTIONS


def _implements(plugin: Any, attr: str) -> bool:
    """插件**是否覆盖**了基类的某个可选能力方法（而不是继承默认实现）。

    # 为什么不能只看 ``callable(getattr(plugin, attr))``

    ``send_media`` / ``call_action`` 在 ``AdapterPlugin`` 上都有默认实现
    （默认实现是「明确报错」）。于是 ``getattr`` 永远可调用 —— 用它判断
    「这个平台实现了没有」会把**所有**平台都判成「实现了」，
    注册时上报一堆它其实做不了的动作。

    后果比「少报」严重得多：执行部选中它 → 调用 → 平台抛「没实现」，
    插件看到的是一条本该在注册期就出现的失败。

    所以这里比较**定义在哪个类上**：``type(plugin).__mro__`` 里找不到一个
    非 ``AdapterPlugin`` 的定义，就是没实现。

    ``property``（``supports_media``）同样适用：比较的是 property 对象本身。
    """
    from .plugin import AdapterPlugin

    impl = getattr(type(plugin), attr, None)
    base = getattr(AdapterPlugin, attr, None)
    if impl is None or impl is base:
        return False
    return callable(impl) or isinstance(impl, property)


def parse_session_id(session_id: str) -> tuple[str, str, str]:
    """把 ``{platform}:{scope}:{id}`` 拆成三段。

    拆不出来时抛 ``PlatformActionError``：**不猜**。猜错的表现是「消息发到
    了一个不该收的会话」，而那是无法撤回的事故。

    ``{"platform": "", "scope": "", "id": ""}`` 这种输入是插件在私聊里
    忘了填 ``session_id``，报错要指出来。
    """
    parts = session_id.split(SEP)
    if len(parts) != 3 or not all(parts):
        raise PlatformActionError(
            "session.context",
            f"session_id {session_id!r} 不是 `{{platform}}:{{scope}}:{{id}}` 形状"
            f"（期望如 `qq:group:123`）",
        )
    platform, scope, ident = parts
    if scope not in (SCOPE_GROUP, SCOPE_PRIVATE):
        raise PlatformActionError(
            "session.context",
            f"session_id {session_id!r} 的 scope 段必须是 "
            f"{SCOPE_GROUP!r} 或 {SCOPE_PRIVATE!r}，收到 {scope!r}",
        )
    return platform, scope, ident


def describe_supported_actions(plugin: Any, *, extra: Mapping[str, Any] | None = None) -> list[str]:
    """一个插件实际支持哪些动作。注册时上报它。

    # 判据（与 ``PlatformActionHandler.call`` 同一份）

    1. ``GENERIC_ACTIONS`` —— 只依赖 ``send``，任何平台都有；
    2. ``MEDIA_ACTIONS`` —— 需要 ``plugin.supports_media`` 为真
       （默认 False：没说支持就是没实现，不能替它声称）；
    3. 该平台的专属动作 —— 需要 ``plugin.call_action`` 可调用；
    4. ``extra`` —— 平台自己提供的（覆盖同名项）。

    # 为什么不看 ``plugin.supports_voice`` 之类的能力位

    能力位是**粗粒度**的（「能不能发语音」），动作是**细粒度**的
    （「发这个文本到这个会话」）。用一个粗能力位推断细动作，一定会
    在某天猜错（比如「支持语音」不代表「支持给语音配文字说明」）。
    所以媒体与平台专属动作**必须**由平台显式提供方法。
    """
    actions = list(GENERIC_ACTIONS)
    if _implements(plugin, "send_media") and getattr(plugin, "supports_media", False):
        actions.extend(MEDIA_ACTIONS)
    platform = getattr(plugin, "name", "") or ""
    group = PLATFORM_ACTION_GROUPS.get(platform, {})
    if group and _implements(plugin, "call_action"):
        actions.extend(name for name in group if name not in actions)
    if extra:
        for name in extra:
            if name not in actions:
                actions.append(name)
    return actions


class PlatformActionHandler:
    """把动作名分派到插件方法。

    # 用法（框架内部）

    ```python
    handler = PlatformActionHandler(plugin)
    result = await handler.call("message.send_text", {"chat_id": "1", "text": "hi"})
    ```

    # 扩展：平台提供额外动作

    ```python
    handler = PlatformActionHandler(plugin, extra={
        "qq.group_poke": plugin.group_poke,
    })
    ```

    ``extra`` 的键是 ``platform_api.CATALOG`` 里的动作名，值是一个
    ``async (params: Mapping) -> Any`` 的可调用对象。``extra`` **优先于**
    框架内置的两层映射 —— 平台想改写某个动作的行为时用它（例如某个
    OneBot 实现把 ``send_like`` 改名了）。
    """

    def __init__(
        self,
        plugin: ActionContext,
        *,
        extra: Mapping[str, Callable[[Mapping[str, Any]], Awaitable[Any]]] | None = None,
    ) -> None:
        self._plugin = plugin
        self._extra: dict[str, Callable[[Mapping[str, Any]], Awaitable[Any]]] = dict(extra or {})

    @property
    def platform(self) -> str:
        return getattr(self._plugin, "name", "") or ""

    def supported_actions(self) -> list[str]:
        return describe_supported_actions(self._plugin, extra=self._extra)

    def supports(self, action: str) -> bool:
        return action in self.supported_actions()

    async def call(self, action: str, params: Mapping[str, Any] | None = None) -> Any:
        """执行一个动作。不支持就抛 ``PlatformCapabilityMissing``。"""
        params = dict(params or {})

        if action in GENERIC_ACTIONS:
            if action == "message.send_text":
                return await self._send_text(params)
            return await self._session_context(params)

        if action in MEDIA_ACTIONS:
            kind = "image" if action == "message.send_image" else "file"
            return await self._send_media(action, kind, params)

        handler = self._extra.get(action)
        if handler is not None:
            return await self._run_extra(action, handler, params)

        group = PLATFORM_ACTION_GROUPS.get(self.platform, {})
        if action in group:
            return await self._platform_action(action, group[action], params)

        # 既不是通用动作、也不是本平台专属、也没人用 extra 提供。
        # 报错必须能指向「这个平台实际能做什么」。
        raise PlatformCapabilityMissing(
            action,
            platform=self.platform,
            missing=(
                f"本平台（{self.platform or '?'}）没有这个动作。"
                f"平台专属动作按平台名分组（"
                f"{sorted(PLATFORM_ACTION_GROUPS)}），当前平台组"
                f"{'存在' if group else '不存在'}"
                + ("，但插件没有提供 call_action 传输" if group and not callable(
                    getattr(self._plugin, "call_action", None)
                ) else "")
            ),
            hint=f"可用动作：{self.supported_actions()}",
        )

    # -- 内部：三个出口 ----------------------------------------------------- #

    async def _run_extra(
        self,
        action: str,
        handler: Callable[[Mapping[str, Any]], Awaitable[Any]],
        params: Mapping[str, Any],
    ) -> Any:
        try:
            return await handler(params)
        except (PlatformCapabilityMissing, PlatformActionError):
            raise
        except Exception as exc:  # noqa: BLE001 - 平台异常统一翻译
            raise PlatformActionError(action, f"{type(exc).__name__}: {exc}") from exc

    async def _platform_action(
        self,
        action: str,
        spec: tuple[str, Callable[[Mapping[str, Any]], dict[str, Any]] | None],
        params: Mapping[str, Any],
    ) -> Any:
        """平台专属动作：校验参数 → 翻译 → 交给 ``plugin.call_action``。"""
        transport = getattr(self._plugin, "call_action", None)
        if not _implements(self._plugin, "call_action"):
            raise PlatformCapabilityMissing(
                action,
                platform=self.platform,
                missing=(
                    f"平台 {self.platform!r} 的适配器没有实现 call_action 传输。"
                    f"（框架已经把 {action} 翻译好了，缺的只是最后那一跳）"
                ),
                hint="这个动作在本平台不可用；用 message.send_text 发等价内容作为降级。",
            )

        required = ACTION_PARAMS.get(action, ())
        _check_params(action, params, required)

        native, translate = spec
        # 翻译**必须在 try 里**：``_check_params`` 只校验「键在不在、空不空」，
        # 管不了形状。``telegram.set_my_commands`` 的翻译要对每个元素取
        # ``item["command"]``，插件传一个字符串就会抛裸 ``TypeError:
        # string indices must be integers`` —— 那条错到执行部只剩一句
        # Python 内部实现细节，看不出是哪个动作、缺什么、该怎么降级。
        #
        # 这是实测发现的：``set_my_commands`` 传 ``commands="start"`` 时
        # 整个调用链上没有任何一处把它翻译成平台错误。
        try:
            payload = translate(params) if translate is not None else dict(params)
        except (PlatformCapabilityMissing, PlatformActionError):
            raise
        except Exception as exc:  # noqa: BLE001 - 参数形状不对
            raise PlatformActionError(
                action,
                f"参数形状不对，翻译成平台请求时失败：{type(exc).__name__}: {exc}"
                f"（该动作需要 {list(required)}，收到 {sorted(params)}）",
            ) from exc

        try:
            raw = transport(native, payload)
            if inspect.isawaitable(raw):
                raw = await raw
        except (PlatformCapabilityMissing, PlatformActionError) as exc:
            # # 为什么要把异常里的动作名改写回 CATALOG 名
            #
            # 平台的默认 ``call_action`` 只知道自己收到的**原生方法名**
            # （``send_like`` / ``setMessageReaction``），它抛的
            # ``PlatformCapabilityMissing(action="send_like")`` 传到插件手里
            # 时，插件看到的是「不支持 send_like」—— 那既不是 CATALOG 里的
            # 键，也不是插件写过的字符串，排查时无处可查。
            #
            # 实测：``qq.send_like`` 打到没实现 call_action 的平台，错误文案是
            # 「不支持动作 send_like」。插件据此写降级判断必然对不上。
            raise _rebase_action(exc, action, platform=self.platform) from None
        except Exception as exc:  # noqa: BLE001 - 平台异常统一翻译
            raise PlatformActionError(action, f"{type(exc).__name__}: {exc}") from exc

        # 少数动作要把平台响应「投影」成一个更窄的形状：插件要的是 role，
        # 不是整个群成员对象。没写投影的动作原样返回平台结果。
        field = QQ_RESULT_FIELDS.get(action)
        if field is not None:
            if isinstance(raw, Mapping) and field in raw:
                return raw[field]
            raise PlatformActionError(
                action,
                f"平台响应里没有 {field!r} 字段（收到 {sorted(raw) if isinstance(raw, Mapping) else type(raw).__name__}）",
            )
        return raw

    # -- 框架实现的动作 ---------------------------------------------------- #

    async def _send_text(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """``message.send_text``：构造一条 ``OutgoingMessage`` 并 ``send``。"""
        chat_id = params.get("chat_id")
        text = params.get("text")
        if not isinstance(chat_id, str) or not chat_id.strip():
            raise PlatformActionError(
                "message.send_text", f"参数 chat_id 必须是非空字符串，收到 {chat_id!r}"
            )
        if not isinstance(text, str):
            raise PlatformActionError(
                "message.send_text", f"参数 text 必须是字符串，收到 {type(text).__name__}"
            )

        # ``is_group`` 决定平台侧调群发还是私聊。
        #
        # # 为什么可以从 session_id 推，也可以显式传
        #
        # 绝大多数调用方在群里发消息时会带 ``session_id``（执行部按它选路，
        # 所以它一定在）。但动作通道允许「只给 chat_id」—— 那是插件从旧
        # 代码迁过来时的常见形状。这时按「有没有 session_id」判断：
        # 有就信它，没有就默认私聊（猜错的代价比猜成群发小）。
        is_group = bool(params.get("is_group", False))
        session_id = params.get("session_id")
        if isinstance(session_id, str) and session_id:
            _platform, scope, _ident = parse_session_id(session_id)
            is_group = scope == SCOPE_GROUP

        outgoing = OutgoingMessage(
            channel_id=chat_id,
            text=text,
            is_group=is_group,
        )
        try:
            await self._plugin.send(outgoing)
        except (PlatformCapabilityMissing, PlatformActionError):
            raise
        except Exception as exc:  # noqa: BLE001 - 平台异常统一翻译
            # # 为什么在这里翻译而不是让平台自己包
            #
            # 平台的 ``send`` 抛的是它自己的异常族（aiohttp 超时、
            # aiocqhttp 的 action 失败、Telegram 的 400）。让 9 个平台各自
            # 包一遍必然有 9 种文案。统一在这里翻译成 ``PlatformActionError``
            # 之后，执行部看到的永远是同一种形状，而**原始原因一字不差地
            # 留在 reason 里**。
            raise PlatformActionError(
                "message.send_text", f"{type(exc).__name__}: {exc}"
            ) from exc
        return {"sent": True, "chat_id": chat_id, "chars": len(text)}

    async def _send_media(
        self, action: str, kind: str, params: Mapping[str, Any]
    ) -> dict[str, Any]:
        """``message.send_image`` / ``message.send_file``。

        # 参数形状：一个载体字段 + 三个可选

        - 载体：``image`` / ``file`` —— 一个字符串（URL 或本地路径），
          **或者** ``bytes``（动作通道里的调用方已经把内容读出来了）。
        - 可选：``caption``（随媒体发的文字）、``filename``、``content_type``。

        # 为什么需要 ``supports_media``

        ``send`` 在 9 个平台里都只发文本。带媒体的消息如果也走 ``send``，
        平台会**悄悄丢掉**媒体，插件却收到 ``sent: True`` —— 那是最糟的
        失败模式（看起来成功）。所以这里先问 ``supports_media``，
        不支持的平台立刻拿到一条说清「本平台没实现出站媒体」的错误。
        """
        chat_id = params.get("chat_id")
        if not isinstance(chat_id, str) or not chat_id.strip():
            raise PlatformActionError(
                action, f"参数 chat_id 必须是非空字符串，收到 {chat_id!r}"
            )

        carrier_key = "image" if kind == "image" else "file"
        carrier = params.get(carrier_key)
        media = _make_outgoing_media(action, kind, carrier, params)

        if not (getattr(self._plugin, "supports_media", False) and _implements(self._plugin, "send_media")):
            raise PlatformCapabilityMissing(
                action,
                platform=self.platform,
                missing=(
                    f"平台 {self.platform!r} 的适配器没有实现出站媒体"
                    f"（supports_media=False / send_media 用的是默认实现）"
                ),
                hint=(
                    "降级成 message.send_text：把图片/文件的地址或说明当文本发出去，"
                    "并告诉用户「附件请点链接」。"
                ),
            )

        is_group = bool(params.get("is_group", False))
        session_id = params.get("session_id")
        if isinstance(session_id, str) and session_id:
            _platform, scope, _ident = parse_session_id(session_id)
            is_group = scope == SCOPE_GROUP

        outgoing = OutgoingMessage(
            channel_id=chat_id,
            text=str(params.get("text", "") or ""),
            is_group=is_group,
            media=(media,),
        )
        try:
            await self._plugin.send_media(outgoing)
        except (PlatformCapabilityMissing, PlatformActionError):
            raise
        except Exception as exc:  # noqa: BLE001
            raise PlatformActionError(action, f"{type(exc).__name__}: {exc}") from exc
        return {"sent": True, "chat_id": chat_id, "kind": kind}

    async def _session_context(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """``session.context``：把 ``session_id`` 解成结构化的会话元信息。

        # 为什么它是**纯函数**（不查平台 API）

        动作名叫「上下文」，而上下文在框架里是**已经知道的事实**：
        ``session_id`` 的三段就是平台、范围、对象 id。去平台再查一遍
        既慢又可能失败，而且拿回来的东西不会更准。

        需要更多信息（群成员角色之类）的动作在 CATALOG 里另有归属
        （``qq.get_group_member_role``），不要把两件事混进一个动作。
        """
        session_id = params.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            raise PlatformActionError(
                "session.context", f"参数 session_id 必须是非空字符串，收到 {session_id!r}"
            )
        platform, scope, ident = parse_session_id(session_id)
        is_group = scope == SCOPE_GROUP

        # `sender_id` / `message_id` 是**可选**的：动作通道拿不到「当前是谁在
        # 说话」（那是入站消息的属性）。有就带上，没有就留空 —— 编一个假的
        # 比留空危险得多（插件会当真）。
        sender_id = params.get("sender_id", "")
        message_id = params.get("message_id", "")
        role = params.get("role", "")

        return {
            "platform": platform,
            "session_id": session_id,
            "scope": scope,
            "chat_id": ident,
            "group_id": ident if is_group else "",
            "user_id": "" if is_group else ident,
            "is_group": is_group,
            "sender_id": str(sender_id or ""),
            "message_id": str(message_id or ""),
            "role": str(role or ""),
            # `is_admin` 只在明确知道时才为 True：``role`` 由调用方给，
            # 不给就是 `""`（未知），不能默认成管理员。
            "is_admin": str(role or "") in (MemberRole.OWNER.value, MemberRole.ADMIN.value),
        }


def _rebase_action(
    exc: Exception, action: str, *, platform: str = ""
) -> Exception:
    """把平台抛的异常里的**原生方法名**改写回 CATALOG 动作名。

    # 为什么必须改

    框架把 ``qq.send_like`` 翻译成原生 ``send_like`` 再交给平台。平台不认识时
    抛的是「不支持动作 send_like」—— 但 ``send_like`` 既不在 CATALOG 里，
    也不是任何插件写过的字符串。插件拿这条异常做降级判断（`if exc.action ==
    "qq.send_like"`）永远不会命中，而日志里搜 `qq.send_like` 也搜不到它。

    改写之后，链路上每一层看到的名字都是**同一个**（CATALOG 的键）。

    # 为什么是「重建」而不是「改字段再抛自己」

    ``PlatformCapabilityMissing`` 在构造时就把文案拼好了（``super().__init__``），
    改字段不会改 ``args``。重建一份才能保证 ``str(exc)`` 与 ``exc.action``
    说的是同一件事。
    """
    if isinstance(exc, PlatformCapabilityMissing):
        if exc.action == action:
            return exc
        return PlatformCapabilityMissing(
            action,
            platform=exc.platform or platform,
            missing=exc.missing,
            hint=exc.hint,
            detail=exc.detail,
        )
    if isinstance(exc, PlatformActionError):
        if exc.action == action:
            return exc
        return PlatformActionError(action, exc.reason)
    return exc


def _check_params(action: str, params: Mapping[str, Any], required: tuple[str, ...]) -> None:
    """必需参数的非空校验。**只在框架层做一次**。

    空值的判定见 :data:`OPTIONAL_EMPTY_PARAMS`：默认「缺失 / None / 空串」
    都算没给，少数「空串就是语义」的参数例外（必须显式登记）。
    """
    missing = [
        name
        for name in required
        if params.get(name) is None or (params.get(name) == "" and (action, name) not in OPTIONAL_EMPTY_PARAMS)
    ]
    if missing:
        raise PlatformActionError(
            action,
            f"缺少必需参数 {missing}（该动作需要 {list(required)}，"
            f"收到 {sorted(params)}）",
        )


def _make_outgoing_media(
    action: str, kind: str, carrier: Any, params: Mapping[str, Any]
) -> OutgoingMedia:
    """把动作参数里的载体解析成 :class:`OutgoingMedia`。

    ``carrier`` 支持三种形态（与 ``OutgoingMedia`` 的三个载体一一对应）：

    - ``bytes`` → ``data``
    - ``str`` 以 ``http://`` / ``https://`` 开头 → ``url``
    - 其它非空 ``str`` → ``path``

    **不猜**其它形状：``int`` / ``dict`` 之类的输入直接报错。猜错的表现是
    「发出去一个奇怪的文件」，比报错难查得多。
    """
    caption = str(params.get("caption", "") or "")
    filename = str(params.get("filename", "") or "")
    content_type = str(params.get("content_type", "") or "")

    try:
        if isinstance(carrier, (bytes, bytearray)):
            return OutgoingMedia(
                kind=kind,
                data=carrier,
                filename=filename,
                content_type=content_type,
                caption=caption,
            )
        if isinstance(carrier, str) and carrier.strip():
            value = carrier.strip()
            if value.startswith(("http://", "https://")):
                return OutgoingMedia(
                    kind=kind,
                    url=value,
                    filename=filename,
                    content_type=content_type,
                    caption=caption,
                )
            return OutgoingMedia(
                kind=kind,
                path=value,
                filename=filename,
                content_type=content_type,
                caption=caption,
            )
    except Exception as exc:  # noqa: BLE001 - OutgoingMedia 的校验异常统一翻译
        raise PlatformActionError(action, f"媒体参数不合法: {exc}") from exc

    raise PlatformActionError(
        action,
        f"媒体载体必须是 str（URL 或本地路径）或 bytes，收到 {type(carrier).__name__}",
    )
