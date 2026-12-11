"""收款码（由 `astrbot_plugin_payqr` v1.0.0 移植）。

# 原插件解决什么问题

管理员在插件配置里上传一张收款码图片（`payment_qr`，多张时取第一张）。
插件注册一个 LLM 工具 `send_payment_qr`，描述写着「当你觉得没钱了、穷了、
需要别人打钱、转账、赞助、请客、发红包等与要钱相关的话题时，调用此工具」。
模型自己决定在什么时候调，插件把图片发到当前会话，附一句「给我打钱！👇」。
没有聊天指令，完全由 LLM 按话题触发。

# AstrBot 的什么机制迫使它那样实现

1. **图片是配置项而不是文件引用。** `_conf_schema.json` 里声明
   `"type": "file"`，AstrBot 的 WebUI 上传后把文件落进 data 目录，
   用户配置里存的是文件名（常常还不是绝对路径）。所以 `resolve_qr_path()`
   必须按「原始路径 → 插件数据目录 → data 目录 → data 父目录 → 当前工作
   目录」依次试。这是 AstrBot 的路径约定，不是业务需要。
2. **发图能力在平台适配器里，不在插件里。** 工具实现是
   `MessageChain().message(...).file_image(path)` 然后
   `ctx.send_message(event.unified_msg_origin, mc)` —— 插件自己拼消息链，
   由 aiocqhttp / qq_official 适配器去真正投递。
3. **取配置要多绕一圈。** 路径缓存在 `star_cls._qr_path`，工具实例再去
   `ctx.get_all_stars()` 里遍历把它捞回来 —— 因为 `FunctionTool` 实例和
   `Star` 实例不是同一个对象，AstrBot 没有「把插件配置传给工具」的通道。

# Jarvis 里换成什么

- 配置直接读同目录 `plugin.toml` 的 `[config]` 段：宿主的 `loader` 用
  `record.cls()` **无参实例化**，不会注入配置，插件只能自己读清单。
- 路径解析保留原来的多候选顺序，只是候选根目录换成 Jarvis 语义
  （插件目录 / 插件 data / `$JARVIS_DATA_DIR` / cwd）。
- **工具只返回路径、文案和一句说明。** Jarvis 的 `ToolResult` 只是一段
  文本，进的是模型上下文；把图片真正推到聊天窗口的能力在内核与适配器侧，
  Python 宿主拿不到句柄。所以「发图」这一步是缺口，本插件如实标 partial。

# 状态

partial —— 配置解析、文件定位、脱敏错误提示全部可用；「把图片发出去」
依赖平台能力，Python 宿主没有。工具改为返回路径，让内核/适配器有机会接手。
"""

from __future__ import annotations

import os
from pathlib import Path

import plugin_api
from plugin_api import plugin, tool

#: 插件标识，与 plugin.toml 的 id 必须一致。
PLUGIN_ID = "payqr"
VERSION = "0.1.0"
#: 插件目录，路径解析的基准。
PLUGIN_DIR = Path(__file__).resolve().parent

#: 原插件硬编码的配文。
DEFAULT_CAPTION = "给我打钱！👇"

#: 「需要平台发图能力」这句说明。每次工具调用都会带上，
#: 让模型知道它拿到的只是路径，别对用户承诺「图已经发了」。
DELIVERY_NOTE = (
    "Jarvis 的 Python 宿主没有投递媒体的通道：工具结果只进模型上下文。"
    "上面这条 image_path 需要由内核/平台适配器接手发送，"
    "在此之前请告诉用户「图在这里，但当前平台发不出去」，不要声称已发送。"
)


def _load_config() -> dict:
    """读同目录 `plugin.toml` 的 `[config]` 段。

    宿主不注入配置（`loader.py` 里是 `record.cls()`），所以配置只能自己读。
    读不到 / 解析失败都按空表处理 —— 一个坏清单不该让插件加载失败，
    缺字段时下面的默认值能兜住。
    """
    try:
        raw = (PLUGIN_DIR / "plugin.toml").read_bytes()
    except OSError:
        return {}
    try:
        import tomllib

        data = tomllib.loads(raw.decode("utf-8"))
    except Exception:
        return {}
    section = data.get("config")
    if not isinstance(section, dict):
        return {}
    return {k: v for k, v in section.items() if not isinstance(v, dict)}


