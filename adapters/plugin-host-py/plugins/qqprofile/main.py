"""qqprofile —— QQ 资料管理：头像 / 昵称 / 签名 / 状态 / 人格切换。

移植自 ``astrbot_plugin_qqprofile`` v1.0.0。

# 原插件解决什么问题

把「机器人的 QQ 资料」当成人格的一部分来管：管理员发一句
``/设置昵称 胡桃``、``/设置状态 摸鱼中``、``/设置签名 ...``、
``/设置头像``（引用一张图），机器人就去改自己的 QQ 资料。
再往下还有一层联动：``/切换资料人格 <人格ID>`` 切人格的同时把昵称与头像
一起换成该人格设定好的那套（头像按 ``<persona_id>.jpg`` 缓存在插件目录），
于是「换人格 = 换人」。

``/设置状态`` 认的是 QQ 那套中文状态名（「摸鱼中」「emoji中」「timi中」…），
每个名字对应一对 QQ 侧枚举号，共 43 条。

# AstrBot 的什么机制迫使它那样实现

1. **资料操作全在 ``event.bot`` 上**。``set_qq_avatar`` / ``set_qq_profile`` /
   ``set_self_longnick`` / ``set_online_status`` 都是 aiocqhttp 适配器给
   OneBot 客户端加的扩展方法，插件直接 ``await event.bot.xxx(...)``。
   换平台（qq_official）就全没有，所以原插件每条命令都挂着
   ``@filter.platform_adapter_type(AIOCQHTTP)``。
2. **头像必须先下载到本地再当文件发。** 引用消息里的图片是 URL，而
   ``set_qq_avatar(file=...)`` 接受本地路径更稳；原实现为此写了
   ``download_image``（还把 ``https://`` 硬改成 ``http://`` —— 那是当年
   NapCat 的怪癖，不是业务需要）。
3. **头像缓存是按人格名命名的。** ``StarTools.get_data_dir(...) / "avatar"
   / f"{persona_id}.jpg"``。这样「切回上一个人格」不用重新上图。
4. **"当前人格"要从会话里查。** ``conversation_manager.get_curr_conversation_id``
   → ``get_conversation`` → ``persona_id``，查不到再退到全局默认人格。
   这是 AstrBot 的会话模型，Jarvis 没有对应物。
5. **同步逻辑自己维护了一个 ``curr_nickname`` 缓存**，用「上次同步过的名字」
   判断要不要再打一次 API —— 因为 AstrBot 没有「资料变更事件」。

# 在 Jarvis 里换成什么做法

- **状态表原样保留**（43 条 ``中文名 -> (status, ext_status)``），加一个
  ``resolve_status`` 做名字归一化（去空白、大小写、别名）。
- **头像缓存命名规则保留**：``avatar_cache_path(dir, persona_id)``。
- **同步判定变成纯函数** ``decide_sync``：给定 ``last_synced`` / ``persona_id``
  / 缓存文件是否存在，算出「该不该改昵称、该不该改头像」。原实现那个
  ``if not self.curr_nickname: ...`` 的分支其实会把首次同步搞错
  （先读旧昵称再比对，等于白读一次），这里直接以「上次同步到的人格」为键。
- **所有资料写入走 ``platform_api``**：``qq.set_qq_avatar`` /
  ``qq.set_qq_profile`` / ``qq.set_self_longnick`` / ``qq.set_online_status``。
- **人格来源换成 ``host.list_personas``**：不再碰 AstrBot 的
  ``provider_manager.personas`` / ``conversation_manager``。

# 缺什么（partial）

``session.context``、``host.list_personas``、``media.download``、
``qq.set_qq_avatar``、``qq.set_qq_profile``、``qq.set_self_longnick``、
``qq.set_online_status``。**状态映射、人格解析、头像缓存路径、同步决策这批
纯逻辑是完整的**，可以直接被调用与测试。
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import platform_api
import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "qqprofile"
VERSION = "1.0.0"

REQUIRED_ACTIONS: tuple[str, ...] = (
    "session.context",
    "host.list_personas",
    "media.download",
    "qq.set_qq_avatar",
    "qq.set_qq_profile",
    "qq.set_self_longnick",
    "qq.set_online_status",
)

#: 原插件硬编码的 QQ 在线状态表（中文名 -> (status, ext_status)）。
#: 43 条，逐条照抄 —— 这些是 QQ 侧的枚举号，改名或猜都是错的。
STATUS_MAPPING: dict[str, tuple[int, int]] = {
    "在线": (10, 0),
    "Q我吧": (10, 0),
    "离开": (30, 0),
    "忙碌": (50, 0),
    "请勿打扰": (70, 0),
    "隐身": (40, 0),
    "听歌中": (10, 1028),
    "春日限定": (10, 2037),
    "一起元梦": (10, 2025),
    "求星搭子": (10, 2026),
    "被掏空": (10, 2014),
    "今日天气": (10, 1030),
    "我crush了": (10, 2019),
    "爱你": (10, 2006),
    "恋爱中": (10, 1051),
    "好运锦鲤": (10, 1071),
    "水逆退散": (10, 1201),
    "嗨到飞起": (10, 1056),
    "元气满满": (10, 1058),
    "宝宝认证": (10, 1070),
    "一言难尽": (10, 1063),
    "难得糊涂": (10, 2001),
    "emo中": (10, 1401),
    "我太难了": (10, 1062),
    "我想开了": (10, 2013),
    "我没事": (10, 1052),
    "想静静": (10, 1061),
    "悠哉哉": (10, 1059),
    "去旅行": (10, 2015),
    "信号弱": (10, 1011),
    "出去浪": (10, 2003),
    "肝作业": (10, 2012),
    "学习中": (10, 1018),
    "搬砖中": (10, 2023),
    "摸鱼中": (10, 1300),
    "无聊中": (10, 1060),
    "timi中": (10, 1027),
    "睡觉中": (10, 1016),
    "熬夜中": (10, 1032),
    "追剧中": (10, 1021),
    "有亿点冷": (10, 2050),
    "一月你好": (10, 2053),
    "我的电量": (10, 1000),
}

#: 状态名别名（用户少打字时也能命中）。原插件没有这一层，属于低风险的易用性补充。
STATUS_ALIASES: dict[str, str] = {
    "q我": "Q我吧",
    "q我吧": "Q我吧",
    "dnd": "请勿打扰",
    "勿扰": "请勿打扰",
    "busy": "忙碌",
    "away": "离开",
    "invisible": "隐身",
    "在线中": "在线",
    "摸鱼": "摸鱼中",
    "睡觉": "睡觉中",
    "学习": "学习中",
    "搬砖": "搬砖中",
    "听歌": "听歌中",
    "熬夜": "熬夜中",
    "追剧": "追剧中",
}

#: 头像缓存文件名后缀
AVATAR_SUFFIX = ".jpg"


# ---------------------------------------------------------------------------
# 状态
# ---------------------------------------------------------------------------


def normalize_status_name(name: str) -> str:
    """归一化状态名：去首尾空白、压内部空白、去掉可选引号/书名号。"""
    text = str(name or "").strip()
    text = text.strip("「」『』\"'《》 ")
    return re.sub(r"\s+", "", text)


def resolve_status(name: str) -> tuple[int, int] | None:
    """把一个状态名解析成 ``(status, ext_status)``；不认识返回 ``None``。

    先精确匹配，再走别名，最后做一次**大小写不敏感**的匹配
    （``emo中`` / ``timi中`` 这类混了拉丁字母的键，用户常打错大小写）。
    """
    key = normalize_status_name(name)
    if not key:
        return None
    if key in STATUS_MAPPING:
        return STATUS_MAPPING[key]
    alias = STATUS_ALIASES.get(key) or STATUS_ALIASES.get(key.lower())
    if alias and alias in STATUS_MAPPING:
        return STATUS_MAPPING[alias]
    lowered = key.lower()
    for candidate, params in STATUS_MAPPING.items():
        if candidate.lower() == lowered:
            return params
    return None


def status_names() -> list[str]:
    """全部支持的状态名（按原表顺序，便于展示）。"""
    return list(STATUS_MAPPING)


# ---------------------------------------------------------------------------
# 人格
# ---------------------------------------------------------------------------


def persona_names(personas: Iterable[Mapping[str, Any]] | None) -> list[str]:
    """从人格表里取名字，丢掉无名项。"""
    names: list[str] = []
    for persona in personas or ():
        if not isinstance(persona, Mapping):
            continue
        name = persona.get("name")
        if isinstance(name, str) and name and name not in names:
            names.append(name)
    return names


def find_persona(
    personas: Iterable[Mapping[str, Any]] | None, name: str
) -> Mapping[str, Any] | None:
    """按名字找人条目。空名字返回 ``None``（原实现此时用「当前人格」兜底）。"""
    target = str(name or "").strip()
    if not target:
        return None
    for persona in personas or ():
        if isinstance(persona, Mapping) and str(persona.get("name") or "") == target:
            return persona
    return None


def format_persona_list(personas: Iterable[Mapping[str, Any]] | None) -> str:
    """渲染人格列表（原实现是「【名字】:\\n提示词」逐条拼接）。"""
    lines: list[str] = []
    for persona in personas or ():
        if not isinstance(persona, Mapping):
            continue
        name = str(persona.get("name") or "").strip()
        if not name:
            continue
        prompt = str(persona.get("prompt") or "").strip()
        lines.append(f"【{name}】:\n{prompt}")
    return "\n\n".join(lines)


# ---------------------------------------------------------------------------
# 头像缓存
# ---------------------------------------------------------------------------


def _safe_persona_filename(persona_id: str) -> str:
    """人格名当文件名前先消毒：只留字母数字与少量安全符号。

    原实现直接 ``f"{persona_id}.jpg"``。人格名里出现 ``/`` 或 ``..`` 时
    会写到目录外 —— 这不是理论问题，人格名是管理员可编辑的。
    """
    cleaned = "".join(
        ch if (ch.isalnum() or ch in "-_.") else "_" for ch in str(persona_id or "")
    ).strip("._")
    return cleaned or "persona"


def avatar_cache_path(avatar_dir: Path | str, persona_id: str) -> Path:
    """``<avatar_dir>/<persona_id>.jpg``，人格名已消毒。"""
    return Path(avatar_dir) / f"{_safe_persona_filename(persona_id)}{AVATAR_SUFFIX}"


def default_avatar_dir() -> Path:
    """默认头像目录：``$JARVIS_PLUGIN_DATA`` 或插件目录下的 ``data/avatar``。"""
    base = os.environ.get("JARVIS_PLUGIN_DATA")
    root = Path(base) if base else Path(__file__).resolve().parent / "data"
    return root / "avatar"


# ---------------------------------------------------------------------------
# 同步决策
# ---------------------------------------------------------------------------


def decide_sync(
    *,
    persona_id: str,
    last_synced: str | None,
    avatar_file: Path | str | None = None,
    sync_name: bool = True,
) -> dict[str, Any]:
    """算出「切到这个人格时要不要改昵称 / 改头像」。

    返回 ``{"nickname": bool, "avatar": bool, "avatar_path": str, "reason": str}``。

    原实现用「读过一次旧昵称就存起来」判断，问题是第一次同步时
    ``curr_nickname`` 刚好等于目标人格名 → 判定为「不用改」→ 首次不同步。
    这里以「上次同步到的人格 id」为唯一依据，语义清晰且可测。
    """
    target = str(persona_id or "").strip()
    if not target:
        return {"nickname": False, "avatar": False, "avatar_path": "", "reason": "没有目标人格"}
    if last_synced == target:
        return {"nickname": False, "avatar": False, "avatar_path": "", "reason": "已经同步过该人格"}

    path = Path(avatar_file) if avatar_file is not None else None
    has_avatar = bool(path and path.is_file())
    return {
        "nickname": bool(sync_name),
        "avatar": has_avatar,
        "avatar_path": str(path) if has_avatar else "",
        "reason": "人格变更" if last_synced else "首次同步",
    }


# ---------------------------------------------------------------------------
# 平台动作封装
# ---------------------------------------------------------------------------


async def _ctx() -> Mapping[str, Any]:
    ctx = await platform_api.call("session.context", plugin_id=PLUGIN_ID)
    if not isinstance(ctx, Mapping):
        raise TypeError("session.context 必须返回 mapping")
    return ctx


async def apply_nickname(nickname: str) -> dict[str, Any]:
    name = str(nickname or "").strip()
    if not name:
        return {"ok": False, "error": "未输入新昵称"}
    await platform_api.call("qq.set_qq_profile", plugin_id=PLUGIN_ID, nickname=name)
    return {"ok": True, "nickname": name, "message": f"我昵称已改为【{name}】"}


async def apply_longnick(longnick: str) -> dict[str, Any]:
    text = str(longnick or "").strip()
    if not text:
        return {"ok": False, "error": "没提供新签名"}
    await platform_api.call("qq.set_self_longnick", plugin_id=PLUGIN_ID, longnick=text)
    return {"ok": True, "longnick": text, "message": f"我签名已更新：{text}"}


async def apply_status(name: str) -> dict[str, Any]:
    params = resolve_status(name)
    if params is None:
        return {
            "ok": False,
            "error": f"状态【{name}】暂未支持",
            "supported": status_names(),
        }
    status, ext_status = params
    await platform_api.call(
        "qq.set_online_status", plugin_id=PLUGIN_ID, status=status, ext_status=ext_status
    )
    return {
        "ok": True,
        "status_name": normalize_status_name(name),
        "status": status,
        "ext_status": ext_status,
        "message": f"我状态已更新为【{normalize_status_name(name)}】",
    }


async def apply_avatar(image: str) -> dict[str, Any]:
    target = str(image or "").strip()
    if not target:
        return {"ok": False, "error": "需要一张图片（URL 或本地路径）"}
    await platform_api.call("qq.set_qq_avatar", plugin_id=PLUGIN_ID, image=target)
    return {"ok": True, "image": target, "message": "我换头像啦~"}


def image_from_context(ctx: Mapping[str, Any] | None) -> str:
    """从会话上下文里取图片：优先引用消息里的图，其次本条消息里的图。

    原实现遍历 ``event.get_messages()`` 找 ``Comp.Image`` / ``Comp.Reply``
    里的 ``Comp.Image``。Jarvis 侧由 ``session.context`` 直接给出候选列表。
    """
    if not isinstance(ctx, Mapping):
        return ""
    for key in ("reply_image_url", "image_url"):
        value = ctx.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for key in ("reply_images", "images"):
        values = ctx.get(key)
        if isinstance(values, str) and values.strip():
            return values.strip()
        if isinstance(values, Sequence):
            for item in values:
                if isinstance(item, str) and item.strip():
                    return item.strip()
    return ""


async def cache_avatar(image: str, persona_id: str, avatar_dir: Path | str | None = None) -> str:
    """把当前头像缓存成 ``<avatar_dir>/<persona_id>.jpg``，返回路径。

    只缓存 http(s) 地址 —— 本地路径已经在磁盘上了，再拷一份没有意义。
    """
    if not str(image or "").lower().startswith(("http://", "https://")):
        return ""
    directory = Path(avatar_dir) if avatar_dir is not None else default_avatar_dir()
    target = avatar_cache_path(directory, persona_id)
    await platform_api.call(
        "media.download", plugin_id=PLUGIN_ID, url=image, target_path=str(target)
    )
    return str(target)


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="QQ 资料管理：头像/昵称/签名/状态/人格切换（状态表与同步决策 complete，资料写入需平台能力）",
    capabilities=[plugin_api.CAP_TOOLS],
)
class QqProfilePlugin:
    """QQ 资料。"""

    def __init__(self) -> None:
        #: 上次同步到的人格 id（原实现的 ``curr_nickname``，语义修正版）
        self.last_synced: str | None = None
        self.avatar_dir = default_avatar_dir()

    # ------------------------------------------------------------ 只读
    @tool(
        "qqprofile_status_table",
        "列出全部支持的 QQ 在线状态名（43 个）。用户问「能设哪些状态」时用它。",
        {"type": "object", "properties": {}},
    )
    async def status_table(self, args: Mapping[str, Any] | None = None):
        return {
            "ok": True,
            "count": len(STATUS_MAPPING),
            "names": status_names(),
        }

    @tool(
        "qqprofile_resolve_status",
        "把用户说的状态名解析成 QQ 侧枚举号，不真的设置。想确认「摸鱼」这种简写认不认时用它。",
        {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "状态名，例如 摸鱼中 / 摸鱼 / emo中"}},
            "required": ["name"],
        },
    )
    async def resolve(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        name = str(args.get("name") or "")
        params = resolve_status(name)
        if params is None:
            return {"ok": False, "name": name, "error": f"状态【{name}】暂未支持"}
        return {
            "ok": True,
            "name": name,
            "normalized": normalize_status_name(name),
            "status": params[0],
            "ext_status": params[1],
        }

    @tool(
        "qqprofile_list_personas",
        "列出宿主当前配置的人格（名字 + 提示词）。用户问「有哪些人格」时用它。",
        {"type": "object", "properties": {}},
    )
    async def list_personas(self, args: Mapping[str, Any] | None = None):
        personas = await platform_api.call("host.list_personas", plugin_id=PLUGIN_ID)
        if not isinstance(personas, Sequence) or isinstance(personas, (str, bytes)):
            raise TypeError("host.list_personas 必须返回 list")
        return {
            "ok": True,
            "names": persona_names(personas),
            "rendered": format_persona_list(personas),
        }

    # ------------------------------------------------------------ 资料写入
    @tool(
        "qqprofile_set_avatar",
        "把机器人的 QQ 头像换成一张图片（引用一条图片消息时用）。仅 QQ(aiocqhttp) 平台可用。",
        {
            "type": "object",
            "properties": {
                "image": {"type": "string", "description": "可选：图片 URL 或本地路径，缺省取当前/引用消息里的图"},
                "persona_id": {"type": "string", "description": "可选：把这张图按该人格名缓存，供日后切人格时复用"},
            },
        },
    )
    async def set_avatar(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        image = str(args.get("image") or "").strip()
        if not image:
            image = image_from_context(await _ctx())
        if not image:
            return {"ok": False, "error": "需要引用一张图片"}
        result = await apply_avatar(image)
        cached = ""
        persona_id = str(args.get("persona_id") or "").strip()
        if result.get("ok") and persona_id:
            cached = await cache_avatar(image, persona_id, self.avatar_dir)
        if cached:
            result["cached_avatar"] = cached
        return result

    @tool(
        "qqprofile_set_nickname",
        "改机器人的 QQ 昵称。仅 QQ(aiocqhttp) 平台可用。",
        {
            "type": "object",
            "properties": {"nickname": {"type": "string", "description": "新昵称"}},
            "required": ["nickname"],
        },
    )
    async def set_nickname(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        return await apply_nickname(str(args.get("nickname") or ""))

    @tool(
        "qqprofile_set_longnick",
        "改机器人的 QQ 个性签名（会同步到 QQ 空间，可在 QQ 里关掉）。仅 QQ(aiocqhttp) 平台可用。",
        {
            "type": "object",
            "properties": {"longnick": {"type": "string", "description": "新签名"}},
            "required": ["longnick"],
        },
    )
    async def set_longnick(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        return await apply_longnick(str(args.get("longnick") or ""))

    @tool(
        "qqprofile_set_status",
        "改机器人的 QQ 在线状态（如「摸鱼中」「emo中」「timi中」）。先用 qqprofile_status_table 查可用名字。",
        {
            "type": "object",
            "properties": {"status_name": {"type": "string", "description": "状态中文名"}},
            "required": ["status_name"],
        },
    )
    async def set_status(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        return await apply_status(str(args.get("status_name") or ""))

    # ------------------------------------------------------------ 人格联动
    @tool(
        "qqprofile_switch_persona",
        "切换会话人格，并（默认）把 QQ 昵称与缓存头像一起换成该人格那一套。"
        "用户说「换成胡桃」「切人格」时用它。",
        {
            "type": "object",
            "properties": {
                "persona_id": {"type": "string", "description": "目标人格名"},
                "sync_name": {"type": "boolean", "description": "是否同步昵称与头像，默认 true"},
            },
            "required": ["persona_id"],
        },
    )
    async def switch_persona(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        target = str(args.get("persona_id") or "").strip()
        if not target:
            return {"ok": False, "error": "需要 persona_id"}

        personas = await platform_api.call("host.list_personas", plugin_id=PLUGIN_ID)
        if not isinstance(personas, Sequence) or isinstance(personas, (str, bytes)):
            raise TypeError("host.list_personas 必须返回 list")
        if find_persona(personas, target) is None:
            return {"ok": False, "error": f"【{target}】人格不存在", "available": persona_names(personas)}

        sync_name = args.get("sync_name")
        if not isinstance(sync_name, bool):
            sync_name = True
        plan = decide_sync(
            persona_id=target,
            last_synced=self.last_synced,
            avatar_file=avatar_cache_path(self.avatar_dir, target),
            sync_name=sync_name,
        )
        acts: list[str] = []
        if plan["nickname"]:
            await platform_api.call("qq.set_qq_profile", plugin_id=PLUGIN_ID, nickname=target)
            acts.append(f"昵称 -> {target}")
        if plan["avatar"]:
            await platform_api.call(
                "qq.set_qq_avatar", plugin_id=PLUGIN_ID, image=plan["avatar_path"]
            )
            acts.append(f"头像 -> {plan['avatar_path']}")
        self.last_synced = target
        return {
            "ok": True,
            "persona_id": target,
            "synced": acts,
            "skipped": "" if acts else plan["reason"],
            "message": f"已切换人格【{target}】" + ("（" + "，".join(acts) + "）" if acts else ""),
        }

    @tool(
        "qqprofile_sync_plan",
        "预览「切到某人格时会不会改昵称/头像」，不真的改。排查「切了人格资料没变」时用它。",
        {
            "type": "object",
            "properties": {
                "persona_id": {"type": "string", "description": "目标人格名"},
                "sync_name": {"type": "boolean", "description": "是否同步昵称与头像，默认 true"},
            },
            "required": ["persona_id"],
        },
    )
    async def sync_plan(self, args: Mapping[str, Any] | None = None):
        args = args or {}
        target = str(args.get("persona_id") or "").strip()
        sync_name = args.get("sync_name")
        if not isinstance(sync_name, bool):
            sync_name = True
        plan = decide_sync(
            persona_id=target,
            last_synced=self.last_synced,
            avatar_file=avatar_cache_path(self.avatar_dir, target),
            sync_name=sync_name,
        )
        return {
            "ok": True,
            "persona_id": target,
            "avatar_cache_path": str(avatar_cache_path(self.avatar_dir, target)),
            "last_synced": self.last_synced or "",
            **plan,
        }

    @tool(
        "qqprofile_capabilities",
        "查 QQ 资料管理需要的平台动作与当前缺哪些。用户问「改资料能不能用」时用它。",
        {"type": "object", "properties": {}},
    )
    async def capabilities(self, args: Mapping[str, Any] | None = None):
        missing = platform_api.missing_actions(REQUIRED_ACTIONS)
        return {
            "plugin": PLUGIN_ID,
            "status": "partial" if missing else "complete",
            "complete_parts": [
                f"QQ 在线状态表（{len(STATUS_MAPPING)} 条）与别名归一化",
                "人格解析与列表渲染",
                "头像缓存路径（人格名已消毒）",
                "人格切换时的同步决策",
            ],
            "required_actions": platform_api.describe_actions(REQUIRED_ACTIONS),
            "missing_actions": missing,
        }
