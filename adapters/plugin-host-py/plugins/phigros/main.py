"""Phigros 音游数据查询（由 `astrbot_plugin_phigros` v2.x 移植）。

# 原插件解决什么问题

群里问「@某人 RKS 多少」「Best30 发一下」「搜一下 Spasmodic」，机器人去
Phigros Query 开放平台拉数据，渲染成图发回来。六件事：

1. **账号绑定** —— 存 `sessionToken`（TapTap 扫码或手填）；
2. **存档查询** —— `/save` 拿昵称/RKS/课题模式段位/全部成绩；
3. **Best30 / BestN** —— 从 `rks.b30Charts` + `game_record` 拼 30 条，渲染成图；
4. **RKS 历史** —— `/rks/history` 拉时间序列，画折线；
5. **排行榜 / 名次区间 / 搜歌 / 新曲速递** —— 四个只读接口；
6. **单曲成绩图** —— `/image/song`，曲名有歧义时返回候选列表。

# AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 |
| --- | --- |
| 插件是 `Star` 子类，命令靠 `@filter.command` | 16 个命令各一个 handler，参数从消息文本里切 |
| 有 `AstrBotConfig` 与 WebUI 面板 | 11 个配置项走 `_conf_schema.json` |
| `event.get_platform_name()` + `get_sender_id()` | 绑定键是 `"<platform>:<user_id>"` |
| 依赖 Pillow / playwright / svglib | 220KB 的渲染器（`renderer` + `design_system` + `phi_style_renderer` + `svg_converter`） |
| 有后台任务与定时器 | `illustration_updater` 每 7 天同步曲绘 |

# Jarvis 里换成什么

| 原实现 | 这里 | 说明 |
| --- | --- | --- |
| aiohttp + 令牌桶 + `@retry` + HybridCache | `phi_api.PhigrosClient`（urllib + 单调时钟限流 + 窄化重试） | 零依赖 |
| `_extract_b30_data`（140 行，三种存档形状） | `phi_player.extract_save`（**一种入口，三种形状，报 shape**） | 纯函数，可离线测 |
| 220KB 图片渲染 | `phi_format.py`（文本，字段与原图一一对齐） | 见 README 第三层 |
| `user_data_manager`（base64「加密」+ 每次写都备份） | `phi_bindings.BindingStore`（原子写 + 单 `.bak`，默认不落盘） | 见 README 第五节 |
| `tap tap_login`（19KB 扫码登录） | **不搬** | 要浏览器流程 + 二维码渲染 |
| `illustration_updater`（24KB，GitHub 同步曲绘） | **不搬** | 曲绘是给渲染器用的；文本输出不需要 |
| 16 个命令 | 12 个工具 | 命令 → 工具，参数从 dict 读 |

# 状态

**complete**（查询逻辑 + 数据模型 + 格式化 + 绑定存储 + 排行榜/搜歌/新曲速递）
**partial**（图片渲染、扫码登录、曲绘同步 —— 见 README 三层表）

也就是说：存档 / RKS 历史 / 排行榜 / 名次区间 / 搜歌 / 单曲详情 / 新曲速递
**七条链路全部可用**，输出是文本；`/image/bn` 与 `/image/song` 两个服务端渲染
接口也能调，但拿到的是 **SVG/PNG 的原始字节流**，本插件把它交给平台侧的
`message.send_image`（需要宿主支持；缺动作时如实报）。
"""

from __future__ import annotations

import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

import plugin_api  # noqa: E402
import platform_api  # noqa: E402
from plugin_api import plugin, tool  # noqa: E402

import phi_api  # noqa: E402
import phi_bindings  # noqa: E402
import phi_format  # noqa: E402
import phi_player  # noqa: E402
import phi_songdata  # noqa: E402

PLUGIN_ID = "phigros"
VERSION = "2.0.0"
PLUGIN_DIR = _PLUGIN_DIR