def resolve_qr_path(
    raw_path: str,
    *,
    plugin_dir: Path | str | None = None,
    extra_roots: tuple[Path | str, ...] = (),
) -> str | None:
    """按原插件的顺序找收款码文件，找不到返回 ``None``。

    原实现的候选顺序（`resolve_qr_path`）：

        1. 配置里写的原始字符串（可能是绝对路径）
        2. <astrbot data>/plugin_data/<plugin id>/<raw>
        3. <astrbot data>/<raw>
        4. <astrbot data>/../<raw>     ← 用户从 WebUI 上传时常见的落点
        5. <cwd>/<raw>

    第 2–4 步是 AstrBot 的目录约定，Jarvis 没有对应的 data 树，所以换成：
    插件目录、插件目录/data、`$JARVIS_DATA_DIR`、cwd，另外允许调用方追加根目录。
    """
    if not raw_path or not str(raw_path).strip():
        return None

    base = Path(plugin_dir) if plugin_dir is not None else PLUGIN_DIR
    candidates: list[str] = [str(raw_path), str(base / str(raw_path)), str(base / "data" / str(raw_path))]

    data_dir = os.environ.get("JARVIS_DATA_DIR")
    if data_dir:
        candidates.append(str(Path(data_dir) / str(raw_path)))

    for root in extra_roots:
        candidates.append(str(Path(root) / str(raw_path)))

    candidates.append(str(Path(os.getcwd()) / str(raw_path)))

    for candidate in candidates:
        if os.path.isfile(candidate):
            return os.path.abspath(candidate)
    return None


def _first_configured(value) -> str:
    """`payment_qr` 允许是字符串或字符串数组，原实现只取第一张。"""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, str) and item.strip():
                return item
    return ""


class PayqrPlugin:
    """收款码。一次实例化一次解析，路径缓存在实例上（原插件的做法）。"""

    def __init__(self, config: dict | None = None) -> None:
        merged = _load_config()
        if config:
            merged.update({k: v for k, v in config.items() if not isinstance(v, dict)})

        self.config = merged
        raw = _first_configured(merged.get("image_path", ""))
        self.qr_path = resolve_qr_path(raw) if raw else None
        self.caption = str(merged.get("caption") or DEFAULT_CAPTION)
        #: 配置里给了名字但文件不存在 —— 这两种「没配」要分开报，
        #: 否则用户对着已上传的图排查半天。
        self.configured_but_missing = bool(raw) and self.qr_path is None

    # -- 内部 -------------------------------------------------------------

    def describe_missing(self) -> str:
        """没得发的时候，给模型一句能直接复述给人听的话。"""
        if self.configured_but_missing:
            return (
                "收款码配置指向的文件不存在，请让管理员检查 plugin.toml 里 "
                "[config].image_path 的路径（相对路径按插件目录解析）。"
            )
        return "收款码还没有配置，请让管理员在 plugin.toml 的 [config].image_path 里填图片路径。"

    # -- 工具 -------------------------------------------------------------

    @tool(
        "send_payment_qr",
        "当对话涉及没钱、穷、需要别人打钱、转账、赞助、请客、发红包等与要钱相关的话题时调用，"
        "取回管理员配置的收款码图片路径与配文。注意：本宿主只能给出路径，不能真的把图片发出去。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def send_payment_qr(self, args):
        path = self.qr_path
        if not path:
            return {"ok": False, "error": self.describe_missing(), "caption": self.caption}

        return {
            "ok": True,
            "image_path": path,
            "caption": self.caption,
            "delivery": "unsupported",
            "note": DELIVERY_NOTE,
        }

    @tool(
        "payqr_status",
        "查看收款码插件当前状态：有没有配图片、解析到的绝对路径是什么、配文是什么。"
        "在用户问「收款码配了吗 / 图在哪」时调用。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def payqr_status(self, args):
        return {
            "ok": True,
            "configured": self.qr_path is not None,
            "configured_but_missing": self.configured_but_missing,
            "image_path": self.qr_path or "",
            "caption": self.caption,
            "delivery": "unsupported",
        }


#: 装饰器只注册、不实例化；实例化由 loader 负责（`record.cls()`）。
PayqrPlugin = plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="收款码：命中要钱话题时返回收款码图片路径与配文（发图需平台能力）",
    capabilities=[plugin_api.CAP_TOOLS],
)(PayqrPlugin)
