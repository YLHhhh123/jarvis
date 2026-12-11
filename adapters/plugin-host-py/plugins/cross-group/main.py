"""cross-group —— /跨群 <群号> <命令>（移植自 astrbot_plugin_cross_group）。

# 原插件解决什么问题

超管在自己的群（或私聊）里发 ``/跨群 123456 禁言 @小明 30``，让那条命令
**在目标群 123456 的上下文里执行**，结果再回到发起处显示。
典型场景：某个群的管理命令要在别的群用一遍，不想切号、不想进群。

# AstrBot 的什么机制迫使它那样实现

AstrBot 的命令 handler 全部从一个全局注册表
（``star_handlers_registry``）里按 ``EventType`` 取，每个 handler 上挂一串
``event_filters``，靠 ``f.filter(event, config)`` 逐个判过才算命中。
而「在哪个群执行」这件事**编码在 event 对象里**（``get_group_id()`` /
``unified_msg_origin`` / ``message_str``）。所以原插件只能造一个
``_RedirectEvent``：包住原事件，覆写这四个成员，其余属性透传，然后
自己遍历注册表、自己跑 filter 链、自己 ``await handler.handler(...)``、
自己从返回的 ``MessageChain`` 里抠文本。

三个后果写在它的代码里：

1. **必须自己挡递归**：它也在那个注册表里，不跳过就会「跨群调跨群」。
2. **必须只挑命令类 handler**：纯事件钩子没有命令名，任何消息都会匹配。
3. **``GreedyStr`` 不能带默认值**，否则 ``CommandFilter`` 把它当普通参数，
   只捕获到群号、命令串被丢掉。这是 AstrBot 参数解析的坑。

# 在 Jarvis 里换成什么做法

- **「哪条命令」判定变成纯函数**：``parse_cross_group_args`` 拆群号与命令串，
  ``match_command`` 在命令表上做名字/别名匹配（含防递归、只认命令条目）。
  命令表从 ``host.list_commands`` 来 —— 与 tg-kit 用的是同一个动作，
  但本插件**不依赖 tg-kit**（两个插件各自独立，规则 2 说的"能力核实"不是耦合）。
- **「在目标群执行」变成一个动作**：``command.dispatch_in_group``。
  不再造 _RedirectEvent，也不自己跑 filter 链 —— 那是宿主的事。
- **权限用 ``auth.resolve_tier``**：原插件 ``require_tier(2)``（中级超管及以上），
  这里同样按等级数判 ``>= 2``，等级不够或动作缺失都给出明确原因。

# 缺什么（partial）

``command.dispatch_in_group``（真正在目标群跑命令）与 ``auth.resolve_tier``
（查分级权限）—— 当前宿主都没有。**解析、权限阈值判定、命令匹配、防递归
全部可用**，只有最后一步「执行」缺。缺的时候抛 ``PlatformCapabilityMissing``，
异常里写明需要 ``command.dispatch_in_group(group_id, command_text)``。
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, Sequence

import platform_api
import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "cross-group"
VERSION = "1.0.0"

REQUIRED_ACTIONS: tuple[str, ...] = (
    "session.context",
    "host.list_commands",
    "auth.resolve_tier",
    "command.dispatch_in_group",
)

#: 需要的权限等级（原插件 ``@require_tier(2)``：中级超管及以上）
REQUIRED_TIER = 2

#: 群号至少 5 位数字（原实现 ``\d{5,}``）
GROUP_ID_RE = re.compile(r"(\d{5,})")

USAGE = (
    "用法：/跨群 <群号> <命令>\n"
    "例如：/跨群 123456 小说 状态\n"
    "      /跨群 123456 禁言 @小明 30"
)

#: 不能跨群执行的命令（防止自我递归）
_NEVER_DISPATCH = frozenset({"跨群", "xq", "crossgroup"})


# ---------------------------------------------------------------------------
# 参数解析（纯逻辑）
# ---------------------------------------------------------------------------


def extract_gid(param: str) -> str | None:
    """从一段文本里抠群号。

    原实现用 ``re.search(r"(\\d{5,})")`` —— 允许用户在群号前后带 ``@``、
    括号之类的杂质。这里保留同样的宽松度。
    """
    match = GROUP_ID_RE.search(str(param or "").strip())
    return match.group(1) if match else None


def parse_cross_group_args(rest: str) -> tuple[str | None, str, str]:
    """解析 ``<群号> <命令串>``。

    返回 ``(group_id, command_text, error)``；``error`` 非空时前两项无意义。

    注意与原实现一致：只按**第一个空白**切一刀，命令串里的空格原样保留
    （``禁言 @小明 30`` 不能被切成三段）。
    """
    text = str(rest or "").strip()
    if not text:
        return None, "", USAGE
    parts = text.split(None, 1)
    if len(parts) < 2:
        return None, "", USAGE
    group_id = extract_gid(parts[0])
    if not group_id:
        return None, "", f"群号「{parts[0]}」格式不正确（至少要 5 位数字）。"
    command_text = parts[1].strip()
    if not command_text:
        return None, "", "命令不能为空。用法：/跨群 <群号> <命令>"
    return group_id, command_text, ""


def command_token(command_text: str) -> str:
    """命令串的第一个词 —— 用来在命令表里查名字。"""
    text = str(command_text or "").strip()
    if not text:
        return ""
    return text.split(None, 1)[0]


def match_command(
    commands: Iterable[Mapping[str, Any]],
    command_text: str,
    *,
    blocked: Iterable[str] = _NEVER_DISPATCH,
) -> dict[str, Any] | None:
    """在命令表里找 ``command_text`` 对得上的命令条目。

    返回 ``{"name", "entry", "rest"}``；找不到返回 ``None``。

    判定要点（对齐原插件的三条经验）：

    - 只认命令条目，没有名字的条目（纯事件钩子）跳过
    - 禁用 / 所属插件未激活的跳过
    - 名字或任**别名**命中都算（原生 CommandFilter 也认别名）
    - ``blocked`` 里的名字跳过 —— 防「跨群调跨群」
    """
    token = command_token(command_text)
    if not token:
        return None
    # 允许用户带前导斜杠
    bare = token.lstrip("/")
    blocked_set = {str(x) for x in blocked}

    for entry in commands:
        if not isinstance(entry, Mapping):
            continue
        if entry.get("enabled") is False or entry.get("plugin_active") is False:
            continue
        names: list[str] = []
        primary = entry.get("name")
        if isinstance(primary, str) and primary:
            names.append(primary)
        aliases = entry.get("aliases") or ()
        if isinstance(aliases, str):
            aliases = [aliases]
        names.extend(str(a) for a in aliases if a)
        if not names:
            continue
        canonical = names[0]
        if canonical in blocked_set:
            continue
        for name in names:
            if name == bare:
                rest = command_text.strip()[len(token) :].strip()
                return {"name": canonical, "matched": name, "entry": dict(entry), "rest": rest}
    return None


def tier_allows(level: Any, required: int = REQUIRED_TIER) -> bool:
    """分级权限是否达标。非法输入一律当 0（不达标），不给「猜出来」的机会。"""
    try:
        value = int(level)
    except (TypeError, ValueError):
        return False
    return value >= int(required)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


async def run_cross_group(
    rest: str,
    *,
    context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """完整流程：解析 → 权限 → 找命令 → 在目标群执行。"""
    group_id, command_text, error = parse_cross_group_args(rest)
    if error:
        return {"ok": False, "error": error}

    ctx = context
    if not isinstance(ctx, Mapping):
        ctx = await platform_api.call("session.context", plugin_id=PLUGIN_ID)
    sender_id = str(ctx.get("sender_id") or ctx.get("user_id") or "")
    if not sender_id:
        return {"ok": False, "error": "拿不到发送者 id，无法校验权限。"}

    level = await platform_api.call("auth.resolve_tier", plugin_id=PLUGIN_ID, user_id=sender_id)
    if not tier_allows(level):
        return {
            "ok": False,
            "error": f"❌ 权限不足：跨群执行需要中级超管及以上（等级 ≥ {REQUIRED_TIER}），当前等级 {level!r}。",
            "tier": level,
        }

    commands = await platform_api.call("host.list_commands", plugin_id=PLUGIN_ID)
    if not isinstance(commands, Sequence) or isinstance(commands, (str, bytes)):
        raise TypeError("host.list_commands 必须返回 list")

    matched = match_command(commands, command_text)
    if matched is None:
        return {
            "ok": False,
            "error": f"未找到命令「{command_text}」，或该命令不可跨群执行。",
            "group_id": group_id,
        }

    result = await platform_api.call(
        "command.dispatch_in_group",
        plugin_id=PLUGIN_ID,
        group_id=group_id,
        command_text=command_text,
    )
    text = result if isinstance(result, str) else ""
    if isinstance(result, Mapping):
        text = str(result.get("text") or result.get("content") or "")
    return {
        "ok": True,
        "group_id": group_id,
        "command": matched["name"],
        "command_text": command_text,
        "result": text or f"✅ 已在群 {group_id} 执行「{command_text}」",
    }


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="/跨群 <群号> <命令>：在任意群执行原命令（移植，执行需平台能力）",
    capabilities=[plugin_api.CAP_TOOLS],
)
class CrossGroupPlugin:
    """跨群执行。"""

    @tool(
        "cross_group_run",
        "在指定群聊的上下文里执行一条命令（例如「禁言 @小明 30」），结果回显在当前会话。"
        "需要中级超管及以上权限。用户说「去某个群执行某命令 / 跨群跑一下」时用它。",
        {
            "type": "object",
            "properties": {
                "rest": {
                    "type": "string",
                    "description": "群号 + 命令串，例如「123456 禁言 @小明 30」",
                },
                "dry_run": {
                    "type": "boolean",
                    "description": "true=只解析与匹配命令，不真的在目标群执行",
                },
            },
            "required": ["rest"],
        },
    )
    async def run(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        rest = str(args.get("rest") or "")
        if not args.get("dry_run"):
            return await run_cross_group(rest)

        # dry-run 只做本地可判定的部分，不碰 auth / dispatch 两个缺的能力。
        group_id, command_text, error = parse_cross_group_args(rest)
        if error:
            return {"ok": False, "error": error, "dry_run": True}
        commands = await platform_api.call("host.list_commands", plugin_id=PLUGIN_ID)
        if not isinstance(commands, Sequence) or isinstance(commands, (str, bytes)):
            raise TypeError("host.list_commands 必须返回 list")
        matched = match_command(commands, command_text)
        return {
            "ok": matched is not None,
            "dry_run": True,
            "group_id": group_id,
            "command_text": command_text,
            "command": matched["name"] if matched else "",
            "args_rest": matched["rest"] if matched else "",
            "error": "" if matched else f"未找到命令「{command_text}」",
        }

    @tool(
        "cross_group_parse",
        "只解析「群号 + 命令串」，不查权限也不执行。想确认参数切得对不对时用它。",
        {
            "type": "object",
            "properties": {"rest": {"type": "string", "description": "群号 + 命令串"}},
            "required": ["rest"],
        },
    )
    async def parse(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        group_id, command_text, error = parse_cross_group_args(str(args.get("rest") or ""))
        if error:
            return {"ok": False, "error": error}
        return {
            "ok": True,
            "group_id": group_id,
            "command_text": command_text,
            "command": command_token(command_text),
        }

    @tool(
        "cross_group_capabilities",
        "查跨群执行需要的平台动作与当前缺哪些。用户问「跨群能不能用」时用它。",
        {"type": "object", "properties": {}},
    )
    async def capabilities(self, args: Mapping[str, Any] | None = None):
        missing = platform_api.missing_actions(REQUIRED_ACTIONS)
        return {
            "plugin": PLUGIN_ID,
            "status": "partial" if missing else "complete",
            "required_tier": REQUIRED_TIER,
            "required_actions": platform_api.describe_actions(REQUIRED_ACTIONS),
            "missing_actions": missing,
        }
