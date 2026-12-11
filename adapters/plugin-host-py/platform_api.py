"""平台调用抽象层：把「我要做什么动作」和「怎么调平台接口」分开。

# 为什么需要这一层

这批从 AstrBot 迁过来的插件，原实现里全是 ``event.call_action("set_group_ban", ...)``
/ ``event.bot.set_qq_avatar(...)`` / ``bot.send_poll(...)`` 这种直连平台 API 的写法。
Jarvis 的 Python 宿主目前只有 ``chat`` / ``hooks`` / ``tools`` 三种能力，
**没有平台调用通道**，所以那些调用在现场根本无处可去。

如果插件里照抄 ``call_action``，写出来的就是一堆调用不存在 API 的代码；
如果用 ``try/except: pass`` 把失败吞掉，用户看到的是"命令没反应"，比报错更难查；
如果返回模拟数据，那就是假实现，接上平台之前没人知道它对不对。

所以这里立一层协议：

    插件  ──要动作──>  PlatformClient.call("qq.send_like", ...)  ──>  平台适配器
                            │
                            └── 没有实现时抛 PlatformCapabilityMissing（说清缺什么）

插件只认动作名，不认平台 SDK。等宿主将来接上平台能力，只要 ``set_client()``
一次注入一个真实现，**这 7 个插件一行都不用改**。

# 动作目录（CATALOG）是唯一真源

每个动作在这里登记一次：名字、语义、必需参数。插件用 ``REQUIRED_ACTIONS``
引用它，README 与测试都拿同一份目录核对 —— 这样"README 说要什么"和
"代码真的调什么"不会分叉。

# 默认客户端是"不支持"

``get_client()`` 的默认值就是 ``UnsupportedPlatformClient``，它 ``supports()``
一律 False、``call()`` 一律抛异常。**没有"悄悄返回 None"的分支**：
缺能力永远是显式的、带动作名的异常。

# 怎么接上真平台（宿主侧，未实现）

    import platform_api

    class MyAdapterClient:
        def supports(self, action):
            return action in {"session.context", "message.send_text"}

        async def call(self, action, **params):
            ...

    platform_api.set_client(MyAdapterClient())

改完立刻生效，插件侧零改动。
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Protocol, runtime_checkable

__all__ = [
    "ActionSpec",
    "CATALOG",
    "PlatformCapabilityMissing",
    "PlatformClient",
    "UnsupportedPlatformClient",
    "call",
    "describe_actions",
    "get_client",
    "missing_actions",
    "require",
    "reset_client",
    "set_client",
    "spec",
    "supports",
]


# ---------------------------------------------------------------------------
# 动作目录
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ActionSpec:
    """一个平台动作的声明。

    ``params`` 是**必需**参数名（顺序即文档里的顺序）。可选参数不进这里 ——
    它不是契约的一部分，插件自己知道该不该传。
    """

    name: str
    summary: str
    params: tuple[str, ...] = ()

    def render(self) -> str:
        """一行人类可读描述，用于异常信息与 README 核对。"""
        if self.params:
            return f"{self.name}({', '.join(self.params)}) —— {self.summary}"
        return f"{self.name}() —— {self.summary}"

    def as_dict(self) -> dict[str, Any]:
        return {"action": self.name, "summary": self.summary, "params": list(self.params)}


def _spec(name: str, summary: str, params: Iterable[str] = ()) -> ActionSpec:
    return ActionSpec(name=name, summary=summary, params=tuple(params))


#: 动作目录。**新增动作只能加在这里**，插件的 README 与测试都引用它。
CATALOG: dict[str, ActionSpec] = {
    # -- 会话上下文（几乎每个插件都要，一次给全） --------------------------
    "session.context": _spec(
        "session.context",
        "当前事件的会话上下文：平台名、会话 id、发送者 id、消息 id、"
        "引用消息 id、是否私聊、是否管理员、管理员角色",
    ),
    # -- 通用出站 ---------------------------------------------------------
    "message.send_text": _spec(
        "message.send_text",
        "向指定会话发送一条纯文本消息",
        ("chat_id", "text"),
    ),
    "message.send_image": _spec(
        "message.send_image",
        "向指定会话发送一张图片（http(s) URL 或本地文件路径）",
        ("chat_id", "image"),
    ),
    # -- 宿主自身的命令表（菜单过滤要用） --------------------------------
    "host.list_commands": _spec(
        "host.list_commands",
        "列出宿主当前注册的全部命令及其元数据"
        "（name / description / aliases / admin_only / parent / enabled / plugin_active）",
    ),
    "host.list_personas": _spec(
        "host.list_personas",
        "列出宿主当前配置的人格（name / prompt），供「人格列表」「切换资料人格」使用",
    ),
    # -- 媒体 -------------------------------------------------------------
    "media.download": _spec(
        "media.download",
        "把一个 http(s) 媒体地址下载到本地路径（用于缓存头像）",
        ("url", "target_path"),
    ),
    # -- 权限（跨群执行要判级别） ----------------------------------------
    "auth.resolve_tier": _spec(
        "auth.resolve_tier",
        "查一个用户的分级权限等级（0=无权限，2=中级超管及以上视为有权限）",
        ("user_id",),
    ),
    # -- 命令执行（跨群） ------------------------------------------------
    "command.dispatch_in_group": _spec(
        "command.dispatch_in_group",
        "在指定群的上下文里执行一条命令串，返回该命令产生的文本结果",
        ("group_id", "command_text"),
    ),
    # -- Telegram ---------------------------------------------------------
    "telegram.set_message_reaction": _spec(
        "telegram.set_message_reaction",
        "给指定消息加 emoji 反应；emoji 为 None 表示撤销本机器人加过的反应",
        ("chat_id", "message_id", "emoji"),
    ),
    "telegram.send_poll": _spec(
        "telegram.send_poll",
        "在指定会话创建投票（2~10 个选项）",
        ("chat_id", "question", "options"),
    ),
    "telegram.pin_chat_message": _spec(
        "telegram.pin_chat_message",
        "置顶指定消息（通常静默置顶）",
        ("chat_id", "message_id"),
    ),
    "telegram.unpin_chat_message": _spec(
        "telegram.unpin_chat_message",
        "取消指定会话的置顶消息",
        ("chat_id",),
    ),
    "telegram.create_forum_topic": _spec(
        "telegram.create_forum_topic",
        "在论坛群里创建新话题（普通群会失败）",
        ("chat_id", "name"),
    ),
    "telegram.send_url_button": _spec(
        "telegram.send_url_button",
        "发送一条带内联 URL 按钮的消息",
        ("chat_id", "text", "url"),
    ),
    "telegram.delete_my_commands": _spec(
        "telegram.delete_my_commands",
        "清空机器人当前注册的命令菜单",
    ),
    "telegram.set_my_commands": _spec(
        "telegram.set_my_commands",
        "覆盖设置机器人命令菜单，参数是 [{command, description}, ...]",
        ("commands",),
    ),
    # -- QQ（OneBot / aiocqhttp 系） --------------------------------------
    "qq.send_group_at_all": _spec(
        "qq.send_group_at_all",
        "在群里发送一条带 @全体成员 段落的群消息（真 @，成员会收到提醒）",
        ("group_id", "text"),
    ),
    "qq.get_group_member_role": _spec(
        "qq.get_group_member_role",
        "查群成员角色（owner / admin / member）",
        ("group_id", "user_id"),
    ),
    "qq.send_like": _spec(
        "qq.send_like",
        "给某个 QQ 用户的名片点赞指定次数；已达上限/无权限时必须抛 LikeRejected",
        ("user_id", "times"),
    ),
    "qq.get_stranger_info": _spec(
        "qq.get_stranger_info",
        "查一个 QQ 用户的资料（至少含 nickname）",
        ("user_id",),
    ),
    "qq.get_profile_like": _spec(
        "qq.get_profile_like",
        "查本机器人收到的名片点赞明细",
    ),
    "qq.set_qq_avatar": _spec(
        "qq.set_qq_avatar",
        "把机器人 QQ 头像设为指定图片（URL 或本地路径）",
        ("image",),
    ),
    "qq.set_qq_profile": _spec(
        "qq.set_qq_profile",
        "设置机器人 QQ 昵称",
        ("nickname",),
    ),
    "qq.set_self_longnick": _spec(
        "qq.set_self_longnick",
        "设置机器人 QQ 个性签名",
        ("longnick",),
    ),
    "qq.set_online_status": _spec(
        "qq.set_online_status",
        "设置机器人 QQ 在线状态（status 与 ext_status 是 QQ 侧的枚举号）",
        ("status", "ext_status"),
    ),
    # -- 微信（weixin_oc 扫码建 bot） ------------------------------------
    "weixin.request_login_qr": _spec(
        "weixin.request_login_qr",
        "申请一个微信机器人登录二维码，返回 "
        "{qrcode, qrcode_img_content, interval}",
        ("bot_type",),
    ),
    "weixin.poll_login": _spec(
        "weixin.poll_login",
        "轮询二维码扫码状态，返回 {status: pending|created|expired|denied, ...}"
        "（created 时带 token / account_id / base_url / user_id）",
        ("qrcode",),
    ),
    "weixin.create_bot": _spec(
        "weixin.create_bot",
        "按配置创建一个微信平台 bot 并热加载，返回 bot_id",
        ("config",),
    ),
}


def spec(name: str) -> ActionSpec:
    """取一个动作声明。没登记就报错 —— 防止插件偷偷调目录外的动作。"""
    try:
        return CATALOG[name]
    except KeyError:
        raise KeyError(
            f"动作 {name!r} 没在 platform_api.CATALOG 里登记。"
            f"已登记的有 {len(CATALOG)} 个：{sorted(CATALOG)}"
        ) from None


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class PlatformCapabilityMissing(RuntimeError):
    """宿主缺少某个平台动作。

    这个异常就是本层的**交付物**：它必须能回答"差什么"，
    而不是只说"失败了"。

        exc.action   -> "qq.send_like"
        exc.params   -> ("user_id", "times") 之类的必需参数名
        exc.summary  -> 这个动作该干什么
        exc.to_dict() -> 直接塞进 ToolResult 的结构化描述
    """

    def __init__(
        self,
        action: str,
        *,
        params: Iterable[str] = (),
        plugin_id: str = "",
        detail: str = "",
        attempted: Mapping[str, Any] | None = None,
    ) -> None:
        self.action = action
        self.params = tuple(params)
        self.plugin_id = plugin_id
        self.detail = detail
        self.attempted = dict(attempted or {})
        super().__init__(self._render())

    def _summary(self) -> str:
        try:
            return spec(self.action).summary
        except KeyError:
            return "（该动作未在 CATALOG 登记）"

    def _render(self) -> str:
        parts = [f"平台能力缺失：需要宿主实现动作 {self.action}"]
        if self.plugin_id:
            parts[0] += f"（插件 {self.plugin_id} 需要）"
        parts.append(f"该动作的语义：{self._summary()}")
        if self.params:
            parts.append("必需参数：" + ", ".join(self.params))
        if self.attempted:
            parts.append("本次调用传入：" + ", ".join(sorted(self.attempted)))
        parts.append(
            "当前宿主只提供 chat / hooks / tools 三种能力，没有平台调用通道；"
            "接上平台适配器后由 platform_api.set_client() 注入即可生效。"
        )
        if self.detail:
            parts.append(f"补充：{self.detail}")
        return "\n".join(parts)

    def to_dict(self) -> dict[str, Any]:
        """结构化形态：工具返回值 / 日志都能直接用。"""
        return {
            "ok": False,
            "error": "platform_capability_missing",
            "action": self.action,
            "summary": self._summary(),
            "params": list(self.params),
            "plugin_id": self.plugin_id,
            "attempted": dict(sorted(self.attempted.items())),
            "message": str(self),
        }


# ---------------------------------------------------------------------------
# 客户端协议
# ---------------------------------------------------------------------------


@runtime_checkable
class PlatformClient(Protocol):
    """平台客户端协议。宿主实现它，插件只用它。

    两个方法都是硬要求：

    - ``supports(action)`` 必须**如实**回答，不能"乐观返回 True" ——
      插件用它决定是否降级（例如 QQ 平台没有 at 段时改发纯文本）。
    - ``call(action, **params)`` 在动作未实现时抛 ``PlatformCapabilityMissing``。
    """

    def supports(self, action: str) -> bool: ...

    async def call(self, action: str, /, **params: Any) -> Any: ...


class UnsupportedPlatformClient:
    """默认客户端：什么都不支持，调用必抛异常。

    刻意**不做**任何形式的假返回。它的存在意义是让"缺能力"变成一条
    带动作名的明确异常，而不是一个静默的空结果。
    """

    #: 写进异常 detail，说明这个默认值从哪来
    reason = "当前宿主没有注入平台客户端（platform_api 的默认实现）"

    def supports(self, action: str) -> bool:
        return False

    async def call(self, action: str, /, **params: Any) -> Any:
        raise PlatformCapabilityMissing(
            action,
            params=spec(action).params if action in CATALOG else (),
            detail=self.reason,
            attempted=params,
        )


# ---------------------------------------------------------------------------
# 进程级客户端注册
# ---------------------------------------------------------------------------

_client: PlatformClient = UnsupportedPlatformClient()


def set_client(client: PlatformClient) -> PlatformClient:
    """注入平台客户端，返回被替换掉的旧客户端。

    校验两个方法都在。传 None 是显式"拆掉平台能力"，也接受。
    """
    global _client
    if client is None:
        _client = UnsupportedPlatformClient()
        return _client
    missing = [name for name in ("supports", "call") if not callable(getattr(client, name, None))]
    if missing:
        raise TypeError(f"平台客户端缺少方法: {missing}（需要 supports / call）")
    previous = _client
    _client = client
    return previous


def get_client() -> PlatformClient:
    """当前平台客户端。默认是不支持任何动作的实现。"""
    return _client


def reset_client() -> None:
    """回到默认（不支持）客户端。测试用。"""
    global _client
    _client = UnsupportedPlatformClient()


def supports(action: str) -> bool:
    """当前客户端是否支持某个动作。插件用它决定降级路径。"""
    return bool(_client.supports(action))


def require(action: str, *, plugin_id: str = "") -> None:
    """确认某个动作可用；不可用立刻抛 ``PlatformCapabilityMissing``。"""
    spec(action)  # 未登记的动作先炸，别等到运行时
    if not _client.supports(action):
        raise PlatformCapabilityMissing(action, params=spec(action).params, plugin_id=plugin_id)


async def call(action: str, /, *, plugin_id: str = "", **params: Any) -> Any:
    """调一个平台动作。

    三步都在这里：动作必须在目录里、客户端必须声称支持、调用结果照原样返回。
    客户端写成同步函数也认（返回 awaitable 才 await）。

    为什么先 ``supports`` 再 ``call``：让"不支持"的错误发生在参数校验之前，
    报错里带的是**动作名**，不是某个 SDK 的 AttributeError。
    """
    declared = spec(action)
    if not _client.supports(action):
        raise PlatformCapabilityMissing(
            action,
            params=declared.params,
            plugin_id=plugin_id,
            attempted=params,
            detail=type(_client).__name__ + " 报告不支持该动作",
        )
    result = _client.call(action, **params)
    if inspect.isawaitable(result):
        return await result
    return result


# ---------------------------------------------------------------------------
# 自检辅助
# ---------------------------------------------------------------------------


def missing_actions(required: Iterable[str]) -> list[str]:
    """给定插件声明的一组必需动作，找出当前客户端缺的（保持声明顺序）。"""
    return [action for action in required if not _client.supports(action)]


def describe_actions(actions: Iterable[str]) -> list[str]:
    """把动作名渲染成人类可读行，README 与工具输出共用。"""
    return [spec(action).render() for action in actions]
