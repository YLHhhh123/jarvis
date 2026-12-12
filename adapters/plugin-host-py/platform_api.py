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

# 三类动作必须分清（这次拆分的主因）

动作名看起来都一样（``a.b`` 的形状），但**背后要走的链路完全不同**：

| 类别 | 动作 | 链路 | 在哪个模块 |
| --- | --- | --- | --- |
| **平台动作**（23 个） | ``message.*`` / ``session.context`` / ``qq.*`` / ``telegram.*`` / ``weixin.*`` | 宿主 → 内核 → 执行部 → **适配器** | 本模块 ``CATALOG`` |
| **宿主能力**（4 个） | ``host.list_commands`` / ``host.list_personas`` / ``media.download`` / ``auth.resolve_tier`` | 宿主 → **内核查询** | :mod:`host_api` |
| **内核概念**（1 个） | ``command.dispatch_in_group`` | 不存在 | :mod:`host_api` 里明确的 unsupported |

混在一个 ``CATALOG`` 里的代价是真实的：插件作者按名字调用却不知道要走哪条路；
运维看到 ``PlatformCapabilityMissing`` 不知道该查适配器还是查宿主配置。

# 兼容性：61 个已移植插件一行不改

它们的调用点写的是 ``platform_api.call("host.list_commands")``。本模块的
:func:`call` / :func:`supports` / :func:`require` / :func:`missing_actions` /
:func:`describe_actions` 在本地未命中时**转发**到 :mod:`host_api`，
:func:`call` 还会记一条 deprecation 日志（每个动作只记一次）。

抛出来的 ``HostCapabilityMissing`` 是 ``PlatformCapabilityMissing`` 的子类，
所以老的 ``except`` 照样接住 —— 但它是可区分的类型，日志能看出「宿主缺能力」
还是「平台缺能力」。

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

