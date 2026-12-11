"""zanwo —— 给群友 QQ 名片点赞。

移植自 ``astrbot_plugin_zanwo`` v1.0.0（从 ``astrbot_plugin_entertainment`` 拆出）。

# 原插件解决什么问题

群里有人发「赞我」或 @ 机器人，机器人给他的 QQ 名片点赞；
支持「订阅点赞」（每天自动给订阅者点一次，靠 ``zanwo_date`` 记录今天做没做）；
管理员可以查「谁赞了我」。

三条回复语池（成功 / 已达上限 / 陌生人）随机挑一句，带
``{username}`` / ``{total_likes}`` 占位符。

# AstrBot 的什么机制迫使它那样实现

1. **点赞没有幂等接口。** OneBot 的 ``send_like`` 一次最多 10 个，
   要凑 50 个得连调 5 次；上限怎么表达也没有统一规范，只能靠**错误文案**
   判断：原实现 ``except ActionFailed`` 后 ``if "已达" in msg`` /
   ``elif "权限" in msg`` / ``else`` 分三种情况随机挑不同语池。
   这是个典型的「用字符串匹配猜语义」，但它是当时唯一可用的信号 ——
   移植时**保留这个意图**：把「异常 → 三类结局」的判定抽成
   ``classify_like_error``，并把一类的信号做成可扩展表。
2. **每天一次靠 ``zanwo_date`` 自写配置。** AstrBot 没有定时任务钩子给
   这个量级的插件用，所以原实现在每次点赞后 ``config.save_config()``
   写当天日期；下次再看日期是不是今天。
3. **``@filter.regex(r"^赞.*")``** 当触发条件 —— 因为用户不会规规矩矩
   打 ``/赞我``，而是「赞我」「赞一下」「赞赞」。正则比命令名宽容。
4. **``event.get_messages()`` 里找 At 段**才知道要赞谁；``Comp.At`` 的
   ``qq`` 是字符串，还要排掉 ``self_id``（自己）。

# 在 Jarvis 里换成什么做法

- **错误分类保留，但做成显式表**：``LIKE_ERROR_SIGNALS``（信号词 -> 类别）。
  三类结局：``limit``（今日已达上限）/ ``permission``（对方设了权限）/
  ``stranger``（其它，按陌生人处理）。
- **点赞循环抽成 ``like_user``**：次数、每次批量、最多尝试轮数都可配，
  且**把每一次 ``send_like`` 的结果如实累计**（成功 +10，失败即停）。
  原实现的 ``error_reply`` 在「一次都没成功」时可能未被赋值，
  这里用显式返回值修掉。
- **每日订阅变成 ``DailyGuard``**：注入日期与时钟，``should_run(today)``
  纯判定；原实现的 ``_trigger_auto_like`` 逻辑（有订阅、今天没做过 → 做）
  被完整保留并可测。
- **回复语池原样保留**（成功的 11 条、上限的 8 条、陌生人的 8 条），
  ``render_reply`` 做占位符替换（``{username}`` / ``{total_likes}``）。
- **平台调用走 ``platform_api``**：``qq.get_stranger_info`` /
  ``qq.send_like`` / ``qq.get_profile_like``。

# 缺什么（partial）

``qq.send_like``（真正点赞）、``qq.get_stranger_info``（取昵称）、
``qq.get_profile_like``（查谁赞了我）、``session.context``（拿会话与 @ 列表）。
**错误分类、点赞轮次计算、每日守卫、语池渲染是完整的**，可直接测试。
"""

from __future__ import annotations

import random
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Callable, Iterable, Mapping, Sequence

import platform_api
import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "zanwo"
VERSION = "1.0.0"

REQUIRED_ACTIONS: tuple[str, ...] = (
    "session.context",
    "qq.get_stranger_info",
    "qq.send_like",
    "qq.get_profile_like",
)

#: 一次 ``send_like`` 最多点几个（OneBot 侧限制）
LIKE_BATCH = 10

#: 一次请求最多连调几次（10 × 5 = 50，原实现的上限）
MAX_ROUNDS = 5

#: 「赞我」的触发正则（原插件 ``@filter.regex(r"^赞.*")``）
TRIGGER_RE = re.compile(r"^赞")

