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

放在框架层之后，平台只需要覆盖`它真的有额外能力的方法`（例如 QQ 的
at 全体、Telegram 的投票），其余全部从 ``send`` 派生。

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

刻意**不复用** ``Pipeline`` 对象：那条管线绑定了一个 ``BrainClient`` 和
判定策略，动作通道不需要（也不该）经过「要不要回这条消息」的判断。
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Mapping, Protocol

from .message import IncomingMessage, MemberRole, OutgoingMessage
from .session import SCOPE_GROUP, SCOPE_PRIVATE, SEP, make_session_id

__all__ = [
    "ActionContext",
    "ActionHandler",
    "PlatformActionError",
    "PlatformCapabilityMissing",
    "PlatformActionHandler",
    "describe_supported_actions",
    "parse_session_id",
    "SUPPORTED_FRAMEWORK_ACTIONS",
]


class PlatformCapabilityMissing(RuntimeError):
    """适配器不支持某个平台动作。

    与 ``platform_api.PlatformCapabilityMissing`` 是**两个不同的异常**：
    那个在插件进程里（面向插件作者），这个在适配器进程里（面向执行部）。
    两者同名是故意的 —— 它们表达的是同一件事，只是处在链路的两端。
    """

    def __init__(self, action: str, *, platform: str = "", detail: str = "") -> None:
        self.action = action
        self.platform = platform
        self.detail = detail
        parts = [f"适配器（平台 {platform or '?'}）不支持动作 {action}"]
        if detail:
            parts.append(detail)
        super().__init__("：".join(parts))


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


#: 框架层**直接实现**的动作。
#:
#: 这些动作只依赖 ``plugin.send()`` 与插件自报的能力，所以任何平台都能
#: 立刻用上 —— 它们的名字与 `platform_api.CATALOG` 一一对应。
SUPPORTED_FRAMEWORK_ACTIONS: tuple[str, ...] = (
    "message.send_text",
    "session.context",
)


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

    判据与 ``PlatformActionHandler.call`` 的**同一份**逻辑：
    ``SUPPORTED_FRAMEWORK_ACTIONS`` 里的全部（它们只依赖 ``send``），
    加上 ``extra``（平台自己提供的方法）里的全部。

    # 为什么不看 ``plugin.supports_voice`` 之类的能力位

    能力位是**粗粒度**的（「能不能发语音」），动作是**细粒度**的
    （「发这个文本到这个会话」）。用一个粗能力位推断细动作，一定会
    在某天猜错（比如「支持语音」不代表「支持给语音配文字说明」）。
    所以 ``message.send_image`` 之类的动作**必须**由平台显式提供。
    """
    actions = list(SUPPORTED_FRAMEWORK_ACTIONS)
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
        "qq.send_group_at_all": plugin.send_group_at_all,
    })
    ```

    ``extra`` 的键是 ``platform_api.CATALOG`` 里的动作名，值是一个
    ``async (params: Mapping) -> Any`` 的可调用对象。这样平台只需实现
    **它自己独有的**动作，通用动作永远从框架派生。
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
        return action in SUPPORTED_FRAMEWORK_ACTIONS or action in self._extra

    async def call(self, action: str, params: Mapping[str, Any] | None = None) -> Any:
        """执行一个动作。不支持就抛 ``PlatformCapabilityMissing``。"""
        params = dict(params or {})

        if action == "message.send_text":
            return await self._send_text(params)
        if action == "session.context":
            return await self._session_context(params)

        handler = self._extra.get(action)
        if handler is None:
            raise PlatformCapabilityMissing(
                action,
                platform=self.platform,
                detail=f"本平台实现的动作：{self.supported_actions()}",
            )
        try:
            return await handler(params)
        except (PlatformCapabilityMissing, PlatformActionError):
            raise
        except Exception as exc:  # noqa: BLE001 - 平台异常统一翻译
            raise PlatformActionError(action, f"{type(exc).__name__}: {exc}") from exc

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
