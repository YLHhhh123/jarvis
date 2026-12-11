"""群相册上传（由 `astrbot_plugin_group_album` v1.0.0 移植）。

# 原插件解决什么问题

把图片存进 QQ 群相册。两个指令：

    /上传相册 [相册名]   把本条消息里、或引用消息里的图片上传到群相册
    /相册列表            列出这个群有哪些相册

图片收集有三个来源：当前消息链里的 `Image` 段、`Reply` 段指向的原消息
（`call_action("get_msg")` 拿回来再解）、以及 AstrBot 内置的
`extract_quoted_message_images()`（能穿透合并转发聊天记录）。

# AstrBot 的什么机制迫使它那样实现

1. **相册能力根本不在 AstrBot 里，在 NapCat 的扩展 API 里。**
   `get_qun_album_list` 与 `upload_image_to_qun_album` 是 NapCat 往
   OneBot v11 上加的非标准 action。AstrBot 只是把它转发下去
   （`event.bot.call_action(...)`）。换任何别的适配器，这两个 action 都不存在。
2. **图片 ref 不是 URL，是 NapCat 内部的 file 标识。**
   群消息里的图片段给的是 `file`（形如 `ABCDEF.image`，是 NapCat
   容器内的缓存键），要真正拿到字节得先 `get_image`（对 `file` 有效）
   或 `download_file`（对 http url 有效）。这就是 `_download_to_local()`
   那两级降级的原因 —— 而且它返回的路径是 **NapCat 容器内路径**，
   宿主机的 `os.path.isfile()` 当然查不到。
3. **批量上传是猜出来的。** `_upload_batch()` 先试 `files=[...]` 数组参数；
   返回 `retcode` 不对、或报错里出现 invalid/param/argument，就判「这个
   API 不支持批量」并返回 `None`，调用方回退到逐张。原实现自己也说不准
   NapCat 到底支不支持，所以写成了这种试探式。
4. **返回结构要三次兜底解包。** `_parse_album_list()` 依次试
   `data` / `result` 两个外层、`albums` / `album_list` / `albumList` /
   `list` / `items` 五个内层键，最后退到 `list(data.values())`。
   NapCat 不同版本返回的形状不一样。

# Jarvis 里换成什么

- **协议抽象出来。** `AlbumClient` 定义三个方法：
  `list_albums(group_id)` / `upload(group_id, album_id, album_name, files)` /
  `resolve_image(ref)`。**相册业务（挑相册、逐张重试、格式化成回复）
  在 Jarvis 里是完整的，缺的只是 `AlbumClient` 的实现。**
- **`UnsupportedAlbumClient` 是默认实现。** 每个方法都抛
  `AlbumUnsupported`，消息里写清「需要 NapCat 的 xxx action」。
  这样插件能加载、能被模型调用、能给出一句准确的原因，而不是假装成功。
- **`files` 语义保留。** 原实现把「宿主侧路径」交给 NapCat（因为 NapCat
  和 AstrBot 同容器）。Jarvis 里 `upload()` 收的是**本地路径**，
  由将来的客户端负责送过去；`UnsupportedAlbumClient` 直接拒绝。
- **三个指令 → 两个工具。** `album_list` 与 `album_upload`。模型可以自己调。
  另外 `album_status` 报告当前客户端是真实的还是兜底的 —— 排查
  「为什么它说上传不了」时第一个该看的东西。
- **图片收集逻辑保留但简化。** 原插件从 `event.get_messages()` 里扒 `Image`
  / `Reply` / `Node` / `Nodes` 四种段。Jarvis 工具的参数是 JSON，
  没有消息链对象，所以改成接受 `image_refs: string[]`。
  `collect_refs()` 仍然实现了「去重 + 去空 + 保留顺序」，
  并额外认 `{"file": ...}` / `{"url": ...}` 这类 dict 形状。

# 状态

partial —— 协议、挑选相册、逐张上传与重试、结果汇总、错误分类都完整；
`AlbumClient` 的真实实现依赖 NapCat 扩展 API，Jarvis 没有 NapCat。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, Sequence, runtime_checkable

import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "group_album"
VERSION = "0.1.0"
PLUGIN_DIR = Path(__file__).resolve().parent

#: NapCat 的两个扩展 action 名。写在报错里，方便运维去查。
ACTION_ALBUM_LIST = "get_qun_album_list"
ACTION_ALBUM_UPLOAD = "upload_image_to_qun_album"


def _load_config() -> dict:
    """读 `[config]` 段。**保留子表**，因为本插件的配置是嵌套的
    （`[config.group_album]`），不能像别的插件那样把 dict 值过滤掉。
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
    return dict(section) if isinstance(section, dict) else {}


