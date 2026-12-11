"""碧蓝航线助手：查玩家档案、建造记录、服务器 ID。

# 原插件解决什么问题

`astrbot_plugin_azurlane_assistant`（203 行）三个命令：

- `/az <UID> <服务器>` —— 玩家档案（等级、收集率、资源、委托/科研进度）
- `/azb <UID> <服务器> [数量]` —— 建造记录（最多 500 条）
- `/azs <服务器名/ID>` —— 服务器 ID 反查

数据来自 B站游戏侧的 `le3-api.game.bilibili.com`，纯 HTTP GET + Cookie。

# AstrBot 的什么机制迫使它那样实现

这个插件是本批里**与 AstrBot 耦合最浅**的一个 —— 它没有用知识库、没有用 LLM、
没有用调度器。逼出来的写法只有三条，全是**平台发送层**的限制：

| 机制 | 逼出来的写法 | 为什么 |
|---|---|---|
| `Comp.Node` / `Nodes` 合并转发 | 建造记录超过 20 行时按 100 行一个 node 切片 | OneBot 的转发节点是分段表达 |
| qq_official 发送端**静默丢弃** Node（连异常都不抛） | `_is_qq_official(event)` 分支，降级成单条纯文本 | 用户会遇到"什么都没收到" |
| 官方通道被动回复**有配额** | `_truncate_bytes(body, 1200, ...)` 主动截断，绝不拆成多条 | 拆条 = 超配额 = 整条被拒 |
| `event.get_platform_name()` | 每条回复都要判平台 | @ 与转发的表达能力因平台而异 |

另外两个**与平台无关**的实现细节值得保留：

- `_resolve_server(name)`：**强制 `str()`**。原注释写「规避 AttributeError」——
  配置里如果是数字，`name.isdigit()` 会炸。
- 建造查询的**分页循环**：`page_size=50`，`target_count // page_size + 2` 轮，
  每轮 `min(page_size, 剩余)`。接口上限 500。

# 在 Jarvis 里换成什么做法

| 原实现 | Jarvis | 差异 |
|---|---|---|
| `@filter.command("az")` 三个命令 | 三个 `@tool` | 内核 v3 只有 `ToolCall` |
| `Comp.Node` 合并转发 | **删掉**。只出文本，用 `max_lines` + `max_text_bytes` 收口 | 宿主没有转发节点 |
| qq_official 分叉 | **删掉**。统一按最保守的平台处理（单条文本 + 字节预算） | 不需要判断平台名 |
| `event.plain_result(text)` | 返回 `{"text": ...}` 给调用方 | 宿主不发消息 |
| `httpx.AsyncClient` | `urllib.request`（`_shared/http_json`） | 零第三方依赖 |
| `self.azurlane_config.get("cookie")` | `plugin.toml` 的 `[config] cookie` | 配置读取方式不同 |

**保留的服务端表**：39 个服务器名 → `(显示名, server_id)` 的映射原样搬过来。
那是游戏侧的固定数据，不是平台相关逻辑。

# 状态

`complete`。唯一降级是**输出形态**：原插件在非官方平台用合并转发分节点展示
（可翻页、可折叠），这里统一成单条文本 + 行数/字节双上限，超了截断并明确告知。

这不是缺陷：Jarvis 的 `ToolResult` 只有 `content` 字符串，没有表示"多条合并转发"
的语义。硬要模拟只会得到一个更差的体验。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Mapping

_PLUGIN_DIR = Path(__file__).resolve().parent
_SHARED = _PLUGIN_DIR.parent / "_shared"
if str(_SHARED) not in sys.path:
    sys.path.insert(0, str(_SHARED))

import http_json  # noqa: E402
import plugin_config  # noqa: E402
from plugin_api import plugin, tool  # noqa: E402

PLUGIN_ID = "azurlane-assistant"
VERSION = "1.0.0"
_MAIN_FILE = __file__

#: 接口主机。B站游戏侧，不是 Jarvis 的端点。
API_HOST = "https://le3-api.game.bilibili.com"

DEFAULTS: dict[str, Any] = {
    "cookie": "",
    "game_id": "182",
    # 接口主机。留成配置项是为了让测试指向本地假服务 —— 测试永远不该打外网。
    "api_host": API_HOST,
    "max_build_records": 500,
    "build_page_size": 50,
    "max_lines": 200,
    "max_text_bytes": 1200,
    "request_timeout": 20.0,
}

#: 请求头。`referer` 指向微信小游戏页面 —— 接口校验它在，别改。
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36 "
        "MicroMessenger/7.0.20.1781"
    ),
    "content-type": "application/json",
    "referer": "https://servicewechat.com/wx3ee6dc49667f3444/26/page-frame.html",
}

#: 39 个服务器的「名字 → (显示名, server_id)」。游戏侧固定数据，原样搬运。
SERVER_MAP: dict[str, tuple[str, str]] = {
    "莱茵演习": ("官网1服-莱茵演习", "101"), "夏威夷": ("ios1服-夏威夷", "201"),
    "巴巴罗萨": ("官网2服-巴巴罗萨", "102"), "珊瑚海": ("ios2服-珊瑚海", "202"),
    "霸王行动": ("官网3服-霸王行动", "103"), "中途岛": ("ios3服-中途岛", "203"),
    "冰山行动": ("官网4服-冰山行动", "104"), "铁底湾": ("ios4服-铁底湾", "204"),
    "彩虹计划": ("官网5服-彩虹计划", "105"), "所罗门": ("ios5服-所罗门", "205"),
    "发电机计划": ("官网6服-发电机计划", "106"), "马里亚纳": ("ios6服-马里亚纳", "206"),
    "瞭望台行动": ("官网7服-瞭望台行动", "107"), "莱特湾": ("ios7服-莱特湾", "207"),
    "十字路口行动": ("官网8服-十字路口行动", "108"), "硫磺岛": ("ios8服-硫磺岛", "208"),
    "朱诺行动": ("官网9服-朱诺行动", "109"), "冲绳岛": ("ios9服-冲绳岛", "209"),
    "杜立特空袭": ("官网10服-杜立特空袭", "110"), "阿留申群岛": ("ios10服-阿留申群岛", "210"),
    "地狱犬行动": ("官网11服-地狱犬行动", "111"), "马耳他": ("ios11服-马耳他", "211"),
    "开罗宣言": ("官网12服-开罗宣言", "112"), "奥林匹克行动": ("官网13服-奥林匹克行动", "113"),
    "小王冠行动": ("官网14服-小王冠行动", "114"), "波茨坦公告": ("官网15服-波茨坦公告", "115"),
    "白色方案": ("官网16服-白色方案", "116"), "瓦尔基里行动": ("官网17服-瓦尔基里行动", "117"),
    "曼哈顿计划": ("官网18服-曼哈顿计划", "118"), "八月风暴": ("官网19服-八月风暴", "119"),
    "秋季旅行": ("官网20服-秋季旅行", "120"), "水星行动": ("官网21服-水星行动", "121"),
    "莱茵河卫兵": ("官网22服-莱茵河卫兵", "122"), "北极光计划": ("官网23服-北极光计划", "123"),
    "长戟计划": ("官网24服-长戟计划", "124"), "暴雨行动": ("官网25服-暴雨行动", "125"),
    "水仙行动": ("官网26服-水仙行动", "126"), "冬月计划": ("官网27服-冬月计划", "127"),
    "长弓计划": ("官网28服-长弓计划", "128"), "裁决协议": ("官网29服-裁决协议", "129"),
}


# ---------------------------------------------------------------------------
# 服务器解析（纯函数）
# ---------------------------------------------------------------------------


def resolve_server(name: Any) -> tuple[str | None, str | None]:
    """服务器名/ID → ``(显示名, server_id)``。认不出返回 ``(None, None)``。

    三种输入都要吃得下：

    1. **纯数字**（`120`）→ 按 server_id 反查
    2. **名字或名字片段**（`秋季` / `秋季旅行`）→ 子串匹配
    3. **都匹配不上** → 认不出

    原注释特别强调 `str()`：配置来源如果是数字，`name.isdigit()` 会直接
    ``AttributeError``。这里在入口就 ``str()``，把这个坑堵死。
    """
    if name is None:
        return None, None
    text = str(name).strip()
    if not text:
        return None, None

    if text.isdigit():
        for display, server_id in SERVER_MAP.values():
            if server_id == text:
                return display, server_id
        # 未登记的 id 也照传：游戏侧可能有新服，本地表没跟上。
        return f"ID:{text}", text

    for key, value in SERVER_MAP.items():
        if text in key:
            return value
    return None, None


def truncate_bytes(text: str, limit: int, suffix: str = "") -> str:
    """按 **UTF-8 字节** 截断，不切开多字节字符。

    为什么不用 ``text[:n]``：那是按字符截，中文一个字 3 字节，
    1200 字符的中文有 3600 字节 —— 平台照样拒。
    """
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    budget = max(limit - len(suffix.encode("utf-8")), 64)
    cut = raw[:budget].decode("utf-8", errors="ignore").rstrip()
    return f"{cut}{suffix}"


def cap_lines(lines: list[str], limit: int, *, suffix: str = "") -> list[str]:
    """行数上限。超出时留前 ``limit`` 行并追加一行说明。"""
    if limit <= 0 or len(lines) <= limit:
        return lines
    head = lines[:limit]
    head.append(suffix or f"…（还有 {len(lines) - limit} 行未显示）")
    return head


# ---------------------------------------------------------------------------
# 数据整形（纯函数，可单测）
# ---------------------------------------------------------------------------


def format_user_detail(data: Mapping[str, Any]) -> str:
    """``get/user_detail`` 的 ``data`` → 给人看的多行文本。

    字段路径全部按接口实际形状：``user_info`` / ``statistics`` /
    ``progress_tracking`` / ``combat_overview``。任一层缺失就跳过那一节，
    不抛 —— 接口偶尔会少给字段，那时宁可少显示一行也别整个查询失败。
    """
    user = data.get("user_info") or {}
    stats = data.get("statistics") or {}
    progress = data.get("progress_tracking") or {}
    combat = data.get("combat_overview") or {}

    lines = [
        f"⚓指挥官: {user.get('nickname') or '?'} (Lv.{user.get('level') or '?'})",
        f"🌐服务器: {user.get('server') or '?'} (UID:{user.get('uid') or '?'})",
        f"📊收集率: {stats.get('collection_rate') or '?'} | 进度: {stats.get('mainline_progress') or '?'}",
        f"🏢舰队: {user.get('guild_name') or '无'}",
        "━━━━━━━━━━━━━━",
        f"💰物资: {stats.get('coins_current') or 0} | ⛽石油: {stats.get('oil_current') or 0}",
        f"🍱存粮: {stats.get('food_current') or 0} | 🤺演习: "
        f"{(combat.get('exercise') or {}).get('today_remaining', '?')}/10",
        "━━━━━━━━━━━━━━",
    ]

    commissions = progress.get("commissions") or {}
    research = progress.get("research") or {}
    lines.append(
        f"📡委托: 🏃{commissions.get('in_progress', 0)} | "
        f"✅{commissions.get('completed', 0)} | 💤{commissions.get('idle', 0)}"
    )
    lines.append(
        f"🧪科研: 🏃{research.get('in_progress', 0)} | "
        f"✅{research.get('completed', 0)} | 💤{research.get('idle', 0)}"
    )

    challenges = combat.get("daily_challenges") or []
    todo = [
        str(item.get("daily_challenge_name") or "")
        for item in challenges
        if isinstance(item, Mapping)
        and int(item.get("daily_challenge_remaining_attempts") or 0) > 0
    ]
    todo = [name for name in todo if name]
    lines.append(f"⚔️待办副本: {', '.join(todo)}" if todo else "⚔️今日副本已全部完成！")
    return "\n".join(lines)


def format_build_records(
    records: list[Mapping[str, Any]],
    *,
    nickname: str = "",
    uid: str = "",
    server: str = "",
    total: int = 0,
) -> list[str]:
    """建造记录的每一行。返回 ``list[str]``（由调用方决定怎么合成一条消息）。"""
    lines = [
        "🏗️ 建造查询",
        f"👤 {nickname or '?'} ({uid or '?'})",
        f"🌐 {server or '?'}",
        f"📊 共{total or len(records)}条，拉取{len(records)}条",
        "━━━━━━━━━━━━━━",
    ]
    for record in records:
        lines.append(
            f"• {record.get('roleName') or '?'} [{record.get('taskName') or '?'}]"
        )
    return lines


# ---------------------------------------------------------------------------
# 接口客户端
# ---------------------------------------------------------------------------


class AzurlaneError(RuntimeError):
    """接口调用失败。``kind`` 区分 ``network`` / ``api`` / ``empty``。"""

    def __init__(self, message: str, *, kind: str = "api", code: Any = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.code = code


class AzurlaneClient:
    """三个接口的薄封装。**外部服务**（B站游戏侧）。"""

    def __init__(
        self,
        *,
        cookie: str = "",
        game_id: str = "182",
        timeout: float = 20.0,
        headers: Mapping[str, str] | None = None,
        host: str = API_HOST,
    ) -> None:
        self.cookie = (cookie or "").strip()
        self.game_id = str(game_id or "182")
        self.timeout = float(timeout) if timeout else 20.0
        self.host = (host or API_HOST).rstrip("/")
        self.headers = dict(headers or DEFAULT_HEADERS)
        if self.cookie:
            self.headers["Cookie"] = self.cookie

    def _get(self, path: str, params: Mapping[str, Any]) -> dict[str, Any]:
        query = "&".join(
            f"{key}={http_json.quote_path(value)}" for key, value in params.items()
        )
        url_path = f"/x/api/azurlane/{path}?{query}"
        try:
            _status, payload = http_json.request_json(
                self.host,
                "GET",
                url_path,
                timeout=self.timeout,
                headers=self.headers,
            )
        except http_json.HttpTransportError as exc:
            raise AzurlaneError(f"网络错误：{exc}", kind="network") from None
        except http_json.HttpStatusError as exc:
            detail = exc.args[0] if exc.args else f"HTTP {exc.status}"
            raise AzurlaneError(
                f"接口返回 HTTP {exc.status}：{detail}", kind="network"
            ) from None

        if not isinstance(payload, dict):
            raise AzurlaneError("接口返回的不是对象", kind="api")
        code = payload.get("code")
        if code != 0:
            # code 非 0 是**业务错误**（uid 不存在、cookie 失效），不是网络问题。
            raise AzurlaneError(
                f"接口提示：{payload.get('message') or payload.get('msg') or '未知错误'}",
                kind="api",
                code=code,
            )
        data = payload.get("data")
        if not isinstance(data, dict):
            raise AzurlaneError("接口没有返回 data", kind="api")
        return data

    def user_detail(self, role_id: str, server_id: str) -> dict[str, Any]:
        return self._get(
            "get/user_detail",
            {"role_id": str(role_id), "server_id": str(server_id), "game_id": self.game_id},
        )

    def build_page(
        self, role_id: str, server_id: str, *, page: int, page_size: int
    ) -> dict[str, Any]:
        return self._get(
            "get/build_record",
            {
                "role_id": str(role_id),
                "server_id": str(server_id),
                "page_num": str(page),
                "page_size": str(page_size),
            },
        )

    def build_records(
        self,
        role_id: str,
        server_id: str,
        *,
        want: int = 10,
        page_size: int = 50,
        hard_max: int = 500,
    ) -> dict[str, Any]:
        """分页拉建造记录。返回 ``{records, nickname, uid, server, total}``。

        分页循环照原实现：``want // page_size + 2`` 轮上限，每轮
        ``min(page_size, 剩余)``。``+2`` 是为了"最后一页不满"和"接口多给"这两种情况。

        首轮就出错 → 抛；后续轮出错 → 停（已拿到的照给）—— 拉了一半的数据
        比一个错误更有用，用户要的是"最近几次建造"。
        """
        target = max(1, min(int(want), int(hard_max)))
        all_records: list[dict[str, Any]] = []
        nickname = uid = server = ""
        total = 0
        rounds = target // max(1, page_size) + 2

        for page in range(1, rounds + 1):
            if len(all_records) >= target:
                break
            ps = min(page_size, target - len(all_records))
            if ps <= 0:
                break
            try:
                data = self.build_page(role_id, server_id, page=page, page_size=ps)
            except AzurlaneError:
                if page == 1:
                    raise
                break  # 拉到一半失败：保留已有结果
            nickname = str(data.get("nickname") or nickname)
            uid = str(data.get("uid") or uid)
            server = str(data.get("serverName") or server)
            block = data.get("buildRecords") or {}
            total = int(block.get("total_count") or total)
            rows = block.get("data") or []
            if not rows:
                break
            all_records.extend(row for row in rows if isinstance(row, Mapping))

        return {
            "records": all_records[:target],
            "nickname": nickname,
            "uid": uid,
            "server": server,
            "total": total,
        }


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="碧蓝航线助手：查玩家档案、建造记录、服务器 ID（数据来自 B站游戏接口）",
    capabilities=["tools"],
)
class AzurlaneAssistant:
    """三个工具，对应原插件的三个命令。"""

    def __init__(self) -> None:
        self.cfg = plugin_config.load_config(
            PLUGIN_ID,
            DEFAULTS,
            manifest_path=plugin_config.default_manifest_path(_MAIN_FILE),
        )

    def client(self) -> AzurlaneClient:
        return AzurlaneClient(
            cookie=str(self.cfg.get("cookie") or ""),
            game_id=str(self.cfg.get("game_id") or "182"),
            timeout=float(self.cfg.get("request_timeout") or 20.0),
            host=str(self.cfg.get("api_host") or API_HOST),
        )

    # -- 输出收口 --------------------------------------------------------

    def render(self, text: str, *, total_lines: int | None = None) -> dict[str, Any]:
        """把文本按行数 + 字节双上限收口。

        两层都要：行数防"500 条建造记录"，字节防"200 行中文 = 60KB"。
        """
        lines = text.split("\n")
        capped = cap_lines(
            lines,
            int(self.cfg.get("max_lines") or 200),
            suffix=f"…（共 {total_lines or len(lines)} 行，超出显示上限）",
        )
        body = "\n".join(capped)
        limit = int(self.cfg.get("max_text_bytes") or 1200)
        truncated = truncate_bytes(
            body, limit, f"\n…（超出单条 {limit} 字节上限，已截断）"
        )
        payload: dict[str, Any] = {"ok": True, "text": truncated}
        if truncated != text:
            payload["truncated"] = True
        return payload

    # -- 服务器 ----------------------------------------------------------

    def lookup_server(self, name: str) -> dict[str, Any]:
        display, server_id = resolve_server(name)
        if not display:
            return {
                "ok": False,
                "error": f"未识别服务器: {name}",
                "hint": "可以给 server_id（如 120）或名字片段（如 秋季）",
            }
        return {"ok": True, "server": display, "server_id": server_id, "text": f"✅ 查询结果：\n{display} {server_id}"}

    # -- 玩家档案 --------------------------------------------------------

    def user_detail(self, role_id: str, server: str) -> dict[str, Any]:
        display, server_id = resolve_server(server)
        if not server_id:
            return {"ok": False, "error": f"未识别服务器: {server}"}
        try:
            data = self.client().user_detail(role_id, server_id)
        except AzurlaneError as exc:
            return {"ok": False, "kind": exc.kind, "error": str(exc)}
        return self.render(format_user_detail(data))

    # -- 建造记录 --------------------------------------------------------

    def build_records(self, role_id: str, server: str, *, count: int = 10) -> dict[str, Any]:
        display, server_id = resolve_server(server)
        if not server_id:
            return {"ok": False, "error": f"未识别服务器: {server}"}
        try:
            result = self.client().build_records(
                role_id,
                server_id,
                want=count,
                page_size=int(self.cfg.get("build_page_size") or 50),
                hard_max=int(self.cfg.get("max_build_records") or 500),
            )
        except AzurlaneError as exc:
            return {"ok": False, "kind": exc.kind, "error": str(exc)}

        records = result["records"]
        if not records:
            return {"ok": True, "text": "📭 未查到记录。", "count": 0}

        lines = format_build_records(
            records,
            nickname=result["nickname"],
            uid=result["uid"],
            server=result["server"],
            total=result["total"],
        )
        payload = self.render("\n".join(lines), total_lines=len(lines))
        payload["count"] = len(records)
        return payload

    # -- 工具 ------------------------------------------------------------

    @tool(
        "azurlane_server",
        "碧蓝航线：按名字或 ID 查服务器。用户问「秋季旅行是几服」「120 服叫什么」时用它。",
        {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "服务器名、名字片段或 server_id"}
            },
            "required": ["name"],
        },
    )
    def tool_server(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return self.lookup_server(str((args or {}).get("name") or ""))

    @tool(
        "azurlane_user",
        "碧蓝航线：查玩家档案（等级、收集率、资源、委托/科研进度、待办副本）。"
        "需要游戏内 UID 与服务器。用户问「帮我查下这个号」时用它。",
        {
            "type": "object",
            "properties": {
                "role_id": {"type": "string", "description": "游戏内 UID"},
                "server": {"type": "string", "description": "服务器名/片段/server_id"},
            },
            "required": ["role_id", "server"],
        },
    )
    def tool_user(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        spec = args or {}
        role_id = str(spec.get("role_id") or "").strip()
        server = str(spec.get("server") or "").strip()
        if not role_id or not server:
            return {"ok": False, "error": "role_id 与 server 都得给"}
        return self.user_detail(role_id, server)

    @tool(
        "azurlane_builds",
        "碧蓝航线：查建造记录（谁被造出来了、什么任务出的）。需要 UID 与服务器，"
        "可指定条数（最多 500）。用户问「最近出了什么船」时用它。",
        {
            "type": "object",
            "properties": {
                "role_id": {"type": "string", "description": "游戏内 UID"},
                "server": {"type": "string", "description": "服务器名/片段/server_id"},
                "count": {"type": "integer", "description": "要几条（缺省 10，上限 500）"},
            },
            "required": ["role_id", "server"],
        },
    )
    def tool_builds(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        spec = args or {}
        role_id = str(spec.get("role_id") or "").strip()
        server = str(spec.get("server") or "").strip()
        if not role_id or not server:
            return {"ok": False, "error": "role_id 与 server 都得给"}
        try:
            count = int(spec.get("count") or 10)
        except (TypeError, ValueError):
            count = 10
        return self.build_records(role_id, server, count=max(1, min(count, 500)))
