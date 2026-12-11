"""tg-kit —— Telegram 专属能力 + 命令菜单过滤（移植自 astrbot_plugin_tg_kit）。

# 原插件解决什么问题

两件事，合并在一个插件里：

1. **命令菜单过滤**。Telegram 的 ``/`` 菜单里会冒出所有命令，包括一堆管理员
   命令。原插件定期把菜单重设成「只保留普通用户能用的命令」。
2. **TG 专属能力**。reaction、投票、置顶/取消置顶、论坛话题、带 URL 按钮的消息。

# AstrBot 的什么机制迫使它那样实现

- **菜单**：AstrBot 的 TG 适配器 ``collect_commands()`` 只看插件是否启用、
  **不按权限过滤**；而且适配器每 ``telegram_command_register_interval`` 秒
  （默认 300）重注册一次，会把插件设过的菜单冲掉。所以原实现必须
  「等适配器注册完 → 覆盖一次 → 再周期复查」，还得靠遍历
  ``star_handlers_registry`` 反查每个 handler 上挂的
  ``PermissionTypeFilter(ADMIN)`` 才知道哪些是管理员命令。
- **工具箱**：``event.react()`` / ``event.client``（python-telegram-bot 的
  ``ExtBot``）/ ``event.get_group_id()``。``ExtBot`` 未初始化时读任何属性都抛
  「not properly initialized」，所以原实现用「读 ``client.token`` 是否抛异常」
  来探测就绪状态。
- **chat_id**：TG 超级群的 group_id 形如 ``"<chat_id>#<message_thread_id>"``，
  真 chat_id 要切掉 ``#`` 后缀。

# 在 Jarvis 里换成什么做法

- **能搬的纯逻辑全部搬过来，并且是完整的**：
  ``clean_desc`` / ``select_menu_commands`` / ``chat_id_of`` /
  ``parse_poll_args`` / ``parse_url_button_args`` / ``message_id_of``，
  加上一个可注入时钟的 ``MenuSyncLoop``（延迟首次 + 周期复查）。
  这些不依赖平台，测试直接跑。
- **所有平台动作走 ``platform_api``**：不再碰 ``ExtBot``，也不再探测
  「客户端就绪了没有」—— 那件事由 ``supports()`` 回答。
- **就绪探测换成能力探测**：``platform_api.supports("telegram.send_poll")``
  为 False 时直接给出「缺这个动作」，而不是「客户端未就绪」这种和用户无关的话。

# 缺什么（宿主当前没有平台通道，本插件状态 = partial）

必需动作见 ``REQUIRED_ACTIONS``；缺任何一个时对应命令抛
``PlatformCapabilityMissing``，异常里带动作名与参数名。
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, Callable, Iterable, Mapping, Sequence

import platform_api
import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "tg-kit"

#: 本插件需要的平台动作（顺序即 README 里的顺序）
REQUIRED_ACTIONS: tuple[str, ...] = (
    "session.context",
    "host.list_commands",
    "telegram.delete_my_commands",
    "telegram.set_my_commands",
    "telegram.set_message_reaction",
    "telegram.send_poll",
    "telegram.pin_chat_message",
    "telegram.unpin_chat_message",
    "telegram.create_forum_topic",
    "telegram.send_url_button",
)

#: TG 命令名只允许 [a-z0-9_]，且不超过 32 字符（与适配器一致）
CMD_NAME_RE = re.compile(r"^[a-z0-9_]+$")

#: 永远不进菜单的命令
SKIP_COMMANDS = frozenset({"start"})

#: 描述截断长度（原实现：超过 30 就截成 29 + "…"）
DESC_MAX = 30

#: 投票选项上限（Telegram 侧限制）
POLL_MAX_OPTIONS = 10

DEFAULT_APPLY_DELAY = 20.0
DEFAULT_RECHECK_INTERVAL = 240.0


# ---------------------------------------------------------------------------
# 纯逻辑：描述清洗 / 菜单挑选
# ---------------------------------------------------------------------------


def clean_desc(desc: str | None, name: str) -> str:
    """清洗命令描述：取首行、压空白、截断 30；兜底「使用 /name」。

    原实现还有一条「以 ``Command:`` 开头的也当没有描述」—— 那是 AstrBot 自动
    生成的占位描述，这里保留同样的语义（换成了本宿主的占位写法）。
    """
    text = (desc or "").strip()
    first_line = text.split("\n", 1)[0].strip() if text else ""
    first_line = re.sub(r"\s+", " ", first_line)
    if not first_line or first_line.startswith("Command:") or first_line.startswith("命令:"):
        first_line = f"使用 /{name}"
    if len(first_line) > DESC_MAX:
        first_line = first_line[: DESC_MAX - 1] + "…"
    return first_line


def _names_of(command: Mapping[str, Any]) -> list[str]:
    """一个命令条目对外暴露的名字：主名 + 别名。"""
    names: list[str] = []
    primary = command.get("name")
    if isinstance(primary, str) and primary:
        names.append(primary)
    aliases = command.get("aliases") or ()
    if isinstance(aliases, str):
        aliases = [aliases]
    for alias in aliases:
        if isinstance(alias, str) and alias and alias not in names:
            names.append(alias)
    return names


def select_menu_commands(
    commands: Iterable[Mapping[str, Any]],
    *,
    extra_deny: Iterable[str] = (),
    extra_allow: Iterable[str] = (),
    skip: Iterable[str] = SKIP_COMMANDS,
    name_re: re.Pattern[str] = CMD_NAME_RE,
    max_len: int = 32,
) -> list[dict[str, str]]:
    """从命令表里挑出「普通用户能用」的命令，返回 ``[{command, description}]``（按名字排序）。

    判定顺序与原插件逐条对齐：

    1. 插件未激活 / handler 被禁用 → 丢
    2. 子命令（``parent`` 非空）→ 丢（菜单只放顶层）
    3. 名字为空、在 ``skip`` 里、不匹配 ``name_re``、超长 → 丢
    4. 名字在 ``extra_deny`` 里 → 丢
    5. ``admin_only`` 且不在 ``extra_allow`` 里 → 丢
    6. 同一个名字只留第一次出现的那条描述
    """
    deny = {str(x) for x in extra_deny if str(x)}
    allow = {str(x) for x in extra_allow if str(x)}
    skips = {str(x) for x in skip}

    picked: dict[str, str] = {}
    for command in commands:
        if not isinstance(command, Mapping):
            continue
        if command.get("plugin_active") is False:
            continue
        if command.get("enabled") is False:
            continue
        parent = command.get("parent") or ""
        if isinstance(parent, str) and parent.strip():
            continue

        need_admin = bool(command.get("admin_only"))
        desc = clean_desc(command.get("description") or "", str(command.get("name") or ""))
        for name in _names_of(command):
            if name in skips:
                continue
            if not name_re.match(name) or len(name) > max_len:
                continue
            if name in deny:
                continue
            if need_admin and name not in allow:
                continue
            # 描述按主名洗过一次；别名复用同一份描述即可（与原实现一致）
            picked.setdefault(name, clean_desc(command.get("description") or "", name))

    return [{"command": name, "description": desc} for name, desc in sorted(picked.items())]


# ---------------------------------------------------------------------------
# 纯逻辑：上下文与参数解析
# ---------------------------------------------------------------------------


def chat_id_of(context: Mapping[str, Any] | None) -> str | None:
    """从会话上下文里取真实 chat_id。

    TG 超级群的 group_id 形如 ``"<chat_id>#<message_thread_id>"``，
    砍掉 ``#`` 后缀；没有 group_id 就退回 sender_id（私聊）。
    """
    if not isinstance(context, Mapping):
        return None
    group_id = context.get("chat_id") or context.get("group_id")
    if group_id:
        return str(group_id).split("#")[0]
    sender_id = context.get("sender_id") or context.get("user_id")
    return str(sender_id) if sender_id else None


def message_id_of(context: Mapping[str, Any] | None) -> int | None:
    """取要操作的消息 id：引用消息优先，其次当前消息。"""
    if not isinstance(context, Mapping):
        return None
    for key in ("reply_message_id", "message_id"):
        value = context.get(key)
        if value is None or value == "":
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


def _strip_prefix(raw: str, prefixes: Sequence[str]) -> str:
    text = (raw or "").strip()
    for prefix in prefixes:
        if text.startswith(prefix):
            return text[len(prefix) :].strip()
    return text


def parse_poll_args(raw: str) -> tuple[str | None, list[str], str]:
    """解析 ``/投票 问题 | 选项1 | 选项2``。

    返回 ``(question, options, error)``；``error`` 非空表示参数不合法。
    与原实现一致：至少 3 段（1 问题 + ≥2 选项），选项最多 10 个。
    """
    text = _strip_prefix(raw, ("投票", "poll"))
    parts = [p.strip() for p in text.split("|") if p.strip()]
    if len(parts) < 3:
        return None, [], "用法：/投票 问题 | 选项1 | 选项2 [| 选项3 …]（至少 2 个选项）"
    return parts[0], parts[1:][:POLL_MAX_OPTIONS], ""


def parse_url_button_args(raw: str) -> tuple[str, str, str]:
    """解析 ``/网页按钮 文字 | url``。返回 ``(text, url, error)``。"""
    text = _strip_prefix(raw, ("网页按钮", "urlbutton"))
    parts = [p.strip() for p in text.split("|") if p.strip()]
    if len(parts) < 2:
        return "", "", "用法：/网页按钮 按钮文字 | https://example.com"
    return parts[0], parts[1], ""


def parse_topic_name(raw: str) -> str:
    """解析 ``/话题 名称``。"""
    return _strip_prefix(raw, ("话题", "topic"))


def parse_react_emoji(raw: str) -> str:
    """解析 ``/react 😀``。空字符串表示「撤销反应」。"""
    return _strip_prefix(raw, ("react", "贴表情", "表情回应"))


# ---------------------------------------------------------------------------
# 周期复查：可注入时钟的菜单同步循环
# ---------------------------------------------------------------------------


class MenuSyncLoop:
    """菜单同步的调度器。

    原实现用 ``asyncio.create_task`` 起一个循环：等 ``delay`` 秒 → 覆盖一次 →
    每 ``interval`` 秒复查。这里把「等」与「覆盖」都做成可注入的，
    于是调度顺序本身可以被测试断言，不需要真睡 20 秒。

    ``interval <= 0`` 表示只覆盖一次、不复查（原实现同样语义）。
    """

    def __init__(
        self,
        apply: Callable[[str], Any],
        *,
        delay: float = DEFAULT_APPLY_DELAY,
        interval: float = DEFAULT_RECHECK_INTERVAL,
        sleep: Callable[[float], Any] | None = None,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self._apply = apply
        self.delay = float(delay)
        self.interval = float(interval)
        self._sleep = sleep if sleep is not None else asyncio.sleep
        self._log = log if log is not None else (lambda _m: None)
        self._times: list[float] = []

    @property
    def slept(self) -> list[float]:
        """已经睡过的秒数序列（测试用）。"""
        return list(self._times)

    async def _wait(self, seconds: float) -> None:
        self._times.append(seconds)
        result = self._sleep(seconds)
        if hasattr(result, "__await__"):
            await result

    async def run(self, *, max_rounds: int | None = None) -> int:
        """跑循环，返回执行 ``apply`` 的次数。

        ``max_rounds`` 给测试用：跑够轮数就退，不靠取消任务。
        """
        rounds = 0
        await self._wait(self.delay)
        await self._apply("启动后覆盖")
        rounds += 1
        if self.interval <= 0:
            return rounds
        while max_rounds is None or rounds < max_rounds:
            await self._wait(self.interval)
            await self._apply("周期复查")
            rounds += 1
        return rounds


# ---------------------------------------------------------------------------
# 平台动作封装
# ---------------------------------------------------------------------------


async def _context() -> Mapping[str, Any]:
    ctx = await platform_api.call("session.context", plugin_id=PLUGIN_ID)
    if not isinstance(ctx, Mapping):
        raise TypeError(f"session.context 必须返回 mapping，收到 {type(ctx).__name__}")
    return ctx


async def apply_menu(
    *,
    extra_deny: Iterable[str] = (),
    extra_allow: Iterable[str] = (),
    reason: str = "",
) -> dict[str, Any]:
    """重设 TG 命令菜单：先读命令表 → 过滤 → 清空 → 重设。"""
    commands = await platform_api.call("host.list_commands", plugin_id=PLUGIN_ID)
    if not isinstance(commands, Sequence) or isinstance(commands, (str, bytes)):
        raise TypeError("host.list_commands 必须返回 list")
    allowed = select_menu_commands(commands, extra_deny=extra_deny, extra_allow=extra_allow)

    await platform_api.call("telegram.delete_my_commands", plugin_id=PLUGIN_ID)
    if allowed:
        await platform_api.call("telegram.set_my_commands", plugin_id=PLUGIN_ID, commands=allowed)
    return {"ok": True, "kept": len(allowed), "commands": allowed, "reason": reason}


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version="1.0.0",
    description="Telegram 工具集：命令菜单过滤 + reaction/投票/置顶/话题/URL 按钮（移植，平台侧 partial）",
    capabilities=[plugin_api.CAP_TOOLS],
)
class TgKitPlugin:
    """TG 工具集。全部平台动作经 ``platform_api``，缺能力时抛明确异常。"""

    # ------------------------------------------------------------ 帮助 / 诊断
    @tool(
        "tg_kit_capabilities",
        "查 tg-kit 需要的平台动作、哪些已经可用、哪些还缺。用户问「TG 工具能不能用」时用它。",
        {"type": "object", "properties": {}},
    )
    async def capabilities(self, args: Mapping[str, Any] | None = None):
        missing = platform_api.missing_actions(REQUIRED_ACTIONS)
        return {
            "plugin": PLUGIN_ID,
            "status": "partial" if missing else "complete",
            "required_actions": platform_api.describe_actions(REQUIRED_ACTIONS),
            "missing_actions": missing,
        }

    @tool(
        "tg_kit_menu_preview",
        "预览 TG 命令菜单过滤后会保留哪些命令（不真的改菜单）。想看菜单里为什么少了某条命令时用它。",
        {
            "type": "object",
            "properties": {
                "extra_deny": {"type": "array", "items": {"type": "string"}, "description": "额外排除的命令名"},
                "extra_allow": {"type": "array", "items": {"type": "string"}, "description": "即使是管理员命令也要保留的命令名"},
            },
        },
    )
    async def menu_preview(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        commands = await platform_api.call("host.list_commands", plugin_id=PLUGIN_ID)
        if not isinstance(commands, Sequence) or isinstance(commands, (str, bytes)):
            raise TypeError("host.list_commands 必须返回 list")
        allowed = select_menu_commands(
            commands,
            extra_deny=args.get("extra_deny") or (),
            extra_allow=args.get("extra_allow") or (),
        )
        return {"kept": len(allowed), "commands": allowed}

    @tool(
        "tg_kit_menu_apply",
        "立即重设 Telegram 命令菜单（隐藏管理员命令）。改完命令想刷新菜单时用它。",
        {
            "type": "object",
            "properties": {
                "extra_deny": {"type": "array", "items": {"type": "string"}},
                "extra_allow": {"type": "array", "items": {"type": "string"}},
            },
        },
    )
    async def menu_apply(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        return await apply_menu(
            extra_deny=args.get("extra_deny") or (),
            extra_allow=args.get("extra_allow") or (),
            reason="手动触发",
        )

    # ------------------------------------------------------------ 工具箱
    @tool(
        "tg_kit_react",
        "给当前消息加一个 emoji 反应；不传 emoji 表示撤销本机器人加过的反应。仅 Telegram 可用。",
        {
            "type": "object",
            "properties": {
                "emoji": {"type": "string", "description": "表情字符，例如 👍 ❤️ 😂；留空=撤销"},
                "message_id": {"type": "integer", "description": "可选：指定消息 id，默认用当前/引用消息"},
            },
        },
    )
    async def react(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        ctx = await _context()
        chat_id = chat_id_of(ctx)
        if not chat_id:
            return {"ok": False, "error": "拿不到 chat_id，无法设置反应"}
        message_id = args.get("message_id") or message_id_of(ctx)
        if message_id is None:
            return {"ok": False, "error": "拿不到消息 ID，无法设置反应"}
        emoji = parse_react_emoji(str(args.get("emoji") or "")) or None
        await platform_api.call(
            "telegram.set_message_reaction",
            plugin_id=PLUGIN_ID,
            chat_id=chat_id,
            message_id=int(message_id),
            emoji=emoji,
        )
        return {"ok": True, "action": "已取消反应" if emoji is None else f"已添加反应 {emoji}"}

    @tool(
        "tg_kit_poll",
        "在 Telegram 群里创建投票。至少 2 个选项、最多 10 个。用户要发起投票时用它。",
        {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "投票问题"},
                "options": {"type": "array", "items": {"type": "string"}, "description": "选项列表"},
            },
            "required": ["question", "options"],
        },
    )
    async def poll(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        question = str(args.get("question") or "").strip()
        raw_options = args.get("options")
        if isinstance(raw_options, str):
            # 工具参数被模型写成逗号串时也认
            options = [p.strip() for p in re.split(r"[,，|]", raw_options) if p.strip()]
        else:
            options = [str(p).strip() for p in (raw_options or []) if str(p).strip()]
        if not question:
            return {"ok": False, "error": "投票问题不能为空"}
        if len(options) < 2:
            return {"ok": False, "error": "投票至少需要 2 个选项"}
        options = options[:POLL_MAX_OPTIONS]
        ctx = await _context()
        chat_id = chat_id_of(ctx)
        if not chat_id:
            return {"ok": False, "error": "该指令需要在 Telegram 群里使用"}
        await platform_api.call(
            "telegram.send_poll",
            plugin_id=PLUGIN_ID,
            chat_id=chat_id,
            question=question,
            options=options,
        )
        return {"ok": True, "message": f"已创建投票：{question}", "options": options}

    @tool(
        "tg_kit_pin",
        "置顶当前消息或引用消息（Telegram）。想置顶某条通知时用它。",
        {
            "type": "object",
            "properties": {
                "message_id": {"type": "integer", "description": "可选：要置顶的消息 id"},
                "unpin": {"type": "boolean", "description": "true=取消置顶"},
            },
        },
    )
    async def pin(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        ctx = await _context()
        chat_id = chat_id_of(ctx)
        if not chat_id:
            return {"ok": False, "error": "该指令需要在群聊中使用"}
        if args.get("unpin"):
            await platform_api.call("telegram.unpin_chat_message", plugin_id=PLUGIN_ID, chat_id=chat_id)
            return {"ok": True, "message": "已取消置顶"}
        message_id = args.get("message_id") or message_id_of(ctx)
        if message_id is None:
            return {"ok": False, "error": "拿不到消息 ID，无法置顶"}
        await platform_api.call(
            "telegram.pin_chat_message",
            plugin_id=PLUGIN_ID,
            chat_id=chat_id,
            message_id=int(message_id),
        )
        return {"ok": True, "message": "已置顶"}

    @tool(
        "tg_kit_topic",
        "在 Telegram 论坛群里创建新话题。普通群会失败。",
        {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "话题名称"}},
            "required": ["name"],
        },
    )
    async def topic(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        name = str(args.get("name") or "").strip()
        if not name:
            return {"ok": False, "error": "用法：/话题 话题名称"}
        ctx = await _context()
        chat_id = chat_id_of(ctx)
        if not chat_id:
            return {"ok": False, "error": "该指令需要在群聊中使用"}
        await platform_api.call(
            "telegram.create_forum_topic", plugin_id=PLUGIN_ID, chat_id=chat_id, name=name
        )
        return {"ok": True, "message": f"已创建话题：{name}"}

    @tool(
        "tg_kit_url_button",
        "发送一条带内联 URL 按钮的 Telegram 消息。注意：TG 适配器没有回调按钮能力，只能做 URL 按钮。",
        {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "按钮文字（同时作为消息正文）"},
                "url": {"type": "string", "description": "按钮指向的网址"},
            },
            "required": ["text", "url"],
        },
    )
    async def url_button(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        text = str(args.get("text") or "").strip()
        url = str(args.get("url") or "").strip()
        if not text or not url:
            return {"ok": False, "error": "用法：/网页按钮 按钮文字 | https://example.com"}
        ctx = await _context()
        chat_id = chat_id_of(ctx)
        if not chat_id:
            return {"ok": False, "error": "该指令需要在群聊中使用"}
        await platform_api.call(
            "telegram.send_url_button",
            plugin_id=PLUGIN_ID,
            chat_id=chat_id,
            text=text,
            url=url,
        )
        return {"ok": True, "message": "已发送 URL 按钮"}