class AlbumUnsupported(RuntimeError):
    """当前环境没有相册能力。消息要写清缺哪个 action。"""


class AlbumError(RuntimeError):
    """有客户端，但这次操作失败了（retcode 不对 / 参数不合法）。"""


# ---------------------------------------------------------------------------
# 协议
# ---------------------------------------------------------------------------


@runtime_checkable
class AlbumClient(Protocol):
    """群相册客户端。**这是本插件唯一需要平台实现的部分。**

    实现者要做的是：把这三个方法接到真正的相册后端上
    （NapCat 的 OneBot 扩展、或者别的什么）。

    - `list_albums` 对应 `get_qun_album_list`
    - `upload` 对应 `upload_image_to_qun_album`（单张；批量由调用方循环）
    - `resolve_image` 把图片 ref 换成本地可读路径（原插件的
      `get_image` / `download_file` 两级降级就发生在这里）
    """

    name: str

    def list_albums(self, group_id: str) -> list[dict]: ...

    def upload(
        self, group_id: str, album_id: str, album_name: str, files: Sequence[str]
    ) -> dict: ...

    def resolve_image(self, ref: str) -> str: ...


class UnsupportedAlbumClient:
    """默认实现：每个方法都明确告诉你缺什么。

    为什么不做成「什么都不做然后返回空」：那样上层无法区分
    「这个群没有相册」和「根本没有相册能力」，用户会收到一句
    误导性的「该群暂无相册」。
    """

    name = "unsupported"

    def __init__(self, reason: str = "") -> None:
        self.reason = reason or (
            f"Jarvis 没有 NapCat：{ACTION_ALBUM_LIST} / {ACTION_ALBUM_UPLOAD} "
            "这两个扩展 action 不存在，群相册功能整体不可用。"
        )

    def list_albums(self, group_id: str) -> list[dict]:
        raise AlbumUnsupported(self.reason)

    def upload(
        self, group_id: str, album_id: str, album_name: str, files: Sequence[str]
    ) -> dict:
        raise AlbumUnsupported(self.reason)

    def resolve_image(self, ref: str) -> str:
        raise AlbumUnsupported(self.reason)


# ---------------------------------------------------------------------------
# 解析 NapCat 返回形状（纯函数，将来接真客户端时直接复用）
# ---------------------------------------------------------------------------


def parse_album_list(payload: Any) -> list[dict]:
    """把 `get_qun_album_list` 的返回解成相册 dict 列表。

    原实现的 `_parse_album_list` 逐层兜底：外层 `data` / `result`，
    内层 `albums` / `album_list` / `albumList` / `list` / `items`，
    最后 `list(data.values())`。这里原样保留这套逻辑 ——
    NapCat 各版本返回的形状确实不一样，硬编码一种会挂。
    """
    data = payload
    if isinstance(payload, dict):
        if "data" in payload:
            data = payload.get("data")
        elif "result" in payload:
            data = payload.get("result")

    if isinstance(data, dict):
        for key in ("albums", "album_list", "albumList", "list", "items"):
            value = data.get(key)
            if isinstance(value, list):
                data = value
                break
        else:
            data = list(data.values())

    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]


def album_tuple(album: dict, fallback_name: str = "") -> tuple[str, str]:
    """`(album_id, album_name)`。原插件的 `_album_tuple`，字段名两种都认。"""
    album_id = album.get("album_id") or album.get("id") or ""
    name = album.get("album_name") or album.get("name") or fallback_name or "群相册"
    return (str(album_id), str(name))