#: 这个插件要用的平台动作
REQUIRED_ACTIONS: tuple[str, ...] = ("message.send_text", "message.send_image")
#: 明确缺的动作（**不在** ``platform_api.CATALOG`` 里）。
#:
#: ``message.send_file`` 已由宿主补上（收 URL / 本地路径 / 原始字节），
#: 所以它从这张表移走 —— 现在没有任何「声明了但目录里没有」的动作。
MISSING_ACTIONS: tuple[str, ...] = ()

#: 配置缺省值（与原 `_conf_schema.json` 对齐）
DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "base_url": phi_api.DEFAULT_BASE_URL,
    "api_token": "",
    "timeout": 30.0,
    "default_taptap_version": "cn",
    "default_search_limit": 5,
    "default_history_limit": 10,
    "max_requests": 60,
    "window_seconds": 60.0,
    # 原插件 `enable_renderer`：这里表示「调服务端图片接口」
    "enable_server_render": True,
    # 绑定是否落盘。原插件总是落盘；这里默认不落（见 bindings 模块文档）
    "persist_bindings": False,
    "data_dir": "",
    # 原插件 `renderer_mode`（auto/phi_style/playwright/html2pil/pillow）——
    # 图片渲染没搬，但这个字段保留为「记录用户原来的选择」，进 metrics。
    "renderer_mode": "auto",
}


def _coerce(template: Any, raw: Any) -> Any:
    """按缺省值的类型强转。配置错了不该炸插件。"""
    if isinstance(template, bool):
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, (int, float)):
            return bool(raw)
        if isinstance(raw, str):
            return raw.strip().lower() in {"1", "true", "yes", "on"}
        return template
    if isinstance(template, int) and not isinstance(template, bool):
        try:
            return int(str(raw).strip())
        except (TypeError, ValueError):
            return template
    if isinstance(template, float):
        try:
            return float(str(raw).strip())
        except (TypeError, ValueError):
            return template
    if isinstance(template, str):
        return "" if raw is None else str(raw)
    return raw if raw is not None else template


def load_config(table: Mapping[str, Any] | None) -> dict[str, Any]:
    """``plugin.toml`` 的 ``[config]`` → 配置字典（按 ``DEFAULTS`` 强转）。"""
    source = dict(table or {})
    config: dict[str, Any] = {}
    for key, template in DEFAULTS.items():
        config[key] = _coerce(template, source.get(key, template))
    return config


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _has(args: Mapping[str, Any], key: str) -> bool:
    """参数里是否**真的**给了这个键（``None`` / 空串算没给）。"""
    if key not in args:
        return False
    value = args[key]
    return not (value is None or (isinstance(value, str) and not value.strip()))