# ---------------------------------------------------------------------------
# 语池（逐条照抄原实现，一个字没改）
# ---------------------------------------------------------------------------

SUCCESS_RESPONSES: tuple[str, ...] = (
    "👍{total_likes}",
    "赞了赞了",
    "点赞成功！",
    "给{username}点了{total_likes}个赞",
    "赞送出去啦！一共{total_likes}个哦！",
    "为{username}点赞成功！总共{total_likes}个！",
    "点了{total_likes}个，快查收吧！",
    "赞已送达，请注意查收~ 一共{total_likes}个！",
    "给{username}点了{total_likes}个赞，记得回赞哟！",
    "赞了{total_likes}次，看看收到没？",
    "点了{total_likes}赞，没收到可能是我被风控了",
)

LIMIT_RESPONSES: tuple[str, ...] = (
    "今天给{username}的赞已达上限",
    "赞了那么多还不够吗？",
    "{username}别太贪心哟~",
    "今天赞过啦！",
    "今天已经赞过啦~",
    "已经赞过啦~",
    "还想要赞？不给了！",
    "已经赞过啦，别再点啦！",
)

STRANGER_RESPONSES: tuple[str, ...] = (
    "不加好友不赞",
    "我和你有那么熟吗？",
    "你谁呀？",
    "你是我什么人凭啥要我赞你？",
    "不想赞你这个陌生人",
    "我不认识你，不赞！",
    "加我好友了吗就想要我赞你？",
    "滚！",
)

#: 错误文案信号 -> 结局类别。顺序有意义：先命中的先用。
#: 原实现是 ``if "已达" / elif "权限" / else``，这里把它变成数据。
LIKE_ERROR_SIGNALS: tuple[tuple[str, str], ...] = (
    ("已达", "limit"),
    ("上限", "limit"),
    ("今天", "limit"),
    ("权限", "permission"),
    ("隐私", "permission"),
    ("陌生人", "stranger"),
    ("好友", "stranger"),
)

#: ``permission`` 类别的固定回复（原实现单独写死了一句）
PERMISSION_REPLY = "你设了权限不许陌生人赞你"

#: 结局 -> 语池
POOLS: dict[str, tuple[str, ...]] = {
    "success": SUCCESS_RESPONSES,
    "limit": LIMIT_RESPONSES,
    "permission": (PERMISSION_REPLY,),
    "stranger": STRANGER_RESPONSES,
}


# ---------------------------------------------------------------------------
# 错误分类与文案
# ---------------------------------------------------------------------------


def classify_like_error(message: str) -> str:
    """把 ``send_like`` 的错误文案分成结局类别。

    返回 ``"limit"`` / ``"permission"`` / ``"stranger"``。

    为什么靠字符串：OneBot 没有结构化错误码，各实现（NapCat / go-cqhttp /
    LLOneBot）都只在 message 里写人话。原实现依赖这一点，这里保留同样的
    信号但做成表，方便以后加信号而不用改分支。
    """
    text = str(message or "")
    for signal, category in LIKE_ERROR_SIGNALS:
        if signal in text:
            return category
    return "stranger"


def pick_reply(category: str, *, rng: random.Random | None = None) -> str:
    """从对应语池里随机挑一句（未替换占位符）。"""
    pool = POOLS.get(category) or STRANGER_RESPONSES
    chooser = rng.choice if rng is not None else random.choice
    return chooser(list(pool))


def render_reply(template: str, *, username: str = "", total_likes: int = 0) -> str:
    """替换 ``{username}`` / ``{total_likes}``。"""
    text = str(template or "")
    if "{username}" in text:
        text = text.replace("{username}", username or "未知用户")
    if "{total_likes}" in text:
        text = text.replace("{total_likes}", str(int(total_likes)))
    return text


# ---------------------------------------------------------------------------
# 点赞轮次（纯逻辑）
# ---------------------------------------------------------------------------


@dataclass
class LikeOutcome:
    """一次点赞尝试的结果。

    ``category`` 决定用哪套语池，语义与原实现一致：**只要有一轮成功就算
    success**（``reply = success if total_likes > 0 else error_reply``）。
    ``terminated_by`` 单独记「为什么停」—— 中途撞上限也能让调用方/运维看到，
    不用去翻日志。
    """

    user_id: str
    total_likes: int = 0
    rounds: int = 0
    category: str = "success"
    error: str = ""
    username: str = ""
    terminated_by: str = ""

    @property
    def ok(self) -> bool:
        return self.total_likes > 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "username": self.username,
            "total_likes": self.total_likes,
            "rounds": self.rounds,
            "category": self.category,
            "terminated_by": self.terminated_by,
            "error": self.error,
        }