def pick_album(albums: list[dict], wanted: str, default_name: str = "") -> tuple[str, str] | None:
    """按名字挑相册。返回 `None` 表示「明确要的这个名字不存在」。

    规则与原 `_resolve_album` 一致：
    1. `wanted` 非空 → 精确匹配；匹配不到返回 None（不静默换成第一个）；
    2. `wanted` 为空但有 `default_name` → 按默认名找；找不到就退第一个；
    3. 都没有 → 第一个相册。
    """
    if not albums:
        return None
    target = wanted or default_name
    if target:
        for album in albums:
            name = album.get("name") or album.get("album_name") or ""
            if str(name) == target:
                return album_tuple(album, target)
        if wanted:
            return None
    return album_tuple(albums[0], "")


def collect_refs(items: Any) -> list[str]:
    """收集图片引用：去空、去重、保序。

    接受字符串，也接受 `{"file": ...}` / `{"url": ...}` / `{"path": ...}`
    这类 dict（原插件的 `_extract_files_from_chain` 也是 file > url > path
    这个优先级）。
    """
    if items is None:
        return []
    if isinstance(items, (str, dict)):
        items = [items]

    order: list[str] = []
    seen: set[str] = set()
    for item in items:
        ref = ""
        if isinstance(item, str):
            ref = item.strip()
        elif isinstance(item, dict):
            for key in ("file", "url", "path"):
                value = item.get(key)
                if isinstance(value, str) and value.strip():
                    ref = value.strip()
                    break
        if not ref or ref in seen:
            continue
        seen.add(ref)
        order.append(ref)
    return order


@dataclass
class UploadOutcome:
    """一次上传的汇总。原插件只回一句「成功 N 张，失败 M 张」。"""

    ok: int = 0
    failed: list[str] = field(default_factory=list)
    album_id: str = ""
    album_name: str = ""
    attempted: int = 0

    def as_text(self) -> str:
        text = f"上传完成：成功 {self.ok} 张"
        if self.failed:
            text += f"，失败 {len(self.failed)} 张"
        return text

    def as_dict(self) -> dict:
        return {
            "uploaded": self.ok,
            "attempted": self.attempted,
            "album_id": self.album_id,
            "album_name": self.album_name,
            "failed": self.failed,
            "text": self.as_text(),
        }


def upload_one_by_one(
    client: AlbumClient,
    group_id: str,
    album_id: str,
    album_name: str,
    refs: Sequence[str],
) -> UploadOutcome:
    """逐张解析 + 上传。单张失败不中断 —— 原插件的回退路径。

    原实现里「批量上传」是试探性的（`files=` 参数可能不被支持）；
    这条逐张路径是确定能用的那条，所以 Jarvis 直接只实现它。
    """
    outcome = UploadOutcome(album_id=album_id, album_name=album_name, attempted=len(refs))
    for ref in refs:
        try:
            local = client.resolve_image(ref)
        except AlbumUnsupported:
            raise
        except Exception as exc:  # noqa: BLE001 - 单张失败记下来继续
            outcome.failed.append(f"{ref[:40]}：解析失败 {type(exc).__name__}: {exc}")
            continue
        if not local:
            outcome.failed.append(f"{ref[:40]}：解析不出本地路径")
            continue
        try:
            client.upload(group_id, album_id, album_name, [local])
            outcome.ok += 1
        except AlbumUnsupported:
            raise
        except Exception as exc:  # noqa: BLE001
            outcome.failed.append(f"{ref[:40]}：上传失败 {type(exc).__name__}: {exc}")
    return outcome


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


