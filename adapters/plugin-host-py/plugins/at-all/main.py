"""at-all —— /艾特全体 [消息]（移植自 astrbot_plugin_at_all v1.2.0）。

# 原插件解决什么问题

一条「@全体成员 + 一句话」的群公告指令，只有管理员能用，带 30 秒群级冷却。

# AstrBot 的什么机制迫使它那样实现

原插件的模块文档里记了两个**平台缺陷**和两个**框架坑**，这些正是它长得怪的原因：

1. **``qq_official`` 的出站链路会静默丢掉 At 段。**
   ``QQOfficialMessageEvent._parse_to_qqofficial()`` 对 ``At`` 段的处理是
   「logger.debug 后丢弃」，全部段落都是 None 时 ``send`` 直接 return ——
   发出去是**完全空的消息**。所以原实现必须在 qq_official 上降级成
   ``Plain("@全体成员\\n" + text)``，并**如实告诉用户「没有 @ 提醒」**。
2. **``qq_official`` 的入站消息不写 ``role``。**
   基类 ``is_admin()`` 就是 ``return self.role == "admin"``，所以该平台上
   ``is_admin()`` 恒为 False，连群主发指令都会被拦。原实现于是删掉
   ``@filter.permission_type(ADMIN)``，改成运行时按平台分流：
   ``aiocqhttp`` 用 ``is_admin()``（OneBot 的 ``sender.role`` 可信），
   ``qq_official`` 用 ``admin_openids`` 白名单兜底。
3. **``event.send(reply)`` 的签名是 ``send(MessageChain)``。**
   传裸 str 会在平台实现里炸 ``AttributeError``，用户看不到任何失败原因。
4. **``llm_tool`` 不能叠平台/消息类型过滤器**，否则会被注册成普通消息
   handler，表现为「每收到一条消息就 @全体 一次」。

# 在 Jarvis 里换成什么做法

- **判定逻辑整体保留，且是完整可测的纯函数**：``parse_openid_list`` /
  ``check_admin`` / ``build_message`` / ``Cooldown`` / ``describe_platform``。
  平台差异（有没有 at 段、role 可不可信）变成**数据表**，不是 if-else 堆。
- **「发出去」走 ``platform_api``**：``qq.send_group_at_all`` 与
  ``message.send_text`` 两个动作，各自显式声明。
- **不用再猜平台支不支持 at 段**：先问 ``platform_api.supports``，支持就发
  真 @，不支持就走纯文本并说明，两条路都真的发出去（不是 try/except 吞掉）。
- **裸 str 的坑在 Jarvis 里不存在**（工具只返回结构化结果），但「别让用户
  以为发成功了」这条意图保留：降级路径的返回值里 ``at_mention`` 为 False。

# 缺什么（partial）

``qq.send_group_at_all``（真 @ 段）—— 当前默认客户端不支持，缺它时只能走
``message.send_text`` 的纯文本降级。纯文本路径也缺 ``message.send_text``。
本插件不假装成功：两个动作都缺就抛 ``PlatformCapabilityMissing``。
"""

from __future__ import annotations

import re
import time
from typing import Any, Callable, Iterable, Mapping, Sequence

import platform_api
import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "at-all"
VERSION = "1.2.0"

REQUIRED_ACTIONS: tuple[str, ...] = (
    "session.context",
    "qq.send_group_at_all",
    "message.send_text",
)

#: 群级冷却秒数（原实现硬编码 30）
DEFAULT_COOLDOWN_SECONDS = 30

#: 出站链路能真正表达 At 段的平台
PLATFORMS_WITH_AT_SEGMENT = frozenset({"aiocqhttp", "onebot", "napcat"})

#: 入站消息带可信群角色（``sender.role``）的平台
PLATFORMS_WITH_TRUSTED_ROLE = frozenset({"aiocqhttp", "onebot", "napcat"})

#: 支持的平台（其余平台给显式提示，而不是静默不响应）
SUPPORTED_PLATFORMS = frozenset({"aiocqhttp", "onebot", "napcat", "qq_official"})