async def like_user(
    user_id: str,
    *,
    batch: int = LIKE_BATCH,
    max_rounds: int = MAX_ROUNDS,
    sender: Callable[..., Any] | None = None,
    nickname: str = "",
) -> LikeOutcome:
    """给一个用户点赞，最多 ``max_rounds`` 轮、每轮 ``batch`` 个。

    ``sender`` 是 ``async (user_id, times) -> None``；缺省走
    ``platform_api.call("qq.send_like", ...)``。抛异常时按
    ``classify_like_error`` 归类并**立刻停止**（原实现也是 break）。

    与原始实现的一处差别：一次都没成功时 ``category`` 一定是出错类别，
    ``total_likes`` 为 0 —— 原实现在「第一次就抛异常」时
    ``error_reply`` 有值，但若异常发生在奇怪的位置可能拿到未定义变量。
    这里所有字段都有确定值。
    """
    uid = str(user_id or "").strip()
    if not uid:
        return LikeOutcome(user_id="", category="stranger", error="空的目标 id")
    if not uid.isdigit():
        return LikeOutcome(user_id=uid, category="stranger", error="目标 id 不是纯数字")

    call = sender
    if call is None:

        async def call(action_user_id, times):  # type: ignore[misc]
            await platform_api.call(
                "qq.send_like", plugin_id=PLUGIN_ID, user_id=int(action_user_id), times=times
            )

    outcome = LikeOutcome(user_id=uid, username=nickname)
    for _ in range(max(0, int(max_rounds))):
        try:
            result = call(uid, int(batch))
            if hasattr(result, "__await__"):
                await result
        except platform_api.PlatformCapabilityMissing:
            # 缺平台能力**不是**「点赞被拒」，不能落进错误分类
            # （否则「宿主没接平台」会被报成「对方是陌生人」）。
            raise
        except Exception as exc:  # noqa: BLE001 - 平台错误只有文案，必须转成结局
            outcome.error = str(exc)
            outcome.terminated_by = classify_like_error(str(exc))
            outcome.category = outcome.terminated_by
            break
        outcome.total_likes += int(batch)
        outcome.rounds += 1
    else:
        outcome.category = "success" if outcome.ok else "limit"
    if outcome.ok:
        # 只要有一轮成功，对外就是「赞出去了」—— 与原实现的判定一致：
        # ``reply = success if total_likes > 0 else error_reply``。
        # 中途失败的事实留在 ``error`` 与 ``rounds`` 里，不丢。
        outcome.category = "success"
    return outcome


# ---------------------------------------------------------------------------
# 目标解析
# ---------------------------------------------------------------------------


def targets_from_context(
    context: Mapping[str, Any] | None,
    *,
    message_text: str = "",
) -> list[str]:
    """算出该赞谁。

    规则与原实现一致：

    - 只发「赞我」（触发正则命中且正文就是「赞我」）→ 赞发送者自己
    - 否则取 @ 列表（排掉机器人自己）
    - 两者都没有 → 空列表（调用方回「没指定」）
    """
    ctx = context if isinstance(context, Mapping) else {}
    self_id = str(ctx.get("self_id") or ctx.get("bot_id") or "")
    sender_id = str(ctx.get("sender_id") or ctx.get("user_id") or "")

    text = str(message_text if message_text else ctx.get("message_text") or "").strip()
    if text == "赞我" and sender_id:
        return [sender_id]

    ats = ctx.get("at_ids") or ctx.get("mentions") or ()
    if isinstance(ats, str):
        ats = [ats]
    picked: list[str] = []
    for item in ats:
        value = str(item or "").strip()
        if not value or value == self_id or value in picked:
            continue
        picked.append(value)
    if picked:
        return picked
    # 「赞…」但既没 @ 也没写「赞我」：按规则不猜，返回空
    return []


def is_trigger(message_text: str) -> bool:
    """这条消息是不是「赞」类触发（原插件 ``^赞.*``）。"""
    return bool(TRIGGER_RE.match(str(message_text or "").strip()))