class GroupAlbumPlugin:
    """群相册。业务完整，客户端可插拔。"""

    def __init__(self, config: dict | None = None, *, client: AlbumClient | None = None) -> None:
        merged = _load_config()
        if config:
            merged.update(config)
        self.config = merged

        group_section = merged.get("group_album")
        if not isinstance(group_section, dict):
            group_section = {}
        self.default_album_name = str(group_section.get("default_album_name") or "").strip()

        self.client: AlbumClient = client if client is not None else UnsupportedAlbumClient()

    # -- 内部 -------------------------------------------------------------

    def _require_client(self) -> None:
        """客户端是兜底实现时，直接把原因抛出去。"""
        if isinstance(self.client, UnsupportedAlbumClient):
            raise AlbumUnsupported(self.client.reason)

    # -- 工具 -------------------------------------------------------------

    @tool(
        "album_list",
        "列出某个 QQ 群的群相册（名字与 id）。需要 NapCat 扩展 API；"
        "当前环境若没有相册能力，会如实返回不可用及原因。",
        {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "群号"},
            },
            "required": ["group_id"],
        },
    )
    async def album_list(self, args):
        group_id = str(args.get("group_id") or "").strip()
        if not group_id:
            return {"ok": False, "error": "group_id 不能为空（相册是群维度的）"}
        try:
            self._require_client()
            raw = self.client.list_albums(group_id)
        except AlbumUnsupported as exc:
            return {"ok": False, "unsupported": True, "error": str(exc), "group_id": group_id}
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "error": f"取群相册失败：{type(exc).__name__}: {exc}",
                "group_id": group_id,
            }

        albums = parse_album_list(raw)
        if not albums:
            return {"ok": True, "group_id": group_id, "albums": [], "note": "该群暂无相册"}
        return {
            "ok": True,
            "group_id": group_id,
            "count": len(albums),
            "albums": [
                {"album_id": album_tuple(a)[0], "album_name": album_tuple(a)[1]} for a in albums
            ],
        }

    @tool(
        "album_upload",
        "把若干张图片上传到 QQ 群相册。不指定相册名时用配置里的默认相册，"
        "再没有就用该群第一个相册。需要 NapCat 扩展 API。",
        {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "群号"},
                "album_name": {"type": "string", "description": "相册名，可省略"},
                "image_refs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "图片引用列表（NapCat 的 file 标识或 http 地址）",
                },
            },
            "required": ["group_id", "image_refs"],
        },
    )
    async def album_upload(self, args):
        group_id = str(args.get("group_id") or "").strip()
        if not group_id:
            return {"ok": False, "error": "group_id 不能为空（相册是群维度的）"}

        refs = collect_refs(args.get("image_refs"))
        if not refs:
            return {
                "ok": False,
                "error": "没有可上传的图片。用法：image_refs 给一个非空的图片引用列表。",
            }

        album_name = str(args.get("album_name") or "").strip()
        try:
            self._require_client()
            albums = parse_album_list(self.client.list_albums(group_id))
            if not albums:
                return {"ok": False, "error": "获取群相册失败，或该群暂无相册", "group_id": group_id}

            picked = pick_album(albums, album_name, self.default_album_name)
            if picked is None:
                # 明确要的名字找不到：报错，不静默换成第一个相册。
                return {
                    "ok": False,
                    "error": f"未找到相册「{album_name}」",
                    "group_id": group_id,
                    "available": [album_tuple(a)[1] for a in albums],
                }
            album_id, resolved_name = picked

            outcome = upload_one_by_one(self.client, group_id, album_id, resolved_name, refs)
        except AlbumUnsupported as exc:
            return {
                "ok": False,
                "unsupported": True,
                "error": str(exc),
                "group_id": group_id,
                "image_count": len(refs),
            }

        result = outcome.as_dict()
        result["group_id"] = group_id
        # 工具层的 `ok` 是布尔（与别的工具一致）；成功张数在 `uploaded`。
        result["ok"] = outcome.ok > 0
        result["partial"] = outcome.ok > 0 and bool(outcome.failed)
        return result

    @tool(
        "album_status",
        "查看群相册插件当前用的是哪个客户端、是否具备真实上传能力、默认相册名是什么。"
        "当用户问「能不能传相册 / 为什么传不了」时先调它。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def album_status(self, args):
        unsupported = isinstance(self.client, UnsupportedAlbumClient)
        payload = {
            "ok": True,
            "client": getattr(self.client, "name", type(self.client).__name__),
            "capable": not unsupported,
            "default_album_name": self.default_album_name,
            "protocol": "AlbumClient(list_albums / upload / resolve_image)",
        }
        if unsupported:
            payload["reason"] = self.client.reason
            payload["missing_actions"] = [ACTION_ALBUM_LIST, ACTION_ALBUM_UPLOAD]
        return payload


GroupAlbumPlugin = plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="群相册上传：相册列表与图片上传（需要 NapCat 扩展 API，当前环境不可用）",
    capabilities=[plugin_api.CAP_TOOLS],
)(GroupAlbumPlugin)