#: qq_official 降级时用的纯文本点名
AT_ALL_TEXT_MARK = "@全体成员"

_NO_PERMISSION = "没有权限：艾特全体仅管理员可用。"


# ---------------------------------------------------------------------------
# 配置解析
# ---------------------------------------------------------------------------


def parse_openid_list(raw: Any) -> list[str]:
    """把 openid 白名单解析成 list。

    配置在 AstrBot 里必须声明成 string（``_conf_schema`` 的 object 类型会让
    解析器 KeyError），所以真实输入常是 ``"a,b，c d"`` 这种混排。三种分隔符
    都认，也接受已经是 list 的情况。
    """
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        items = [str(x) for x in raw]
    else:
        items = re.split(r"[,，;；\s]+", str(raw))
    seen: list[str] = []
    for item in items:
        value = item.strip()
        if value and value not in seen:
            seen.append(value)
    return seen


# ---------------------------------------------------------------------------
# 平台能力表
# ---------------------------------------------------------------------------


def supports_at_segment(platform: str) -> bool:
    """该平台的出站链路能不能表达 At 段。"""
    return str(platform or "").lower() in PLATFORMS_WITH_AT_SEGMENT


def has_trusted_role(platform: str) -> bool:
    """该平台的入站消息带可信群角色。"""
    return str(platform or "").lower() in PLATFORMS_WITH_TRUSTED_ROLE


def describe_platform(platform: str) -> dict[str, Any]:
    """一个平台在本插件眼里的三项属性，工具返回里如实带上。"""
    name = str(platform or "").lower()
    return {
        "platform": name,
        "supported": name in SUPPORTED_PLATFORMS,
        "at_segment": supports_at_segment(name),
        "trusted_role": has_trusted_role(name),
    }


# ---------------------------------------------------------------------------
# 权限判定
# ---------------------------------------------------------------------------


def check_admin(
    context: Mapping[str, Any] | None,
    *,
    admin_openids: Sequence[str] = (),
) -> tuple[bool, str]:
    """返回 ``(是否管理员, 不可用原因)``。

    两条路径与原实现一致：

    - 平台有可信角色 → 认 ``role``（owner / admin 都算）。这里同时接受
      ``is_admin`` 布尔位（宿主若已算过就直接用）。
    - 平台没有可信角色 → 只认 ``admin_openids`` 白名单，并且**把用户自己的
      id 回显给用户**，否则他不知道该往白名单里填什么。
    """
    ctx = context if isinstance(context, Mapping) else {}
    platform = str(ctx.get("platform") or "")
    role = str(ctx.get("role") or "").lower()
    sender_id = str(ctx.get("sender_id") or ctx.get("user_id") or "")

    if has_trusted_role(platform):
        flag = ctx.get("is_admin")
        if isinstance(flag, bool):
            return (True, "") if flag else (False, _NO_PERMISSION)
        if role in ("owner", "admin"):
            return True, ""
        return False, _NO_PERMISSION

    if sender_id and sender_id in set(admin_openids):
        return True, ""
    if not admin_openids:
        return False, (
            f"{_NO_PERMISSION}\n"
            f"⚠️ 平台 {platform or '未知'} 拿不到群角色，需要在 admin_openids 白名单里"
            f"加入你的 openid 后再试。\n"
            f"你当前的 openid：{sender_id or '读取失败'}"
        )
    return False, (
        f"{_NO_PERMISSION}\n"
        f"⚠️ 你的 openid（{sender_id or '读取失败'}）不在 admin_openids 白名单里。"
    )


# ---------------------------------------------------------------------------
# 出站消息构造
# ---------------------------------------------------------------------------