改完立刻生效，插件侧零改动。宿主能力的真实现注入见 :mod:`host_api`。
"""

from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Protocol, runtime_checkable

_logger = logging.getLogger(__name__)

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
    "known_any",
    "spec",
    "spec_any",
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


#: 动作目录。**新增平台动作只能加在这里**，插件的 README 与测试都引用它。
#:
#: # 这里只装「平台动作」（23 个）
#:
#: 判据只有一个：**它是否需要某个平台适配器在线才能做**。
#:
#: - ``message.*`` / ``session.context`` / ``qq.*`` / ``telegram.*`` / ``weixin.*``
#:   全部满足 —— 它们最终都会变成 ``POST /v1/adapter/{id}/action``。
#:
#: 另外两类曾经混在这里，现在搬走了（见模块头「三类动作」）：
#:
#: - **宿主能力**（``host.list_commands`` / ``host.list_personas`` /
#:   ``media.download`` / ``auth.resolve_tier``）→ :mod:`host_api`
#: - **内核概念**（``command.dispatch_in_group``）→ :mod:`host_api` 里一条
#:   明确的 unsupported 记录，因为 Jarvis 没有命令分发器
#:
#: 为了不破坏已经写好的插件，:func:`call` 在本地目录未命中时会**转发**
#: 到 :mod:`host_api` 并记一条 deprecation 日志。见 :func:`call`。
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
        "向指定会话发送一张图片（http(s) URL、本地文件路径或原始字节）",
        ("chat_id", "image"),
    ),
    "message.send_file": _spec(
        "message.send_file",
        "向指定会话发送一个文件（http(s) URL、本地文件路径或原始字节）",
        ("chat_id", "file"),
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
    """取一个动作声明。平台动作直接给，**宿主能力转发**到 :mod:`host_api`。

    # 为什么转发（与 ``call`` / ``supports`` 同一条理由）

    ``spec`` 在插件里几乎全是**内省**用途：渲染 README、给用户看「这个动作
    要什么参数」、自检「我要的动作登记了吗」。61 个已移植插件里有一批把
    平台动作与宿主能力写在同一个 ``REQUIRED_ACTIONS`` 里，然后逐个
    ``spec()`` 一遍（``tg-kit`` 的清单就是）。只查本地目录会让这类调用
    直接 KeyError —— 那是纯展示路径上的崩溃。

    所以这里与 :func:`call` 一致：本地没有就问 :mod:`host_api`。
    真正用来区分「哪一类」的是 :data:`CATALOG` 的成员关系，不是这个函数。
    """
    return spec_any(name)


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
    """当前客户端是否支持某个动作。插件用它决定降级路径。

    # 宿主能力也答（兼容转发）

    ``supports`` 是``call`` 之前的**决策点**：插件用它选路径
    （``if platform_api.supports("host.list_commands"): 用真实命令表 else: 走内置``）。
    如果这里对宿主能力一律回 False，那些已经写好的插件会**静默走降级分支** ——
    功能看起来"能用"，但永远用不到真实数据，而且没有任何报错。

    所以宿主能力在这里也转发到 :mod:`host_api.supports`。这条转发**不告警**：
    它每秒可能被问几十次，而 ``call`` 那条转发已经说过「该改哪里」了。
    """
    if action in CATALOG:
        return bool(_client.supports(action))
    import host_api

    if host_api.is_host_action(action):
        return host_api.supports(action)
    return False


def require(action: str, *, plugin_id: str = "") -> None:
    """确认某个动作可用；不可用立刻抛 ``PlatformCapabilityMissing``。

    宿主能力同样转发（见 :func:`supports` 的注释）—— 抛出来的是
    ``HostCapabilityMissing``，它是本模块异常的**子类**，老的 ``except``
    照样接住。
    """
    if action not in CATALOG:
        import host_api

        if host_api.is_host_action(action):
            host_api.require(action, plugin_id=plugin_id)
            return
    spec(action)  # 未登记的动作先炸，别等到运行时
    if not _client.supports(action):
        raise PlatformCapabilityMissing(action, params=spec(action).params, plugin_id=plugin_id)


async def call(action: str, /, *, plugin_id: str = "", **params: Any) -> Any:
    """调一个平台动作。

    三步都在这里：动作必须在目录里、客户端必须声称支持、调用结果照原样返回。
    客户端写成同步函数也认（返回 awaitable 才 await）。

    为什么先 ``supports`` 再 ``call``：让"不支持"的错误发生在参数校验之前，
    报错里带的是**动作名**，不是某个 SDK 的 AttributeError。

    # 兼容转发（重要）

    这个目录**只剩平台动作**（见 ``CATALOG`` 的注释）。宿主能力搬到了
    :mod:`host_api`，但已经移植的 61 个插件里写的是
    ``platform_api.call("host.list_commands")`` —— **它们一行都不用改**。

    未命中本地目录的名字在这里被分类处理：

    1. ``host_api`` 认识它（宿主动作，或明确不支持的内核动作）→ **转发**过去，
       并记一条 deprecation 日志，说清「这个动作将迁到 host_api」；
    2. 两边都不认识 → ``KeyError``（与改造前完全一致，拼错动作名照样立刻炸）。

    转发**不改异常类型**：``HostCapabilityMissing`` 是
    ``PlatformCapabilityMissing`` 的子类，所以老的 ``except`` 照样接得住，
    但日志与结构化字段能区分出「这是宿主侧缺能力」。

    为什么用 warn 而不是 error：这是一条**可用的**路径（插件工作正常），
    只是调用点该更新。用 error 会让 61 个插件的每次调用都刷一条错误，
    把真正的错误埋掉。
    """
    declared = CATALOG.get(action)
    if declared is None:
        # `**params` 而不是 `params=params` —— 后者会把整个 dict 收成一个
        # 名叫 `params` 的键，下游拿到的就是 `{'params': {...}}` 而不是
        # 真实的参数。这个 bug 的症状是「插件收到的参数多了一层包装」，
        # 而调用链上看不出来（`**params` 的签名会照单全收）。
        return await _forward_to_host(action, plugin_id=plugin_id, **params)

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


#: 已经因为「转发到 host_api」而告警过的动作名。
#:
#: # 为什么只告警一次
#:
#: 一个插件在每轮对话里都可能调 ``host.list_commands``。每次 warn 会让日志
#: 变成一片重复行，反而看不见第一条（那一条才有「该改哪里」的信息）。
#: 记集合是有意的全局状态：它只增不减，量级等于 CATALOG 的大小（二十几）。
_WARNED_FORWARDED: set[str] = set()


def spec_any(action: str):
    """查任一动作的 ``ActionSpec`` —— 平台动作或宿主能力。

    # 为什么需要它

    拆分之后 ``CATALOG`` 只装平台动作，宿主能力搬到了 :mod:`host_api`。
    但 61 个已移植插件里大量写着 ``platform_api.spec("command.dispatch_in_group")``
    与 ``action in platform_api.CATALOG`` —— 那些是**内省**用途（给用户
    展示「这个动作需要什么参数」「它在不在目录里」），不是真的调用。

    让它们逐个改成 `host_api` 既无意义又容易漏。这个函数就是那条兼容通道：
    平台动作走 ``spec``，宿主能力走 ``host_api.spec``。

    **注意**：明确不支持的内核动作（``host_api.UNSUPPORTED``）在这里也会
    返回一个虚拟的 ``ActionSpec`` —— 因为对「内省」来说，知道「它存在但没人
    实现」比抛 KeyError 有用得多。真调用仍会抛 ``HostCapabilityMissing``。
    """
    if action in CATALOG:
        return CATALOG[action]

    import host_api

    if action in host_api.CATALOG:
        return host_api.spec(action)

    if action in host_api.UNSUPPORTED:
        # 虚拟 spec：名字有归属，但没有实现。**参数照实给出** —— 插件与日志
        # 都靠它回答「我该传什么」，即使最终会抛 unsupported。
        return ActionSpec(
            name=action,
            summary="（内核不支持该动作）" + host_api.UNSUPPORTED[action].split("。")[0],
            params=host_api.UNSUPPORTED_PARAMS.get(action, ()),
        )

    raise KeyError(
        f"动作 {action!r} 既不是平台动作也不是宿主能力 —— "
        f"平台动作 {len(CATALOG)} 个，宿主能力见 host_api.CATALOG"
    )


def known_any(action: str) -> bool:
    """这个动作名是否在**某一侧**有确定归属。

    插件用它替代 ``action in platform_api.CATALOG`` 做内省 —— 后者在拆分
    之后会对宿主能力返回 False，把「有归属」误报成「不存在」。
    """
    if action in CATALOG:
        return True
    import host_api

    return host_api.is_host_action(action)


async def _forward_to_host(action: str, *, plugin_id: str = "", **params: Any) -> Any:
    """把宿主能力的调用转发到 :mod:`host_api`。

    延迟 import：``host_api`` 在模块顶部 ``import platform_api``（要用
    ``ActionSpec`` 与异常基类），顶层互相 import 会形成环。放在函数里
    只多一次 ``sys.modules`` 查找。
    """
    import host_api

    if not host_api.is_host_action(action):
        # 两边都不认：拼错了。保持与改造前一致的 KeyError。
        raise KeyError(
            f"动作 {action!r} 没在 platform_api.CATALOG 里登记，"
            f"也不是宿主能力。平台动作有 {len(CATALOG)} 个：{sorted(CATALOG)}；"
            f"宿主能力见 host_api.CATALOG（{sorted(host_api.CATALOG)}）"
        )

    if action not in _WARNED_FORWARDED:
        _WARNED_FORWARDED.add(action)
        _logger.warning(
            "动作 %s 是宿主能力，不在 platform_api.CATALOG 里；本次已自动转发到 "
            "host_api（行为不变）。请把调用点改成 host_api.call(%r)："
            "platform_api 只保留需要平台适配器的动作，这个动作将在下一个大版本"
            "从转发表里移除。",
            action,
            action,
        )

    return await host_api.call(action, plugin_id=plugin_id, **params)


# ---------------------------------------------------------------------------
# 自检辅助
# ---------------------------------------------------------------------------


def missing_actions(required: Iterable[str]) -> list[str]:
    """给定插件声明的一组必需动作，找出当前客户端缺的（保持声明顺序）。

    用模块级 :func:`supports` 而不是 ``_client.supports``：宿主能力要走转发，
    否则 ``host.list_commands`` 会永远出现在「缺什么」的清单里。
    """
    return [action for action in required if not supports(action)]


def describe_actions(actions: Iterable[str]) -> list[str]:
    """把动作名渲染成人类可读行，README 与工具输出共用。

    # 为什么这里也要认宿主能力

    插件在 README/自检里会把**一整份** ``REQUIRED_ACTIONS`` 交给它渲染，
    而那份清单里通常混着平台动作与宿主能力（``tg-kit`` 就是）。
    只查 ``CATALOG`` 会让这类调用直接 KeyError —— 那是纯展示路径上的
    崩溃，代价远大于收益。所以：本地查不到就问 ``host_api``。
    """
    out: list[str] = []
    for action in actions:
        if action in CATALOG:
            out.append(spec(action).render())
            continue
        import host_api

        if host_api.is_host_action(action):
            out.extend(host_api.describe_actions([action]))
            continue
        raise KeyError(
            f"动作 {action!r} 既不是平台动作也不是宿主能力，无法渲染描述"
        )
    return out