# ---------------------------------------------------------------------------
# 每日订阅守卫
# ---------------------------------------------------------------------------


@dataclass
class DailyGuard:
    """「今天做过了没有」的记录器。

    原实现把日期写进插件配置（``zanwo_date``），Jarvis 侧由宿主自己存 ——
    这里只管判定与记忆，落盘交给调用方。
    """

    last_date: str = ""
    clock: Callable[[], datetime] | None = None

    def today(self) -> str:
        moment = self.clock() if self.clock is not None else datetime.now()
        return moment.date().strftime("%Y-%m-%d")

    def should_run(self, *, has_subscribers: bool = True) -> bool:
        """有订阅者、且今天还没做过 → True。"""
        if not has_subscribers:
            return False
        return self.last_date != self.today()

    def mark(self, today: str | None = None) -> str:
        self.last_date = today or self.today()
        return self.last_date


def date_string(value: date | datetime | None = None) -> str:
    moment = value if value is not None else datetime.now()
    if isinstance(moment, datetime):
        return moment.date().strftime("%Y-%m-%d")
    return moment.strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# 回复渲染（一批目标 -> 一段文本）
# ---------------------------------------------------------------------------


def render_outcomes(
    outcomes: Sequence[LikeOutcome],
    *,
    rng: random.Random | None = None,
) -> str:
    """把每个目标的结局渲染成一行，整体用换行连起来（原实现 ``"\\n".join``）。"""
    lines: list[str] = []
    for outcome in outcomes:
        template = pick_reply(outcome.category, rng=rng)
        lines.append(
            render_reply(template, username=outcome.username, total_likes=outcome.total_likes)
        )
    return "\n".join(lines).strip()


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="给群友 QQ 名片点赞（分类/守卫/语池 complete，真正点赞需平台能力）",
    capabilities=[plugin_api.CAP_TOOLS],
)
class ZanwoPlugin:
    """QQ 点赞。"""

    def __init__(self) -> None:
        self.guard = DailyGuard()
        self.subscribed_users: list[str] = []
        self.white_list_groups: list[str] = []

    # ------------------------------------------------------------ 内部
    def _group_allowed(self, context: Mapping[str, Any] | None) -> bool:
        """群白名单：配了白名单且当前在群里，就只认白名单里的群。"""
        if not self.white_list_groups:
            return True
        ctx = context if isinstance(context, Mapping) else {}
        group_id = str(ctx.get("chat_id") or ctx.get("group_id") or "")
        if not group_id:
            return True
        return group_id in self.white_list_groups

    async def _like_targets(
        self, target_ids: Sequence[str], *, max_rounds: int = MAX_ROUNDS
    ) -> list[LikeOutcome]:
        """逐个点赞，先取昵称（拿不到昵称不该阻断点赞）。

        ``get_stranger_info`` 缺能力时会**抛**（不是静默跳过）：
        只有 ``qq.send_like`` 才会导致「赞不出去」，而昵称缺失只是文案不好看。
        所以这里对 ``PlatformCapabilityMissing`` 的处理是：把「取昵称」这个
        动作单独降级掉，而不是让整个点赞失败。
        """
        outcomes: list[LikeOutcome] = []
        nickname_supported = platform_api.supports("qq.get_stranger_info")
        for uid in target_ids:
            nickname = ""
            if nickname_supported:
                try:
                    info = await platform_api.call(
                        "qq.get_stranger_info", plugin_id=PLUGIN_ID, user_id=int(uid)
                    )
                    if isinstance(info, Mapping):
                        nickname = str(info.get("nickname") or info.get("nick") or "")
                except platform_api.PlatformCapabilityMissing:
                    nickname_supported = False
                except Exception:  # noqa: BLE001 - 取昵称失败不影响点赞
                    nickname = ""
            outcomes.append(
                await like_user(uid, max_rounds=max_rounds, nickname=nickname)
            )
        return outcomes

    # ------------------------------------------------------------ 工具
    @tool(
        "like_qq_profile",
        "给 QQ 名片点赞。用户说「赞我」「给 @某人 点个赞」时用它。"
        "默认给当前发言者点赞；也可以给明确的 QQ 号点赞。",
        {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "点赞目标：self/me/我 = 当前发言者；或明确的 QQ 号",
                },
                "times": {
                    "type": "integer",
                    "description": f"最多点几个赞（默认 {LIKE_BATCH * MAX_ROUNDS}，按 {LIKE_BATCH} 个一轮）",
                },
            },
        },
    )
    async def like(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        ctx = await platform_api.call("session.context", plugin_id=PLUGIN_ID)
        if not isinstance(ctx, Mapping):
            raise TypeError("session.context 必须返回 mapping")
        if not self._group_allowed(ctx):
            return {"ok": False, "error": "当前会话不允许使用点赞功能。"}

        target = str(args.get("target") or "self").strip()
        lowered = target.lower()
        if lowered in ("", "self", "me", "我", "自己", "我自己"):
            target_ids = [str(ctx.get("sender_id") or ctx.get("user_id") or "")]
        elif target.isdigit():
            target_ids = [target]
        else:
            return {"ok": False, "error": "只能给当前发言者点赞，或给明确提供的 QQ 号点赞。"}
        target_ids = [t for t in target_ids if t]
        if not target_ids:
            return {"ok": False, "error": "拿不到发送者 id，无法点赞。"}

        times = args.get("times")
        rounds = MAX_ROUNDS
        if isinstance(times, int) and times > 0:
            rounds = max(1, min(MAX_ROUNDS, -(-times // LIKE_BATCH)))

        outcomes = await self._like_targets(target_ids, max_rounds=rounds)
        auto = await self._maybe_auto_like()
        return {
            "ok": any(o.ok for o in outcomes),
            "results": [o.as_dict() for o in outcomes],
            "reply": render_outcomes(outcomes),
            "auto_like": auto,
        }

    @tool(
        "like_qq_profile_from_message",
        "按消息内容给「赞我」或 @ 到的人点赞（模拟原插件的正则触发）。想知道某条消息会赞谁时用它。",
        {
            "type": "object",
            "properties": {
                "message_text": {"type": "string", "description": "用户这条消息的原文"},
                "dry_run": {"type": "boolean", "description": "true=只算出目标，不真的点赞"},
            },
            "required": ["message_text"],
        },
    )
    async def like_from_message(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        text = str(args.get("message_text") or "")
        if not is_trigger(text):
            return {"ok": False, "error": "这条消息不是「赞」类触发", "targets": []}
        ctx = await platform_api.call("session.context", plugin_id=PLUGIN_ID)
        if not isinstance(ctx, Mapping):
            raise TypeError("session.context 必须返回 mapping")
        targets = targets_from_context(ctx, message_text=text)
        if not targets:
            return {"ok": False, "error": "没指定要赞谁（既不是「赞我」也没 @ 人）", "targets": []}
        if args.get("dry_run"):
            return {"ok": True, "dry_run": True, "targets": targets}
        if not self._group_allowed(ctx):
            return {"ok": False, "error": "当前会话不允许使用点赞功能。", "targets": targets}
        outcomes = await self._like_targets(targets)
        return {
            "ok": any(o.ok for o in outcomes),
            "targets": targets,
            "results": [o.as_dict() for o in outcomes],
            "reply": render_outcomes(outcomes),
        }

    # ------------------------------------------------------------ 订阅
    @tool(
        "like_subscribe",
        "订阅每日自动点赞（每天给订阅者点一次）。用户说「订阅点赞」时用它。",
        {
            "type": "object",
            "properties": {"user_id": {"type": "string", "description": "可选：要订阅的用户 id，缺省取当前发言者"}},
        },
    )
    async def subscribe(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        uid = str(args.get("user_id") or "").strip()
        if not uid:
            ctx = await platform_api.call("session.context", plugin_id=PLUGIN_ID)
            uid = str((ctx or {}).get("sender_id") or (ctx or {}).get("user_id") or "")
        if not uid:
            return {"ok": False, "error": "拿不到用户 id。"}
        if uid in self.subscribed_users:
            return {"ok": False, "error": "你已经订阅点赞了哦~"}
        self.subscribed_users.append(uid)
        return {"ok": True, "subscribed": list(self.subscribed_users), "message": "订阅成功！我将每天自动为你点赞"}

    @tool(
        "like_unsubscribe",
        "取消每日自动点赞订阅。",
        {
            "type": "object",
            "properties": {"user_id": {"type": "string", "description": "可选：要退订的用户 id"}},
        },
    )
    async def unsubscribe(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        uid = str(args.get("user_id") or "").strip()
        if not uid:
            ctx = await platform_api.call("session.context", plugin_id=PLUGIN_ID)
            uid = str((ctx or {}).get("sender_id") or (ctx or {}).get("user_id") or "")
        if uid not in self.subscribed_users:
            return {"ok": False, "error": "你还没有订阅点赞哦~"}
        self.subscribed_users = [x for x in self.subscribed_users if x != uid]
        return {"ok": True, "subscribed": list(self.subscribed_users), "message": "已取消订阅！我将不再自动给你点赞"}

    @tool(
        "like_list_subscriptions",
        "查看订阅了每日点赞的用户列表。",
        {"type": "object", "properties": {}},
    )
    async def list_subscriptions(self, args: Mapping[str, Any] | None = None):
        return {
            "ok": True,
            "count": len(self.subscribed_users),
            "users": list(self.subscribed_users),
            "last_auto_like": self.guard.last_date,
        }

    @tool(
        "like_who_liked_me",
        "查谁给机器人点过赞、各点了几次（管理员）。",
        {"type": "object", "properties": {}},
    )
    async def who_liked_me(self, args: Mapping[str, Any] | None = None):
        data = await platform_api.call("qq.get_profile_like", plugin_id=PLUGIN_ID)
        users: list[dict[str, Any]] = []
        if isinstance(data, Mapping):
            infos = (data.get("favoriteInfo") or {}).get("userInfos") or []
            if isinstance(infos, list):
                for user in infos:
                    if not isinstance(user, Mapping):
                        continue
                    nick = str(user.get("nick") or "")
                    count = user.get("count")
                    if nick and isinstance(count, int) and count > 0:
                        users.append({"nick": nick, "count": count})
        lines = [f"【{u['nick']}】赞了我{u['count']}次" for u in users]
        return {
            "ok": True,
            "count": len(users),
            "users": users,
            "reply": "\n".join(lines) or "暂无有效的点赞信息",
        }

    # ------------------------------------------------------------ 每日
    async def _maybe_auto_like(self) -> dict[str, Any]:
        """到点就撒一轮订阅点赞（原实现 ``_trigger_auto_like``）。

        能力缺失**不吞** —— 但也不阻断调用方：返回里如实写 ``skipped`` 与原因。
        这与「静默失败」的区别是：调用方拿得到理由。
        """
        if not self.guard.should_run(has_subscribers=bool(self.subscribed_users)):
            return {"ran": False, "reason": "今天已经跑过或没有订阅者"}
        today = self.guard.mark()
        try:
            outcomes = await self._like_targets(list(self.subscribed_users))
        except platform_api.PlatformCapabilityMissing as exc:
            return {"ran": False, "date": today, "skipped": True, "reason": exc.action}
        return {
            "ran": True,
            "date": today,
            "count": len(outcomes),
            "likes": sum(o.total_likes for o in outcomes),
        }

    @tool(
        "like_run_daily",
        "手动跑一次每日订阅点赞（会占用今天的额度，正常情况下由调度器触发）。",
        {"type": "object", "properties": {}},
    )
    async def run_daily(self, args: Mapping[str, Any] | None = None):
        return await self._maybe_auto_like()

    @tool(
        "like_capabilities",
        "查点赞需要的平台动作与当前缺哪些。用户问「点赞能不能用」时用它。",
        {"type": "object", "properties": {}},
    )
    async def capabilities(self, args: Mapping[str, Any] | None = None):
        missing = platform_api.missing_actions(REQUIRED_ACTIONS)
        return {
            "plugin": PLUGIN_ID,
            "status": "partial" if missing else "complete",
            "complete_parts": [
                "点赞错误分类（错误文案 -> limit/permission/stranger）",
                f"点赞轮次计算（{LIKE_BATCH} 个/轮，最多 {MAX_ROUNDS} 轮）",
                "每日订阅守卫（可注入时钟）",
                "三套回复语池与占位符替换",
                "目标解析（赞我 / @ 列表 / 排掉自己）",
            ],
            "required_actions": platform_api.describe_actions(REQUIRED_ACTIONS),
            "missing_actions": missing,
        }