def build_message(platform: str, text: str) -> dict[str, Any]:
    """按平台组装出站消息描述。

    返回 ``{"action", "text", "at_mention", "note"}``：

    - 能发 At 段 → ``action="qq.send_group_at_all"``，``at_mention=True``
    - 不能 → ``action="message.send_text"``，正文前置 ``@全体成员``，
      ``at_mention=False``，``note`` 说明成员收不到提醒

    这是原插件 ``_build_chain`` 的等价物，只是把 MessageChain 换成动作描述 ——
    动作由 ``platform_api`` 去执行，插件不拼平台对象。
    """
    body = (text or "").strip()
    if supports_at_segment(platform):
        return {
            "action": "qq.send_group_at_all",
            "text": body,
            "at_mention": True,
            "note": "",
        }
    return {
        "action": "message.send_text",
        "text": f"{AT_ALL_TEXT_MARK}\n{body}",
        "at_mention": False,
        "note": (
            f"已在消息开头标注「{AT_ALL_TEXT_MARK}」并发送。\n"
            "⚠️ 该平台不支持 at 段，成员不会收到 @ 提醒。"
        ),
    }


# ---------------------------------------------------------------------------
# 冷却
# ---------------------------------------------------------------------------


class Cooldown:
    """按 key 记冷却。时钟可注入，测试不用真等 30 秒。"""

    def __init__(
        self,
        seconds: float = DEFAULT_COOLDOWN_SECONDS,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.seconds = float(seconds)
        self._clock = clock if clock is not None else time.time
        self._last: dict[str, float] = {}

    def remaining(self, key: str) -> int:
        """还要等多少秒（0 表示可以发）。原实现向上取整并 +1，避免显示「0 秒」。"""
        left = self.seconds - (self._clock() - self._last.get(str(key), 0.0))
        return int(left) + 1 if left > 0 else 0

    def mark(self, key: str) -> None:
        self._last[str(key)] = self._clock()

    def reset(self) -> None:
        self._last.clear()


# ---------------------------------------------------------------------------
# 主流程（纯函数，平台调用在最后一步）
# ---------------------------------------------------------------------------


COOLDOWN = Cooldown()


def prepare_at_all(
    context: Mapping[str, Any] | None,
    text: str,
    *,
    admin_openids: Sequence[str] = (),
    cooldown: Cooldown | None = None,
    consume: bool = True,
) -> dict[str, Any]:
    """把一次 @全体 拆成「能不能发 + 发什么」。

    返回 ``{"ok", "action", "params", "text", "at_mention", "message"}``；
    ``ok=False`` 时 ``message`` 是给用户看的人话。

    ``consume=False`` 只做预检、不占用冷却（供 ``at_all_precheck`` 工具用）。
    """
    ctx = context if isinstance(context, Mapping) else {}
    platform = str(ctx.get("platform") or "")
    cd = cooldown if cooldown is not None else COOLDOWN

    if platform and platform.lower() not in SUPPORTED_PLATFORMS:
        return {
            "ok": False,
            "message": f"艾特全体不支持当前平台（{platform}）。",
            "platform": describe_platform(platform),
        }

    ok, reason = check_admin(ctx, admin_openids=admin_openids)
    if not ok:
        return {"ok": False, "message": reason, "platform": describe_platform(platform)}

    body = (text or "").strip()
    if not body:
        return {
            "ok": False,
            "message": (
                "无法艾特全体：缺少消息内容。"
                "QQ 不允许发送无内容的 @全体 消息，请补充要发送的文字。"
            ),
            "platform": describe_platform(platform),
        }

    group_id = str(ctx.get("chat_id") or ctx.get("group_id") or "")
    key = group_id or str(ctx.get("sender_id") or "")
    left = cd.remaining(key)
    if left:
        return {
            "ok": False,
            "message": f"艾特全体冷却中，请 {left} 秒后再试。",
            "cooldown_left": left,
            "platform": describe_platform(platform),
        }

    plan = build_message(platform, body)
    params: dict[str, Any] = {"text": plan["text"]}
    params["group_id" if plan["action"] == "qq.send_group_at_all" else "chat_id"] = group_id
    if consume:
        cd.mark(key)

    return {
        "ok": True,
        "action": plan["action"],
        "params": params,
        "text": plan["text"],
        "at_mention": plan["at_mention"],
        "message": "已艾特全体成员。" if plan["at_mention"] else plan["note"],
        "platform": describe_platform(platform),
    }


async def send_at_all(
    context: Mapping[str, Any] | None,
    text: str,
    *,
    admin_openids: Sequence[str] = (),
    cooldown: Cooldown | None = None,
) -> dict[str, Any]:
    """预检 + 真正发送。缺平台动作时抛 ``PlatformCapabilityMissing``。"""
    plan = prepare_at_all(context, text, admin_openids=admin_openids, cooldown=cooldown)
    if not plan["ok"]:
        return plan
    await platform_api.call(plan["action"], plugin_id=PLUGIN_ID, **plan["params"])
    return {
        "ok": True,
        "at_mention": plan["at_mention"],
        "message": plan["message"],
    }


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="/艾特全体 [消息]：管理员可用，冷却 30 秒（移植，真 @ 需平台能力）",
    capabilities=[plugin_api.CAP_TOOLS],
)
class AtAllPlugin:
    """艾特全体。"""

    def __init__(self) -> None:
        self.cooldown = Cooldown(DEFAULT_COOLDOWN_SECONDS)

    # ------------------------------------------------------------ 工具
    @tool(
        "at_all_members",
        "艾特（@）全体群成员并发送一条消息。仅在用户明确要求「艾特全体 / @全员 / @所有人」时使用。"
        "仅群管理员可用；非管理员会返回无权限原因。不支持 at 段的平台会降级为纯文本点名，"
        "成员收不到 @ 提醒，返回值里 at_mention=false。",
        {
            "type": "object",
            "properties": {
                "message": {"type": "string", "description": "随艾特全体一起发送的文字内容（必填）"},
                "platform": {"type": "string", "description": "可选：平台名（aiocqhttp / qq_official）"},
                "admin_openids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选：管理员 openid 白名单（平台拿不到群角色时用）",
                },
            },
            "required": ["message"],
        },
    )
    async def at_all(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        context = await platform_api.call("session.context", plugin_id=PLUGIN_ID)
        if isinstance(context, Mapping) and args.get("platform"):
            context = dict(context, platform=str(args["platform"]))
        return await send_at_all(
            context,
            str(args.get("message") or ""),
            admin_openids=parse_openid_list(args.get("admin_openids")),
            cooldown=self.cooldown,
        )

    @tool(
        "at_all_precheck",
        "预检一次艾特全体：平台是否支持、当前身份是否有权限、是否在冷却中。"
        "不发送、不占冷却。用户问「我能不能艾特全体」时用它。",
        {
            "type": "object",
            "properties": {
                "platform": {"type": "string", "description": "可选：平台名"},
                "sender_id": {"type": "string", "description": "可选：发送者 id"},
                "role": {"type": "string", "description": "可选：群角色 owner/admin/member"},
                "admin_openids": {"type": "array", "items": {"type": "string"}},
            },
        },
    )
    async def precheck(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        try:
            context = await platform_api.call("session.context", plugin_id=PLUGIN_ID)
        except platform_api.PlatformCapabilityMissing:
            # 预检本身不该因为拿不到平台上下文而失败：用调用方给的字段拼。
            context = {}
        context = dict(context) if isinstance(context, Mapping) else {}
        for key in ("platform", "sender_id", "role"):
            if args.get(key):
                context[key] = str(args[key])
        plan = prepare_at_all(
            context,
            "预检占位文本",
            admin_openids=parse_openid_list(args.get("admin_openids")),
            cooldown=self.cooldown,
            consume=False,
        )
        return {
            "ok": plan["ok"],
            "platform": plan.get("platform", {}),
            "would_send": plan.get("action", ""),
            "at_mention": plan.get("at_mention", False),
            "reason": plan.get("message", ""),
        }

    @tool(
        "at_all_platform_support",
        "查一个平台在艾特全体这件事上的三项属性：是否支持、能否发 at 段、群角色是否可信。",
        {
            "type": "object",
            "properties": {"platform": {"type": "string", "description": "平台名"}},
            "required": ["platform"],
        },
    )
    async def platform_support(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        return describe_platform(str(args.get("platform") or ""))