def int_arg(args: Mapping[str, Any], key: str, default: int) -> int:
    """从工具参数里取整数。

    **不能用 ``int(args.get(key) or default)``** —— 那会把合法的 ``0`` 当成「没给」
    而静默变成默认值，于是「``count: 0``」被当成「``count: 3``」，参数校验永远
    看不到 0，"范围应为 1-20" 这条提示永远不会触发。这里只把 ``None`` / 空串 /
    非数字当成缺省。

    非数字（``"abc"``）抛 ``ValueError``，由调用方转 ``bad_args``。
    """
    raw = args.get(key)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    if isinstance(raw, bool):
        raise ValueError(f"{key} 不接受布尔值")
    text = str(raw).strip()
    try:
        return int(float(text))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} 必须是整数，收到 {raw!r}") from exc


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="Phigros 音游数据查询：存档 / RKS 历史 / Best30 / 排行榜 / 搜歌 / 新曲速递",
    capabilities=("tools",),
)
class PhigrosPlugin:
    """Phigros 查询插件。

    **没有钩子**：原插件全是显式命令（`/phi_*`），没有「每条消息都跑一遍」的逻辑。
    Jarvis 的工具面正好对应。
    """

    def __init__(
        self,
        config: Mapping[str, Any] | None = None,
        *,
        client: phi_api.PhigrosClient | None = None,
        store: phi_bindings.BindingStore | None = None,
    ) -> None:
        self.config = load_config(config)
        self.client = client or phi_api.PhigrosClient(
            base_url=self.config["base_url"],
            api_token=self.config["api_token"],
            timeout=self.config["timeout"],
            max_requests=self.config["max_requests"],
            window_seconds=self.config["window_seconds"],
        )
        if store is not None:
            self.store = store
        elif self.config["persist_bindings"]:
            base = Path(self.config["data_dir"]) if self.config["data_dir"] else PLUGIN_DIR / phi_bindings.DATA_DIR_NAME
            self.store = phi_bindings.BindingStore(base / phi_bindings.DATA_FILE)
        else:
            self.store = phi_bindings.BindingStore(None)
        #: 最近一次错误（`phi_metrics` 用）
        self.last_error = ""
        #: 曲目静态数据的加载时间（诊断）
        self.loaded_at = _now()

    # -- 内部 ------------------------------------------------------------

    def _bind_of(self, args: Mapping[str, Any]) -> tuple[phi_bindings.Binding | None, dict[str, Any] | None]:
        """从参数里取绑定。给 ``session_token`` 就优先用它。"""
        token = str(args.get("session_token") or "").strip()
        version = str(args.get("taptap_version") or self.config["default_taptap_version"])
        if token:
            return phi_bindings.Binding(session_token=token, taptap_version=version), None
        platform = str(args.get("platform") or "")
        user_id = str(args.get("user_id") or "")
        if not platform or not user_id:
            return None, {
                "ok": False,
                "error_kind": "no_binding",
                "message": "没给 session_token，也没有 platform + user_id 可查绑定",
                "hint": "用 phi_bind 绑定，或直接传 session_token",
            }
        found = self.store.get(platform, user_id)
        if found is None:
            return None, {
                "ok": False,
                "error_kind": "not_bound",
                "message": f"{platform}:{user_id} 还没绑定 Phigros 账号",
                "hint": "用 phi_bind 绑定 sessionToken",
            }
        return found, None

    def _fail(self, exc: Exception) -> dict[str, Any]:
        """API 异常 → 结构化错误。**不吞**，也不抛到工具层。"""
        self.last_error = f"{type(exc).__name__}: {exc}"
        kind = "api_error"
        if isinstance(exc, phi_api.ValidationError):
            kind = "bad_args"
        elif isinstance(exc, phi_api.RateLimitError):
            kind = "rate_limited"
        elif isinstance(exc, phi_api.NetworkError):
            kind = "network_error"
        elif isinstance(exc, phi_api.ApiStatusError):
            kind = "status_error"
        elif isinstance(exc, phi_api.DecodeError):
            kind = "decode_error"
        elif isinstance(exc, phi_api.PhigrosApiError):
            kind = "api_error"
        else:
            # 非 API 层异常（比如 IndexError / TypeError）也要有分类 ——
            # 否则调用方只能看到 ``api_error``，无法区分「上游挂了」与「我的 bug」
            kind = "internal_error"
        payload: dict[str, Any] = {
            "ok": False,
            "error_kind": kind,
            "message": str(exc),
            "error_type": type(exc).__name__,
        }
        status = getattr(exc, "status", None)
        if status is not None:
            payload["status"] = status
        endpoint = getattr(exc, "endpoint", "")
        if endpoint:
            payload["endpoint"] = endpoint
        if isinstance(exc, phi_api.ValidationError):
            payload["field"] = exc.field_name
        return payload

    def _load_view(self, binding: phi_bindings.Binding) -> tuple[phi_player.PlayerView | None, dict[str, Any] | None]:
        try:
            payload = self.client.get_save(
                binding.session_token,
                taptap_version=binding.taptap_version,
                calculate_rks=True,
            )
        except Exception as exc:  # noqa: BLE001 - 统一转结构化
            return None, self._fail(exc)
        view = phi_player.extract_save(payload)
        if not view.nickname and not view.player_id and not view.records:
            return None, {
                "ok": False,
                "error_kind": "empty_save",
                "message": "存档里既没有玩家信息也没有成绩（sessionToken 可能失效）",
                "shape": view.shape,
            }
        return view, None

    # -- 工具：绑定 ------------------------------------------------------

    @tool(
        "phi_bind",
        "绑定 Phigros 账号（保存 TapTap sessionToken）。绑定后其他 phi_* 工具可以只给 platform + user_id。",
        {
            "type": "object",
            "properties": {
                "platform": {"type": "string", "description": "平台名，如 qq"},
                "user_id": {"type": "string", "description": "该平台的用户 id"},
                "session_token": {"type": "string", "description": "TapTap 的 sessionToken"},
                "taptap_version": {"type": "string", "enum": ["cn", "global"]},
            },
            "required": ["platform", "user_id", "session_token"],
        },
    )
    async def phi_bind(self, args: Mapping[str, Any]) -> dict[str, Any]:
        try:
            binding = self.store.bind(
                str(args.get("platform") or ""),
                str(args.get("user_id") or ""),
                str(args.get("session_token") or ""),
                taptap_version=str(args.get("taptap_version") or self.config["default_taptap_version"]),
                bind_time=_now(),
            )
        except ValueError as exc:
            return {"ok": False, "error_kind": "bad_args", "message": str(exc)}
        except phi_bindings.StoreError as exc:
            return {"ok": False, "error_kind": "store_error", "message": str(exc)}
        return {
            "ok": True,
            "message": f"已绑定（版本 {binding.taptap_version}）",
            "persist": self.store.path is not None,
            "taptap_version": binding.taptap_version,
        }

    @tool(
        "phi_unbind",
        "解绑 Phigros 账号。",
        {
            "type": "object",
            "properties": {
                "platform": {"type": "string"},
                "user_id": {"type": "string"},
            },
            "required": ["platform", "user_id"],
        },
    )
    async def phi_unbind(self, args: Mapping[str, Any]) -> dict[str, Any]:
        removed = self.store.unbind(str(args.get("platform") or ""), str(args.get("user_id") or ""))
        return {
            "ok": removed,
            "message": "已解绑" if removed else "本来就没绑定",
        }

    # -- 工具：存档与成绩 ------------------------------------------------

    @tool(
        "phi_save",
        "查 Phigros 存档：昵称、RKS、课题模式段位、记录数、b30 平均。",
        {
            "type": "object",
            "properties": {
                "session_token": {"type": "string", "description": "TapTap sessionToken（可省略，改用绑定）"},
                "platform": {"type": "string"},
                "user_id": {"type": "string"},
                "taptap_version": {"type": "string", "enum": ["cn", "global"]},
            },
        },
    )
    async def phi_save(self, args: Mapping[str, Any]) -> dict[str, Any]:
        binding, error = self._bind_of(args)
        if error is not None:
            return error
        assert binding is not None
        view, error = self._load_view(binding)
        if error is not None:
            return error
        assert view is not None
        return {
            "ok": True,
            "player": view.to_dict(include_records=False),
            "text": phi_format.format_player_header(view),
        }

    @tool(
        "phi_b30",
        "查 Best30：按 rks 降序的 30 条成绩，含曲名/难度/定数/score/acc/评级/FC。",
        {
            "type": "object",
            "properties": {
                "session_token": {"type": "string"},
                "platform": {"type": "string"},
                "user_id": {"type": "string"},
                "taptap_version": {"type": "string", "enum": ["cn", "global"]},
                "limit": {"type": "integer", "description": "取前几条，默认 30"},
            },
        },
    )
    async def phi_b30(self, args: Mapping[str, Any]) -> dict[str, Any]:
        # 参数校验放在取数**之前** —— 参数错了没必要花一次 API 配额
        try:
            limit = int_arg(args, "limit", 30)
        except ValueError as exc:
            return {"ok": False, "error_kind": "bad_args", "message": str(exc)}
        if not 1 <= limit <= 30:
            return {"ok": False, "error_kind": "bad_args", "message": "limit 范围应为 1-30"}
        binding, error = self._bind_of(args)
        if error is not None:
            return error
        assert binding is not None
        view, error = self._load_view(binding)
        if error is not None:
            return error
        assert view is not None
        return {
            "ok": True,
            "player": view.to_dict(include_records=False),
            "b30": [item.to_dict() for item in view.b30[:limit]],
            "text": phi_format.format_b30(view, limit=limit),
        }

    @tool(
        "phi_rks_history",
        "查 RKS 历史变化（时间序列 + 火花线趋势 + 逐条涨跌）。",
        {
            "type": "object",
            "properties": {
                "session_token": {"type": "string"},
                "platform": {"type": "string"},
                "user_id": {"type": "string"},
                "limit": {"type": "integer", "description": "取几条，1-100，默认 10"},
            },
        },
    )
    async def phi_rks_history(self, args: Mapping[str, Any]) -> dict[str, Any]:
        binding, error = self._bind_of(args)
        if error is not None:
            return error
        assert binding is not None
        try:
            limit = int_arg(args, "limit", int(self.config["default_history_limit"]))
        except ValueError as exc:
            return {"ok": False, "error_kind": "bad_args", "message": str(exc)}
        try:
            data = self.client.get_rks_history(binding.session_token, limit=limit, offset=0)
        except Exception as exc:  # noqa: BLE001
            return self._fail(exc)
        return {
            "ok": True,
            "total": data.get("total") or 0,
            "current_rks": data.get("currentRks") or 0,
            "peak_rks": data.get("peakRks") or 0,
            "items": data.get("items") or [],
            "text": phi_format.format_rks_history(data, limit=limit),
        }

    @tool(
        "phi_song",
        "查单曲：曲师/画师/四个难度的定数与谱师；给了账号时附带自己的成绩。",
        {
            "type": "object",
            "properties": {
                "song": {"type": "string", "description": "曲名或完整 id（如 Spasmodic）"},
                "session_token": {"type": "string"},
                "platform": {"type": "string"},
                "user_id": {"type": "string"},
            },
            "required": ["song"],
        },
    )
    async def phi_song(self, args: Mapping[str, Any]) -> dict[str, Any]:
        raw = str(args.get("song") or "").strip()
        if not raw:
            return {"ok": False, "error_kind": "bad_args", "message": "song 不能为空"}
        song_id = phi_songdata.resolve_id(raw)
        if not song_id:
            matches = phi_songdata.search_songs(raw, limit=5)
            if not matches:
                return {
                    "ok": False,
                    "error_kind": "song_not_found",
                    "message": f"本地定数表里没有 {raw!r}",
                }
            return {
                "ok": False,
                "error_kind": "ambiguous",
                "message": f"{raw!r} 不是唯一 id，可能是下面这些；用完整 id 再查",
                "candidates": [{"id": row["id"], "name": row["song"]} for row in matches],
            }

        record: phi_player.ChartRecord | None = None
        binding, _error = self._bind_of(args)
        if binding is not None:
            view, load_error = self._load_view(binding)
            if load_error is None and view is not None:
                wanted = song_id.split(".")[0]
                for item in view.records:
                    if item.song_name == wanted or item.song_id == song_id:
                        record = item
                        break

        return {
            "ok": True,
            "song": phi_songdata.song_payload(song_id),
            "record": record.to_dict() if record else None,
            "text": phi_format.format_song(song_id, record),
        }

    # -- 工具：榜单与检索 ------------------------------------------------

    @tool(
        "phi_search",
        "搜 Phigros 曲目（按曲名/曲师/画师匹配，返回定数与 ID）。",
        {
            "type": "object",
            "properties": {
                "keyword": {"type": "string"},
                "limit": {"type": "integer", "description": "返回几条，默认 5"},
            },
            "required": ["keyword"],
        },
    )
    async def phi_search(self, args: Mapping[str, Any]) -> dict[str, Any]:
        keyword = str(args.get("keyword") or "").strip()
        if not keyword:
            return {"ok": False, "error_kind": "bad_args", "message": "keyword 不能为空"}
        try:
            limit = int_arg(args, "limit", int(self.config["default_search_limit"]))
        except ValueError as exc:
            return {"ok": False, "error_kind": "bad_args", "message": str(exc)}
        if not 1 <= limit <= 50:
            return {"ok": False, "error_kind": "bad_args", "message": "limit 范围应为 1-50"}
        rows = phi_songdata.search_songs(keyword, limit=limit)
        return {
            "ok": True,
            "total": len(rows),
            "items": rows,
            "text": phi_format.format_search_results(keyword, rows),
        }

    @tool(
        "phi_leaderboard",
        "RKS 排行榜 Top（服务端接口）。",
        {"type": "object", "properties": {"limit": {"type": "integer", "description": "显示几条，默认 15"}}},
    )
    async def phi_leaderboard(self, args: Mapping[str, Any]) -> dict[str, Any]:
        try:
            limit = int_arg(args, "limit", 15)
        except ValueError as exc:
            return {"ok": False, "error_kind": "bad_args", "message": str(exc)}
        try:
            data = self.client.get_leaderboard()
        except Exception as exc:  # noqa: BLE001
            return self._fail(exc)
        return {
            "ok": True,
            "count": len(data.get("items") or []),
            "items": data.get("items") or [],
            "text": phi_format.format_leaderboard(data, limit=limit),
        }

    @tool(
        "phi_rank",
        "按名次区间查玩家（如 1-10，或从第 100 名起取 10 个）。",
        {
            "type": "object",
            "properties": {
                "start": {"type": "integer", "description": "起始名次，默认 1"},
                "end": {"type": "integer", "description": "结束名次（含）"},
                "count": {"type": "integer", "description": "不给 end 时取几个，默认 10"},
            },
        },
    )
    async def phi_rank(self, args: Mapping[str, Any]) -> dict[str, Any]:
        try:
            start = int_arg(args, "start", 1)
            end = int_arg(args, "end", 0) if _has(args, "end") else None
            count = int_arg(args, "count", 10) if _has(args, "count") else None
        except ValueError as exc:
            return {"ok": False, "error_kind": "bad_args", "message": str(exc)}
        try:
            data = self.client.get_by_rank(start=start, end=end, count=count)
        except Exception as exc:  # noqa: BLE001
            return self._fail(exc)
        # 原实现把 start/end 加回响应，供渲染器显示区间
        data = dict(data)
        data["start"] = start
        data["end"] = end if end is not None else start + (count or 10) - 1
        return {
            "ok": True,
            "start": data["start"],
            "end": data["end"],
            "items": data.get("items") or [],
            "text": phi_format.format_rank_range(data),
        }

    @tool(
        "phi_updates",
        "新曲速递：版本号、更新日期、更新内容。",
        {"type": "object", "properties": {"count": {"type": "integer", "description": "显示几个版本，默认 3"}}},
    )
    async def phi_updates(self, args: Mapping[str, Any]) -> dict[str, Any]:
        # 参数校验在取数之前 —— 参数错了不该花 API 配额
        try:
            count = int_arg(args, "count", 3)
        except ValueError as exc:
            return {"ok": False, "error_kind": "bad_args", "message": str(exc)}
        if not 1 <= count <= 20:
            return {"ok": False, "error_kind": "bad_args", "message": "count 范围应为 1-20"}
        try:
            rows = self.client.song_updates()
        except Exception as exc:  # noqa: BLE001
            return self._fail(exc)
        return {
            "ok": True,
            "count": len(rows),
            "items": rows[:count],
            "text": phi_format.format_updates(rows, count=count),
        }

    # -- 工具：服务端图片 ------------------------------------------------

    @tool(
        "phi_bn_image",
        "让服务端渲染 BestN 成绩图（SVG/PNG 原始字节）。需要宿主支持 message.send_image。",
        {
            "type": "object",
            "properties": {
                "session_token": {"type": "string"},
                "platform": {"type": "string"},
                "user_id": {"type": "string"},
                "n": {"type": "integer", "description": "1-50，默认 30"},
                "theme": {"type": "string", "enum": ["black", "white"]},
                "format": {"type": "string", "enum": ["svg", "png"]},
                "chat_id": {"type": "string", "description": "给了就尝试发图"},
            },
        },
    )
    async def phi_bn_image(self, args: Mapping[str, Any]) -> dict[str, Any]:
        if not self.config["enable_server_render"]:
            return {
                "ok": False,
                "error_kind": "render_disabled",
                "message": "配置里 enable_server_render = false",
            }
        binding, error = self._bind_of(args)
        if error is not None:
            return error
        assert binding is not None
        try:
            n = int_arg(args, "n", 30)
        except ValueError as exc:
            return {"ok": False, "error_kind": "bad_args", "message": str(exc)}
        theme = str(args.get("theme") or "black")
        image_format = str(args.get("format") or "svg")
        try:
            raw = self.client.get_bestn_image(
                binding.session_token,
                taptap_version=binding.taptap_version,
                n=n,
                theme=theme,
                image_format=image_format,
            )
        except Exception as exc:  # noqa: BLE001
            return self._fail(exc)
        result: dict[str, Any] = {
            "ok": True,
            "n": n,
            "theme": theme,
            "format": image_format,
            "size": len(raw),
        }
        chat_id = str(args.get("chat_id") or "")
        if chat_id:
            sent, missing = await self._try_send_image(chat_id, raw, image_format)
            result["sent"] = sent
            result["missing"] = missing
        else:
            result["hint"] = "给了 chat_id 才会尝试发送；否则只返回原始数据（不进对话）"
            result["preview"] = raw[:160]
        return result

    @tool(
        "phi_song_image",
        "让服务端渲染单曲成绩图；曲名有歧义时返回候选列表。",
        {
            "type": "object",
            "properties": {
                "song": {"type": "string"},
                "session_token": {"type": "string"},
                "platform": {"type": "string"},
                "user_id": {"type": "string"},
                "format": {"type": "string", "enum": ["svg", "png"]},
                "chat_id": {"type": "string"},
            },
            "required": ["song"],
        },
    )
    async def phi_song_image(self, args: Mapping[str, Any]) -> dict[str, Any]:
        if not self.config["enable_server_render"]:
            return {
                "ok": False,
                "error_kind": "render_disabled",
                "message": "配置里 enable_server_render = false",
            }
        binding, error = self._bind_of(args)
        if error is not None:
            return error
        assert binding is not None
        song = str(args.get("song") or "").strip()
        image_format = str(args.get("format") or "svg")
        try:
            raw = self.client.get_song_image(
                binding.session_token,
                song,
                taptap_version=binding.taptap_version,
                image_format=image_format,
            )
        except Exception as exc:  # noqa: BLE001
            return self._fail(exc)

        parsed = phi_api.parse_song_image_response(raw)
        if parsed["kind"] == "candidates":
            return {
                "ok": False,
                "error_kind": "ambiguous",
                "message": "曲名有歧义，需要准确 ID",
                "candidates": parsed["candidates"],
                "text": phi_format.format_candidates(parsed["candidates"]),
            }
        result: dict[str, Any] = {
            "ok": True,
            "format": image_format,
            "size": len(raw),
            "kind": parsed["kind"],
        }
        chat_id = str(args.get("chat_id") or "")
        if chat_id:
            sent, missing = await self._try_send_image(chat_id, raw, image_format)
            result["sent"] = sent
            result["missing"] = missing
        else:
            result["hint"] = "给了 chat_id 才会尝试发送"
            result["preview"] = raw[:160]
        return result

    # -- 发送辅助 --------------------------------------------------------

    async def _try_send_image(
        self, chat_id: str, raw: str, image_format: str
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """尝试发图。

        服务端给的是 **SVG/PNG 原始内容**，不是 URL 也不是本地路径。
        ``message.send_image`` 的契约现在是「http(s) URL、本地文件路径**或原始
        字节**」—— 所以这里按字节发。

        两种情况分开报（这是必要的，见 README 第六节）：

        - 宿主没这个动作 → ``platform_capability_missing``（带动作名）；
        - 宿主有动作但**调不通**（`PlatformCapabilityMissing` 在 call 时抛出）
          → 同样归到 ``platform_capability_missing``，附上服务端的格式与大小，
          让人知道「不是数据的问题」。
        """
        sent: list[dict[str, Any]] = []
        missing: list[dict[str, Any]] = []
        declared = platform_api.spec("message.send_image")
        payload_bytes = raw.encode("utf-8")

        if not platform_api.supports("message.send_image"):
            exc = platform_api.PlatformCapabilityMissing(
                "message.send_image",
                params=declared.params,
                plugin_id=PLUGIN_ID,
                detail=(
                    f"服务端返回的是 {image_format} 原始内容（{len(raw)} 字符），"
                    "需要宿主支持原始字节或 data URI"
                ),
            )
            item = exc.to_dict()
            item["format"] = image_format
            item["size"] = len(raw)
            missing.append(item)
            return sent, missing

        try:
            await platform_api.call(
                "message.send_image",
                plugin_id=PLUGIN_ID,
                chat_id=chat_id,
                image=payload_bytes,
            )
        except platform_api.PlatformCapabilityMissing as exc:
            item = exc.to_dict()
            item["format"] = image_format
            item["size"] = len(raw)
            item["error"] = "platform_capability_missing"
            missing.append(item)
            return sent, missing

        sent.append({"action": "message.send_image", "format": image_format, "bytes": len(payload_bytes)})
        return sent, missing

    # -- 工具：指标 ------------------------------------------------------

    @tool(
        "phi_metrics",
        "插件运行状态：API 调用数/失败数/平均耗时、绑定数、曲目库规模、缺哪些动作。",
        {"type": "object", "properties": {}},
    )
    async def phi_metrics(self, args: Mapping[str, Any]) -> dict[str, Any]:
        payload = {
            "ok": True,
            "version": VERSION,
            "api": self.client.stats.as_dict(),
            "rate_limit": {
                "used": self.client.limiter.used,
                "remaining": self.client.limiter.remaining(),
                "max_requests": self.client.limiter.max_requests,
                "window_seconds": self.client.limiter.window_seconds,
            },
            "bindings": self.store.stats(),
            "songs": {"total": len(phi_songdata.INFO), "difficulties": list(phi_songdata.DIFFICULTIES)},
            "last_error": self.last_error,
            "actions": {
                "available": [a for a in REQUIRED_ACTIONS if platform_api.supports(a)],
                "missing": platform_api.missing_actions(REQUIRED_ACTIONS),
                "not_in_catalog": list(MISSING_ACTIONS),
            },
            "config": {
                "base_url": self.config["base_url"],
                "timeout": self.config["timeout"],
                "default_taptap_version": self.config["default_taptap_version"],
                "enable_server_render": self.config["enable_server_render"],
                "persist_bindings": self.config["persist_bindings"],
                "renderer_mode": self.config["renderer_mode"],
            },
            "endpoints": dict(phi_api.API_PATHS),
        }
        payload["text"] = phi_format.format_metrics(
            payload["api"],
            extra={
                "绑定数": payload["bindings"]["bound"],
                "曲目库": f"{payload['songs']['total']} 首",
                "限流余量": f"{payload['rate_limit']['remaining']}/{payload['rate_limit']['max_requests']}",
            },
        )
        return payload


__all__ = [
    "DEFAULTS",
    "MISSING_ACTIONS",
    "PLUGIN_ID",
    "PhigrosPlugin",
    "REQUIRED_ACTIONS",
    "VERSION",
    "load_config",
]
