"""点歌（由 `astrbot_plugin_music` v1.0.0 移植）。

# 原插件解决什么问题

一句「网易点歌 晴天」或「点歌 晴天 2」：按触发词选平台，搜歌，列出候选，
用户回一个序号，然后把歌发出去（音乐卡片 / 语音 / 文件 / 纯文本四种模式），
附带歌词（渲染成图片）与热门评论。

四个平台：网易云（自家 Web API）、QQ 音乐 / 酷狗 / 酷我 / 百度 / 咪咕 / 荔枝 /
蜻蜓 / 喜马拉雅 / 5sing / 全民K歌（后十个走 `music.txqq.pro` 这一个聚合端点，
靠 `type=` 区分）。

# AstrBot 的什么机制迫使它那样实现

1. **选歌靠 `session_waiter` 挂起会话。** `@session_waiter(timeout=cfg.timeout)`
   把「下一条来自同一会话的消息」当成本次点歌的输入。这不是业务需要，
   是 AstrBot 没有「多轮命令」抽象的结果 —— 它只能暂停 handler 等下一句。
2. **卡片 / 语音 / 文件三种发送模式全是 OneBot 消息段。**
   `{"type": "music", "data": {"type": "163", "id": ...}}`、
   `Record.fromURL(...)`、`File(name=..., file=...)` —— 只有 aiocqhttp 适配器认。
   原代码用 `_is_mode_supported` 按 `event.get_platform_name()` 过滤，
   `record_supported` / `file_supported` 就是那张平台白名单。
3. **歌词是 Pillow 现画的图。** `LyricsRenderer.draw_lyrics` 逐像素画渐变背景再
   贴文字，输出 JPEG 字节，然后当 `Image` 段发。宿主没有图片库，这条链路断了。
4. **`Comp.Image` / `Image.fromBytes` 是 AstrBot 的消息组件**，不是 URL。

# Jarvis 里换成什么

- **搜索是真实实现**，用 `urllib` 直接打两个公开端点，零第三方依赖：
  - 网易云：`POST /api/search/get/web`（form：`s` / `limit` / `type=1` / `offset=0`）
  - 聚合：`POST <txqq_root>`（form：`input` / `filter=name` / `type` / `page=1`）
  两个端点都做成「解析函数 + 请求函数」两层，解析层是纯函数，可离线测。
- **多轮选歌变成显式参数。** `music_search` 一次返回候选清单与序号；
  用户说「第 2 个」时，模型再调 `music_send(index=2)`。`parse_selection_text`
  保留原 `session_waiter` 里那套「剥掉触发词 / 剥掉斜杠 / 取首 token」的解析，
  这样用户直接回一句「2」也能被正确理解。
- **歌词降级成文本。** `parse_lrc` 把 `[mm:ss.xx]` 时间轴剥掉、按时间排序、
  合并同一时间戳的多条（合唱），输出可读的行。原插件的图片渲染在这里
  没有对应能力（宿主零第三方依赖，没有 Pillow）；这是**渲染缺口**，不是平台动作。
- **四种发送模式保留判定逻辑**：`pick_send_mode` 按平台 + 配置白名单挑第一个
  可用模式。`text` 模式真的能发（`message.send_text` 在动作目录里），
  `card` / `record` / `file` 没有对应动作 —— 抛 `PlatformCapabilityMissing`
  并写清缺哪个动作，不假装发成功。
- **`session_waiter` 的等待**在宿主里没有等价物：工具是「一问一答」，
  没有「挂起等下一句」。超时/超时撤回这两个配置项因此落不到这里。

# 状态

partial —— 搜索、触发词、平台识别、选歌解析、歌词文本、发送模式判定全部完整；
`card` / `record` / `file` 三种发送模式与歌词图片渲染是缺口，README 逐条列出。
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import platform_api
import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "music"
VERSION = "0.1.0"
PLUGIN_DIR = Path(__file__).resolve().parent

#: 触发词里「什么都不指定」的那个（原插件的 `if "点歌" == cmd` 分支）
GENERIC_TRIGGER = "点歌"

#: 发送模式（原插件 utils.SendMode 的字符串形态）
SEND_MODES: tuple[str, ...] = ("card", "record", "file", "text")

#: 中文/英文模式名 → 模式（原插件 MODE_MAP_CN）
MODE_ALIASES: dict[str, str] = {
    "卡片": "card",
    "语音": "record",
    "文件": "file",
    "文本": "text",
    "card": "card",
    "record": "record",
    "file": "file",
    "text": "text",
}

#: 模式数字 → 模式（原插件 SendMode 的整数值）
MODE_NUMBERS: dict[int, str] = {1: "card", 2: "record", 3: "file", 4: "text"}

#: 单次响应体上限。搜索结果正常几十 KB，4 MiB 足够且挡得住异常大的响应。
MAX_BODY_BYTES = 4 * 1024 * 1024

#: 请求头。聚合端点会校验 `X-Requested-With`，网易云用浏览器 UA 更稳。
UA_BROWSER = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:146.0) "
    "Gecko/20100101 Firefox/146.0"
)
USER_AGENT = f"jarvis-plugin-music/{VERSION}"


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


DEFAULTS: dict[str, Any] = {
    # 默认平台（原插件 default_player_name）
    "default_platform": "netease",
    # 一次搜多少首（原插件 song_limit，select_mode=single 时降成 1）
    "song_limit": 5,
    # "list" 列出候选 / "single" 直接取第一条（原插件 select_mode）
    "select_mode": "list",
    # 发送模式优先级（原插件 send_modes，可写「卡片(1)」这种带注释的形式）
    "send_modes": ["card", "record", "file", "text"],
    # 支持语音 / 文件的平台（原插件同名同义）
    "record_supported": ["aiocqhttp", "qq_official"],
    "file_supported": ["aiocqhttp", "qq_official"],
    # 是否尝试拉歌词（原插件 enable_lyrics）
    "enable_lyrics": True,
    # 单次请求超时（秒）
    "timeout": 20,
    # 两个搜索端点。改成别的值只为让测试指向本地假服务；生产别动。
    "netease_api": "https://music.163.com/api/search/get/web",
    "txqq_api": "https://music.txqq.pro/",
    # 歌词 / 补充信息端点（meting）。留空 = 不拉歌词。
    "lyrics_api": "https://api.qijieya.cn/meting/",
    # 单条文本的字符上限（防超长消息）
    "max_text_chars": 1200,
}


def _load_config() -> dict[str, Any]:
    """读同目录 `plugin.toml` 的 `[config]` 段（宿主不注入配置）。"""
    try:
        raw = (PLUGIN_DIR / "plugin.toml").read_bytes()
    except OSError:
        return {}
    try:
        import tomllib

        data = tomllib.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001 - 清单坏了由 loader 报，这里只求不炸
        return {}
    section = data.get("config")
    if not isinstance(section, dict):
        return {}
    return {k: v for k, v in section.items() if not isinstance(v, dict)}


def _as_int(value: Any, default: int) -> int:
    """配置里的数字可能是字符串（TOML 里写引号就会），统一转一次。"""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _as_str_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _positive_int(value: Any, default: int) -> int:
    """给「必须为正」的配置用：非法值与非正值都退回 default。"""
    got = _as_int(value, default)
    return got if got > 0 else default


def song_id_ok(value: Any) -> bool:
    """曲目 id 是否可用。

    ``0`` 与空串要被拒：两个端点都会在结果里塞「占位行」（id 为 0、
    名字像 ``无 id``），把它们的 id 当曲目 id 去拉歌词只会 404。
    """
    if value is None or value is False:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (int, float)):
        return int(value) != 0
    return bool(value)


# ---------------------------------------------------------------------------
# 平台表
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PlatformSpec:
    """一个可点歌的平台。

    ``source`` 是 `async fetch` 时用的标识：网易云直连，其余十个都是聚合端点的 ``type``。
    """

    source: str
    display: str
    keywords: tuple[str, ...]
    #: True = 走聚合端点（txqq）；False = 直连网易云
    aggregator: bool


#: 平台表。**顺序即匹配优先级**：触发词更长/更明确的放前面。
PLATFORMS: tuple[PlatformSpec, ...] = (
    PlatformSpec("netease", "网易云音乐", ("网易云", "网易点歌", "网易云音乐"), False),
    PlatformSpec(
        "qq",
        "QQ音乐",
        ("qq点歌", "qq音乐", "qq"),
        True,
    ),
    PlatformSpec("kugou", "酷狗音乐", ("酷狗点歌", "酷狗"), True),
    PlatformSpec("kuwo", "酷我音乐", ("酷我点歌", "酷我"), True),
    PlatformSpec("baidu", "百度音乐", ("百度点歌", "百度"), True),
    PlatformSpec("1ting", "一听音乐", ("一听点歌", "一听"), True),
    PlatformSpec("migu", "咪咕音乐", ("咪咕点歌", "咪咕"), True),
    PlatformSpec("lizhi", "荔枝FM", ("荔枝点歌", "荔枝"), True),
    PlatformSpec("qingting", "蜻蜓FM", ("蜻蜓点歌", "蜻蜓"), True),
    PlatformSpec("ximalaya", "喜马拉雅", ("喜马点歌", "喜马拉雅"), True),
    PlatformSpec("5singyc", "5sing原创", ("5sing原创",), True),
    PlatformSpec("5singfc", "5sing翻唱", ("5sing翻唱",), True),
    PlatformSpec("kg", "全民K歌", ("全民k歌", "全民"), True),
)

_BY_SOURCE: dict[str, PlatformSpec] = {spec.source: spec for spec in PLATFORMS}


def trigger_table() -> dict[str, str]:
    """触发词 → source。小写键，值与 PLATFORMS 的 source 对应。"""
    table: dict[str, str] = {}
    for spec in PLATFORMS:
        for keyword in spec.keywords:
            table[keyword.lower()] = spec.source
    table[GENERIC_TRIGGER.lower()] = ""
    return table


def platform_spec(source: str) -> PlatformSpec | None:
    return _BY_SOURCE.get(str(source or "").strip().lower())


def platform_display(source: str) -> str:
    spec = platform_spec(source)
    return spec.display if spec else str(source or "未知平台")


def resolve_trigger(word: str, *, default_source: str = "netease") -> str | None:
    """把一个词解析成平台 source。

    - 命中平台触发词 → 该 source
    - 命中 ``点歌`` → ``default_source``
    - 都不是 → ``None``（不是点歌指令）

    原实现用**整词相等**判定（`keyword.lower() == word_`），避免聊天里出现
    「网易云平台」这种句子就误触发。这里保持一致。
    """
    needle = str(word or "").strip().lower()
    if not needle:
        return None
    table = trigger_table()
    if needle not in table:
        return None
    source = table[needle]
    return source or str(default_source or "netease")


# ---------------------------------------------------------------------------
# 解析：命令 / 选择输入
# ---------------------------------------------------------------------------


def parse_song_command(
    text: str,
    *,
    default_source: str = "netease",
) -> dict[str, Any] | None:
    """解析 `点歌 晴天 2` 这类输入。

    返回 ``{"trigger", "source", "song_name", "index"}``；不是点歌指令时返回 ``None``。

    与原实现的差异只有一处：``song_name`` 会 ``strip()``。原版
    `arg.removesuffix(str(index))` 留下尾随空格（"晴天 "）直接进搜索，
    是个无意的瑕疵 —— 搜索端点会自己 trim，但日志与回显里很难看。
    """
    if not isinstance(text, str) or not text.strip():
        return None
    head, _sep, arg = text.strip().partition(" ")
    head = head.strip().lstrip("/")
    if not head:
        return None
    source = resolve_trigger(head, default_source=default_source)
    if source is None:
        return None

    rest = arg.strip()
    tokens = rest.split()
    index = 0
    if tokens and tokens[-1].isdigit():
        index = int(tokens[-1])
        # 只剥掉末尾那个数字，其余保留（歌名里带数字太常见了）
        rest = rest[: len(rest) - len(tokens[-1])].strip()

    return {
        "trigger": head,
        "source": source,
        "song_name": rest.strip(),
        "index": index,
    }


def strip_trigger_words(text: str, *, extra_keywords: Iterable[str] = ()) -> str:
    """把一句用户回复里的触发词与斜杠剥掉，只留序号/模式。

    对应原 `session_waiter` 里那段 ``stripped = arg.replace("/", " ")``
    + 按长度倒序剥触发词。剥完是 ``"2"`` / ``"1 卡片"`` 这种形状。
    """
    stripped = str(text or "").replace("/", " ").strip()
    keywords = set(trigger_table()) | {str(k).lower() for k in extra_keywords if str(k)}
    lowered = stripped.lower()
    for keyword in sorted(keywords, key=len, reverse=True):
        if keyword and keyword in lowered:
            idx = lowered.index(keyword)
            stripped = (stripped[:idx] + " " + stripped[idx + len(keyword):]).strip()
            break
    return " ".join(stripped.split())


def parse_user_input(arg: str) -> tuple[int, list[str] | None, str | None]:
    """解析用户选歌输入（原插件 ``utils.parse_user_input``）。

    支持：``"2"`` / ``"1 2"`` / ``"1 卡片"`` / ``"1 record"``。

    返回 ``(index, modes, error)``：``index`` 为 0 表示无法解析；
    ``modes`` 是模式名列表（None = 用默认）；``error`` 是给人看的提示。
    """
    parts = str(arg or "").split()
    index = 0
    mode: str | None = None

    if len(parts) == 1 and parts[0].isdigit():
        index = int(parts[0])
    elif len(parts) == 2 and parts[0].isdigit():
        index = int(parts[0])
        second = parts[1]
        if second.isdigit():
            number = int(second)
            if number in MODE_NUMBERS:
                mode = MODE_NUMBERS[number]
            else:
                return 0, None, "模式数字应为 1-4：1卡片 2语音 3文件 4文本"
        else:
            mode = MODE_ALIASES.get(second.lower()) or MODE_ALIASES.get(second)
            if mode is None:
                return (
                    0,
                    None,
                    f"未知模式「{second}」，可用模式：卡片/语音/文件/文本 或 1/2/3/4",
                )

    return index, ([mode] if mode else None), None


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------


@dataclass
class Song:
    """一首歌。字段名与原插件 `music_lib.model.Song` 对齐（只留用得上的）。"""

    id: str
    source: str = ""
    name: str = ""
    artists: str = ""
    duration_ms: int | None = None
    audio_url: str = ""
    cover_url: str = ""
    lyrics: str = ""
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "name": self.name,
            "artists": self.artists,
            "duration": self.duration_ms,
            "duration_text": format_duration(self.duration_ms),
            "audio_url": self.audio_url,
            "cover_url": self.cover_url,
            "has_lyrics": bool(self.lyrics),
            "note": self.note,
        }


def format_duration(duration_ms: Any) -> str:
    """毫秒 → ``m:ss`` / ``h:mm:ss``。``None`` 或负数返回空串。"""
    try:
        value = int(duration_ms)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    total = value // 1000
    hours, rest = divmod(total, 3600)
    minutes, seconds = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def format_song_text(song: Song | Mapping[str, Any]) -> str:
    """单首歌的多行文本（原插件 ``Song.to_lines``）。

    原版会拼出「播放链接」「封面」两行 URL；这里保留，但换成
    「时长」「来源」两个用户更常看的字段 —— 链接在卡片发不出去时才有意义，
    那时调用方拿的是结构化结果，不必从文本里抠。
    """
    if isinstance(song, Mapping):
        data = dict(song)
    else:
        data = song.to_dict()
    lines = [
        f"🎵 {data.get('name') or '未知曲目'} - {data.get('artists') or '未知歌手'}",
        f"平台：{platform_display(str(data.get('source') or ''))}",
    ]
    duration = data.get("duration_text") or format_duration(data.get("duration"))
    if duration:
        lines.append(f"时长：{duration}")
    if data.get("id"):
        lines.append(f"曲目 ID：{data['id']}")
    if data.get("note"):
        lines.append(f"备注：{data['note']}")
    return "\n".join(lines)


def format_selection(songs: Sequence[Song], *, title: str = "") -> str:
    """候选清单（原插件 ``MusicSender.send_song_selection`` 的文本分支）。"""
    lines = [f"{i + 1}. {song.name} - {song.artists}" for i, song in enumerate(songs)]
    if title:
        lines.insert(0, title)
    return "\n".join(lines)


def clamp_text(text: str, limit: int) -> tuple[str, bool]:
    """按字符数截断。返回 ``(文本, 是否截断过)``。"""
    if limit <= 0 or len(text) <= limit:
        return text, False
    return text[: max(0, limit - 1)] + "…", True


# ---------------------------------------------------------------------------
# 解析：端点响应（纯函数，可离线测）
# ---------------------------------------------------------------------------


def parse_netease(payload: Any, *, limit: int = 5) -> list[Song]:
    """解网易云 ``/api/search/get/web`` 的响应。

    形状：``{"result": {"songs": [{"id", "name", "artists": [{"name"}], "duration"}]}}``

    解析失败一律返回空列表 —— 端点改版时用户看到「无结果」，
    而不是一个 traceback。上层据此给「搜索无结果」而不是「插件崩了」。
    """
    if not isinstance(payload, Mapping):
        return []
    result = payload.get("result")
    if not isinstance(result, Mapping):
        return []
    raw_songs = result.get("songs")
    if not isinstance(raw_songs, list):
        return []
    songs: list[Song] = []
    for item in raw_songs:
        if not isinstance(item, Mapping):
            continue
        song_id = item.get("id")
        if not song_id_ok(song_id):
            continue
        artists_raw = item.get("artists")
        names: list[str] = []
        if isinstance(artists_raw, list):
            for artist in artists_raw:
                if isinstance(artist, Mapping) and artist.get("name"):
                    names.append(str(artist["name"]))
                elif isinstance(artist, str) and artist:
                    names.append(artist)
        duration = item.get("duration")
        songs.append(
            Song(
                id=str(song_id),
                source="netease",
                name=str(item.get("name") or "").strip(),
                artists="、".join(names),
                duration_ms=_as_int(duration, 0) or None,
            )
        )
        if len(songs) >= max(1, limit):
            break
    return songs


def parse_txqq(payload: Any, *, source: str, limit: int = 5) -> list[Song]:
    """解聚合端点（txqq）的响应。

    形状：``{"data": [{"songid", "title", "author", "url", "link", "pic", "lrc"}]}``
    """
    if not isinstance(payload, Mapping):
        return []
    rows = payload.get("data")
    if not isinstance(rows, list):
        return []
    songs: list[Song] = []
    for item in rows:
        if not isinstance(item, Mapping):
            continue
        song_id = item.get("songid")
        if not song_id_ok(song_id):
            continue
        songs.append(
            Song(
                id=str(song_id),
                source=str(source or item.get("type") or ""),
                name=str(item.get("title") or "").strip(),
                artists=str(item.get("author") or "").strip(),
                audio_url=str(item.get("url") or item.get("link") or ""),
                cover_url=str(item.get("pic") or ""),
                lyrics=str(item.get("lrc") or ""),
            )
        )
        if len(songs) >= max(1, limit):
            break
    return songs


_LRC_TAG = re.compile(r"\[(\d{1,2}):(\d{1,2})(?:[.:](\d{1,3}))?\]")


def parse_lrc(text: str) -> list[dict[str, Any]]:
    """把 LRC 解成 ``[{"time_ms": int, "text": str}, ...]``，按时间升序。

    同一时间戳的多行（合唱/双语）**合并成一条**，用 ``/`` 连接 —— 原插件把它们
    画成两行，这里做文本输出，合并后一句话读完更自然。

    元信息标签（``[ti:]`` / ``[ar:]`` / ``[by:]``）与空行丢掉。
    """
    if not isinstance(text, str) or not text.strip():
        return []
    buckets: dict[int, list[str]] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        tags = list(_LRC_TAG.finditer(line))
        if not tags:
            continue
        content = line[tags[-1].end():].strip()
        if not content:
            continue
        for tag in tags:
            minutes = int(tag.group(1))
            seconds = int(tag.group(2))
            frac = tag.group(3) or "0"
            # 两位小数 = 百分秒，三位 = 毫秒
            millis = int(frac.ljust(3, "0")[:3])
            stamp = minutes * 60_000 + seconds * 1000 + millis
            buckets.setdefault(stamp, []).append(content)
    return [
        {"time_ms": stamp, "text": " / ".join(parts)}
        for stamp, parts in sorted(buckets.items())
    ]


def lyrics_to_text(text: str, *, limit: int = 4000) -> str:
    """LRC → 可读纯文本。时间轴已在 ``parse_lrc`` 里剥掉。"""
    lines = [item["text"] for item in parse_lrc(text)]
    if not lines:
        # 不是 LRC（纯文本歌词）：去掉可能的 [00:00] 残留后原样返回
        cleaned = [line.strip() for line in str(text or "").splitlines() if line.strip()]
        body = "\n".join(_LRC_TAG.sub("", line).strip() for line in cleaned)
        body = "\n".join(part for part in body.splitlines() if part)
    else:
        body = "\n".join(lines)
    clipped, _truncated = clamp_text(body, limit)
    return clipped


def parse_meting_lyrics(payload: Any) -> str:
    """解 meting 的歌词响应：``{"lyric": "..."}`` 或直接一段字符串。"""
    if isinstance(payload, Mapping):
        for key in ("lyric", "lrc", "text"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value
        return ""
    if isinstance(payload, str):
        return payload
    return ""


def parse_meting_song(payload: Any) -> dict[str, str]:
    """解 meting 的单曲补充信息：``[{"url", "pic", "lrc"}]``。"""
    row: Mapping[str, Any] | None = None
    if isinstance(payload, list) and payload and isinstance(payload[0], Mapping):
        row = payload[0]
    elif isinstance(payload, Mapping):
        row = payload
    if not row:
        return {}
    return {
        "audio_url": str(row.get("url") or ""),
        "cover_url": str(row.get("pic") or ""),
        "lyrics": str(row.get("lrc") or ""),
    }


# ---------------------------------------------------------------------------
# 发送模式
# ---------------------------------------------------------------------------


def normalize_modes(modes: Iterable[Any]) -> list[str]:
    """配置里的模式列表 → 标准模式名列表（丢掉不认识的）。

    原插件的 `send_modes` 允许写「卡片(1)」这种带注释的形式，
    `PluginConfig.__init__` 里靠 ``m.split("(", 1)[0]`` 剥掉。这里做同一件事。
    """
    result: list[str] = []
    for item in modes:
        name = str(item).split("(", 1)[0].strip().lower()
        mode = MODE_ALIASES.get(name)
        if mode and mode not in result:
            result.append(mode)
    return result


def is_mode_supported(
    mode: str,
    *,
    platform: str,
    record_supported: Iterable[str] = (),
    file_supported: Iterable[str] = (),
) -> bool:
    """某平台能不能用某种发送模式（原插件 ``MusicSender._is_mode_supported``）。"""
    plat = str(platform or "").strip().lower()
    if mode == "text":
        return True
    if mode == "card":
        # 原实现硬编码 platform == "aiocqhttp"：音乐分享卡片是 OneBot 消息段
        return plat in ("aiocqhttp", "onebot", "napcat")
    if mode == "record":
        return plat in {str(p).strip().lower() for p in record_supported}
    if mode == "file":
        return plat in {str(p).strip().lower() for p in file_supported}
    return False


def pick_send_mode(
    modes: Sequence[str],
    *,
    platform: str,
    record_supported: Iterable[str] = (),
    file_supported: Iterable[str] = (),
) -> str | None:
    """按优先级挑第一个可用模式（原插件 ``send_song`` 的循环）。"""
    for mode in modes:
        if is_mode_supported(
            mode,
            platform=platform,
            record_supported=record_supported,
            file_supported=file_supported,
        ):
            return mode
    return None


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


class UpstreamError(RuntimeError):
    """上游端点的可预期失败。人话，能直接给模型复述。"""


def _read_json(request: urllib.request.Request, *, timeout: float, url: str) -> Any:
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_BODY_BYTES)
    except urllib.error.HTTPError as exc:
        # HTTPError 是响应对象（tempfile 包装器），不 close 会漏 socket
        close = getattr(exc, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001 - 关不掉的连接无所谓
                pass
        raise UpstreamError(f"音乐接口返回 HTTP {exc.code}（{url}）") from exc
    except urllib.error.URLError as exc:
        raise UpstreamError(f"连不上音乐接口（{url}）：{getattr(exc, 'reason', exc)}") from exc
    except TimeoutError as exc:
        raise UpstreamError(f"请求音乐接口超时（{timeout}s）：{url}") from exc

    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpstreamError(f"音乐接口返回的不是合法 JSON（{url}）") from exc


def post_form(
    url: str,
    form: Mapping[str, Any],
    *,
    timeout: float = 20.0,
    headers: Mapping[str, str] | None = None,
) -> Any:
    """POST 一个 form-encoded 请求并解 JSON。**零第三方依赖。**"""
    if not str(url or "").strip():
        raise UpstreamError("音乐接口地址为空（检查 plugin.toml 的 [config]）")
    body = urllib.parse.urlencode({k: str(v) for k, v in form.items()}).encode("utf-8")
    outgoing = {
        "User-Agent": UA_BROWSER,
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Accept": "application/json, text/javascript, */*; q=0.01",
    }
    if headers:
        outgoing.update({str(k): str(v) for k, v in headers.items()})
    request = urllib.request.Request(url, data=body, headers=outgoing, method="POST")
    return _read_json(request, timeout=timeout, url=url)


def get_json(
    url: str,
    *,
    params: Mapping[str, Any] | None = None,
    timeout: float = 20.0,
    headers: Mapping[str, str] | None = None,
) -> Any:
    """GET 一个 JSON 端点。"""
    if not str(url or "").strip():
        raise UpstreamError("音乐接口地址为空（检查 plugin.toml 的 [config]）")
    full = url
    if params:
        separator = "&" if "?" in full else "?"
        full = f"{full}{separator}{urllib.parse.urlencode({k: str(v) for k, v in params.items()})}"
    outgoing = {"User-Agent": UA_BROWSER, "Accept": "application/json, text/javascript, */*"}
    if headers:
        outgoing.update({str(k): str(v) for k, v in headers.items()})
    request = urllib.request.Request(full, headers=outgoing, method="GET")
    return _read_json(request, timeout=timeout, url=full)


def search_netease(
    keyword: str,
    *,
    api: str,
    limit: int = 5,
    timeout: float = 20.0,
) -> list[Song]:
    """搜网易云。端点是 POST + form。"""
    payload = post_form(
        api,
        {"s": keyword, "limit": max(1, limit), "type": 1, "offset": 0},
        timeout=timeout,
        headers={"Referer": "https://music.163.com/", "Cookie": "appver=2.0.2"},
    )
    return parse_netease(payload, limit=limit)


def search_aggregator(
    keyword: str,
    *,
    api: str,
    source: str,
    limit: int = 5,
    timeout: float = 20.0,
) -> list[Song]:
    """搜聚合端点（QQ/酷狗/酷我/…）。端点是 POST + form，靠 `type` 分平台。"""
    payload = post_form(
        api,
        {"input": keyword, "filter": "name", "type": source or "qq", "page": 1},
        timeout=timeout,
        headers={
            "X-Requested-With": "XMLHttpRequest",
            "Origin": "https://music.txqq.pro",
            "Referer": "https://music.txqq.pro",
        },
    )
    return parse_txqq(payload, source=source, limit=limit)


def fetch_lyrics(
    song_id: str,
    *,
    api: str,
    server: str = "netease",
    timeout: float = 20.0,
) -> str:
    """按曲目 id 拉歌词（meting）。失败返回空串，由调用方决定怎么说。"""
    if not str(api or "").strip():
        return ""
    payload = get_json(api, params={"server": server, "type": "lrc", "id": song_id}, timeout=timeout)
    return parse_meting_lyrics(payload)


def fetch_extra(
    song_id: str,
    *,
    api: str,
    timeout: float = 20.0,
) -> dict[str, str]:
    """按曲目 id 拉音频/封面/歌词（meting 的 ``type=song``）。"""
    if not str(api or "").strip():
        return {}
    payload = get_json(api, params={"type": "song", "id": song_id}, timeout=timeout)
    return parse_meting_song(payload)


#: 需要平台动作的发送模式 → 动作名。
#: 这三个动作**当前不在 `platform_api.CATALOG` 里**，所以只能如实抛缺失。
MODE_ACTIONS: dict[str, str] = {
    "card": "music.send_card",
    "record": "music.send_record",
    "file": "music.send_file",
}

MISSING_ACTIONS: tuple[str, ...] = tuple(MODE_ACTIONS.values())


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


@plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="点歌：网易云与聚合端点（QQ/酷狗/酷我/…）搜索、选歌解析、歌词文本"
    "（卡片/语音/文件发送与歌词图片渲染需平台能力）",
    capabilities=[plugin_api.CAP_TOOLS],
)
class MusicPlugin:
    """点歌。一次实例化读一次配置。"""

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        merged = dict(DEFAULTS)
        merged.update(_load_config())
        if config:
            merged.update(dict(config))
        self.config = merged

        default_source = str(merged.get("default_platform") or "netease").strip().lower()
        self.default_source = default_source if platform_spec(default_source) else "netease"
        self.song_limit = _positive_int(merged.get("song_limit"), 5)
        self.select_mode = str(merged.get("select_mode") or "list").strip().lower()
        self.send_modes = normalize_modes(_as_str_list(merged.get("send_modes")) or list(SEND_MODES))
        if not self.send_modes:
            self.send_modes = list(SEND_MODES)
        self.record_supported = _as_str_list(merged.get("record_supported"))
        self.file_supported = _as_str_list(merged.get("file_supported"))
        self.enable_lyrics = bool(merged.get("enable_lyrics"))
        self.timeout = _positive_int(merged.get("timeout"), 20)
        self.netease_api = str(merged.get("netease_api") or "").strip()
        self.txqq_api = str(merged.get("txqq_api") or "").strip()
        self.lyrics_api = str(merged.get("lyrics_api") or "").strip()
        self.max_text_chars = max(80, _as_int(merged.get("max_text_chars"), 1200))
        #: 最近一次搜索的结果，供 `music_send(index=...)` 直接用序号取歌。
        #: 工具是「一问一答」，没有 `session_waiter` 那种挂起状态，
        #: 所以候选必须靠调用方显式带 index 传回来。
        self.last_songs: list[Song] = []
        self.last_source = ""

    # -- 搜索 -------------------------------------------------------------

    def real_limit(self) -> int:
        """一次搜几首。`single` 模式下只搜 1 首（原插件 ``real_song_limit``）。"""
        return 1 if self.select_mode == "single" else self.song_limit

    def search(self, keyword: str, *, source: str | None = None, limit: int | None = None) -> list[Song]:
        """按平台搜歌。抛 ``UpstreamError``（人话），不做静默兜底。"""
        text = str(keyword or "").strip()
        if not text:
            return []
        chosen = str(source or self.default_source).strip().lower()
        spec = platform_spec(chosen)
        if spec is None:
            raise UpstreamError(
                f"未知平台 {chosen!r}；可用："
                + "、".join(f"{p.display}({p.source})" for p in PLATFORMS)
            )
        count = max(1, int(limit or self.real_limit()))
        if spec.aggregator:
            songs = search_aggregator(
                text, api=self.txqq_api, source=spec.source, limit=count, timeout=self.timeout
            )
        else:
            songs = search_netease(text, api=self.netease_api, limit=count, timeout=self.timeout)
        self.last_songs = list(songs)
        self.last_source = spec.source
        return songs

    def pick(self, index: int, *, songs: Sequence[Song] | None = None) -> Song | None:
        """按 1 基序号取歌。越界返回 None（调用方给「序号越界」而不是 IndexError）。"""
        pool = list(songs if songs is not None else self.last_songs)
        if not pool:
            return None
        try:
            position = int(index)
        except (TypeError, ValueError):
            return None
        if 1 <= position <= len(pool):
            return pool[position - 1]
        return None

    # -- 歌词 -------------------------------------------------------------

    def lyrics_for(self, song: Song) -> str:
        """拿歌词文本：先在结果里找，再打歌词端点。都没有返回空串。"""
        if song.lyrics:
            return lyrics_to_text(song.lyrics, limit=self.max_text_chars)
        if not self.enable_lyrics or not song.id:
            return ""
        text = fetch_lyrics(song.id, api=self.lyrics_api, timeout=self.timeout)
        if not text:
            return ""
        song.lyrics = text
        return lyrics_to_text(text, limit=self.max_text_chars)

    def enrich(self, song: Song) -> Song:
        """补齐音频/封面/歌词（原插件 ``fetch_extra``）。失败不改原对象。"""
        if song.audio_url and song.cover_url and song.lyrics:
            return song
        extra = fetch_extra(song.id, api=self.lyrics_api, timeout=self.timeout)
        if not extra:
            return song
        if not song.audio_url and extra.get("audio_url"):
            song.audio_url = extra["audio_url"]
        if not song.cover_url and extra.get("cover_url"):
            song.cover_url = extra["cover_url"]
        if not song.lyrics and extra.get("lyrics"):
            song.lyrics = extra["lyrics"]
        return song

    # -- 发送 -------------------------------------------------------------

    async def send_song(
        self,
        song: Song,
        *,
        chat_id: str,
        platform: str = "",
        modes: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """按模式优先级发一首歌。

        - ``text``：真的调 ``message.send_text``（动作目录里有）
        - ``card`` / ``record`` / ``file``：抛 ``PlatformCapabilityMissing``，
          带动作名与「目录里没有这个动作」的说明。**不返回假成功。**
        """
        target_modes = list(modes) if modes else list(self.send_modes)
        mode = pick_send_mode(
            target_modes,
            platform=platform,
            record_supported=self.record_supported,
            file_supported=self.file_supported,
        )
        if mode is None:
            raise platform_api.PlatformCapabilityMissing(
                MODE_ACTIONS["card"],
                params=("chat_id", "song"),
                plugin_id=PLUGIN_ID,
                detail=(
                    f"平台 {platform or '未知'} 上没有任何可用发送模式（配置为 {target_modes}），"
                    "且宿主没有音乐卡片动作"
                ),
            )
        if mode == "text":
            text, truncated = clamp_text(format_song_text(song), self.max_text_chars)
            await platform_api.call(
                "message.send_text", plugin_id=PLUGIN_ID, chat_id=chat_id, text=text
            )
            return {"mode": "text", "text": text, "truncated": truncated}

        action = MODE_ACTIONS[mode]
        raise platform_api.PlatformCapabilityMissing(
            action,
            params=("chat_id", "song", "audio_url", "cover_url"),
            plugin_id=PLUGIN_ID,
            detail=(
                f"发送模式 {mode!r} 需要动作 {action}，它没有登记在 platform_api.CATALOG 里；"
                "当前宿主只有消息/图片/媒体下载等通用动作，没有音乐分享卡片、语音段与文件段。"
                "把 mode 传 text 可以走纯文本回退。"
            ),
        )

    # -- 工具 -------------------------------------------------------------

    @tool(
        "music_search",
        "点歌搜索：按歌名（可带歌手）在指定平台搜歌，返回候选清单与序号。"
        "用户说「点歌 xxx」「网易点歌 xxx」「酷狗点歌 xxx」时调用。"
        "platform 省略则用默认平台；limit 省略则用配置值。",
        {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "歌名，可带歌手"},
                "platform": {
                    "type": "string",
                    "description": "平台 source：netease/qq/kugou/kuwo/baidu/1ting/migu/"
                    "lizhi/qingting/ximalaya/5singyc/5singfc/kg，省略用默认",
                },
                "limit": {"type": "integer", "description": "最多几首，默认取配置"},
            },
            "required": ["keyword"],
        },
    )
    async def music_search(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        keyword = str(payload.get("keyword") or "").strip()
        if not keyword:
            return {"ok": False, "error": "keyword 不能为空"}
        platform = str(payload.get("platform") or "").strip() or None
        limit = payload.get("limit")
        try:
            songs = self.search(
                keyword,
                source=platform,
                limit=_as_int(limit, self.real_limit()) if limit is not None else None,
            )
        except UpstreamError as exc:
            return {"ok": False, "error": str(exc), "keyword": keyword}
        if not songs:
            return {
                "ok": True,
                "hit": False,
                "keyword": keyword,
                "source": platform or self.default_source,
                "message": f"搜索【{keyword}】无结果",
            }
        source = platform or self.default_source
        return {
            "ok": True,
            "hit": True,
            "keyword": keyword,
            "source": source,
            "platform": platform_display(source),
            "songs": [song.to_dict() for song in songs],
            "total": len(songs),
            "selection": format_selection(songs, title=f"【{platform_display(source)}】"),
            "next": "选定后调用 music_send（带 index）或 music_lyrics（带 index）",
        }

    @tool(
        "music_lyrics",
        "查歌词：按歌名搜到第一首（或指定序号的）后抓歌词文本返回。"
        "用户说「查歌词」「这首歌歌词是什么」时调用。",
        {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "歌名，可带歌手"},
                "platform": {"type": "string", "description": "平台 source，省略用默认"},
                "index": {"type": "integer", "description": "候选里的第几首，默认 1"},
            },
            "required": ["keyword"],
        },
    )
    async def music_lyrics(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        keyword = str(payload.get("keyword") or "").strip()
        if not keyword:
            return {"ok": False, "error": "keyword 不能为空"}
        try:
            songs = self.search(keyword, source=str(payload.get("platform") or "") or None)
        except UpstreamError as exc:
            return {"ok": False, "error": str(exc)}
        if not songs:
            return {"ok": True, "hit": False, "message": f"没找到相关歌曲：{keyword}"}
        song = self.pick(_as_int(payload.get("index"), 1), songs=songs)
        if song is None:
            return {
                "ok": False,
                "error": f"序号越界：只有 {len(songs)} 首候选（从 1 数）",
            }
        try:
            text = self.lyrics_for(song)
        except UpstreamError as exc:
            return {"ok": False, "error": str(exc), "song": song.to_dict()}
        if not text:
            return {
                "ok": True,
                "hit": False,
                "song": song.to_dict(),
                "message": f"【{song.name}】没有拿到歌词（可能是无版权/纯音乐）",
            }
        body, truncated = clamp_text(
            f"🎤 {song.name} - {song.artists}\n\n{text}", self.max_text_chars
        )
        return {
            "ok": True,
            "hit": True,
            "song": song.to_dict(),
            "lyrics": body,
            "truncated": truncated,
        }

    @tool(
        "music_song",
        "查一首歌的信息（平台、时长、曲目 id、有无音频/封面），不发送。"
        "用户问「这首歌多长」「有没有这首」时用。",
        {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "歌名，可带歌手"},
                "platform": {"type": "string", "description": "平台 source，省略用默认"},
                "index": {"type": "integer", "description": "第几首，默认 1"},
                "enrich": {
                    "type": "boolean",
                    "description": "是否额外拉音频/封面地址（多一次网络请求）",
                },
            },
            "required": ["keyword"],
        },
    )
    async def music_song(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        keyword = str(payload.get("keyword") or "").strip()
        if not keyword:
            return {"ok": False, "error": "keyword 不能为空"}
        try:
            songs = self.search(keyword, source=str(payload.get("platform") or "") or None)
        except UpstreamError as exc:
            return {"ok": False, "error": str(exc)}
        if not songs:
            return {"ok": True, "hit": False, "message": f"没找到相关歌曲：{keyword}"}
        song = self.pick(_as_int(payload.get("index"), 1), songs=songs)
        if song is None:
            return {"ok": False, "error": f"序号越界：只有 {len(songs)} 首候选"}
        if bool(payload.get("enrich")):
            try:
                self.enrich(song)
            except UpstreamError as exc:
                # 补充信息拿不到不影响主信息，如实写在结果里
                return {
                    "ok": True,
                    "song": song.to_dict(),
                    "text": format_song_text(song),
                    "warning": f"补充信息获取失败：{exc}",
                }
        return {"ok": True, "song": song.to_dict(), "text": format_song_text(song)}

    @tool(
        "music_send",
        "发送一首歌到当前会话。text 模式能发（纯文本歌单信息）；card/record/file 需要"
        "宿主的音乐卡片/语音/文件动作，缺失时会明确报缺哪个动作。"
        "用户说「把这首发出来」「点这个」时调用。",
        {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "歌名，可带歌手"},
                "platform": {"type": "string", "description": "平台 source，省略用默认"},
                "index": {"type": "integer", "description": "第几首，默认 1"},
                "mode": {
                    "type": "string",
                    "enum": list(SEND_MODES),
                    "description": "强制指定发送模式，省略按配置优先级挑",
                },
                "chat_id": {
                    "type": "string",
                    "description": "目标会话 id。执行动作时必需；只做判定时可省略",
                },
                "platform_name": {
                    "type": "string",
                    "description": "平台标识（aiocqhttp/telegram/…），决定哪些模式可用",
                },
            },
            "required": ["keyword"],
        },
    )
    async def music_send(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        keyword = str(payload.get("keyword") or "").strip()
        if not keyword:
            return {"ok": False, "error": "keyword 不能为空"}
        try:
            songs = self.search(keyword, source=str(payload.get("platform") or "") or None)
        except UpstreamError as exc:
            return {"ok": False, "error": str(exc)}
        if not songs:
            return {"ok": True, "hit": False, "message": f"搜索【{keyword}】无结果"}
        song = self.pick(_as_int(payload.get("index"), 1), songs=songs)
        if song is None:
            return {"ok": False, "error": f"序号越界：只有 {len(songs)} 首候选"}
        try:
            self.enrich(song)
        except UpstreamError:
            # 补充信息拿不到也能发文本；不阻断主流程，但要标出来
            pass

        forced = str(payload.get("mode") or "").strip().lower()
        modes = [forced] if forced in SEND_MODES else None
        platform_name = str(payload.get("platform_name") or "").strip()
        chat_id = str(payload.get("chat_id") or "").strip()
        if not chat_id:
            # 只做判定：告诉调用方会走哪个模式，以及执行时缺什么
            planned = pick_send_mode(
                list(modes) if modes else list(self.send_modes),
                platform=platform_name,
                record_supported=self.record_supported,
                file_supported=self.file_supported,
            )
            return {
                "ok": True,
                "sent": False,
                "planned_mode": planned,
                "need_chat_id": True,
                "song": song.to_dict(),
                "text": format_song_text(song),
                "missing_actions": platform_api.missing_actions(MISSING_ACTIONS),
            }
        try:
            result = await self.send_song(
                song, chat_id=chat_id, platform=platform_name, modes=modes
            )
        except platform_api.PlatformCapabilityMissing as exc:
            return dict(exc.to_dict(), song=song.to_dict(), text=format_song_text(song))
        return {"ok": True, "sent": True, "song": song.to_dict(), **result}

    @tool(
        "music_platforms",
        "列出可点歌的平台与各自的触发词，以及默认平台。"
        "用户问「能点哪些平台的歌」时用。",
        {"type": "object", "properties": {}},
    )
    async def music_platforms(self, args: Mapping[str, Any] | None = None):
        return {
            "ok": True,
            "default": self.default_source,
            "default_display": platform_display(self.default_source),
            "platforms": [
                {
                    "source": spec.source,
                    "display": spec.display,
                    "keywords": list(spec.keywords),
                    "aggregator": spec.aggregator,
                }
                for spec in PLATFORMS
            ],
            "generic_trigger": GENERIC_TRIGGER,
        }

    @tool(
        "music_parse",
        "试跑一次输入解析：给一段用户原话，看它会不会被识别成点歌、哪个平台、歌名与序号。"
        "用于排查「点歌没反应」。不会发请求。",
        {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "用户原话，如「网易点歌 晴天 2」"},
                "selection": {
                    "type": "string",
                    "description": "另给一段选歌回复如「1 卡片」，一起解析",
                },
            },
            "required": ["text"],
        },
    )
    async def music_parse(self, args: Mapping[str, Any] | None = None):
        payload = dict(args or {})
        text = str(payload.get("text") or "")
        parsed = parse_song_command(text, default_source=self.default_source)
        result: dict[str, Any] = {
            "ok": True,
            "text": text,
            "is_command": parsed is not None,
            "default_source": self.default_source,
        }
        if parsed:
            result.update(
                {
                    "trigger": parsed["trigger"],
                    "source": parsed["source"],
                    "platform": platform_display(parsed["source"]),
                    "song_name": parsed["song_name"],
                    "index": parsed["index"],
                }
            )
            if not parsed["song_name"]:
                result["warning"] = "未指定歌名（原插件这时回「未指定歌名」）"
        selection = payload.get("selection")
        if selection is not None:
            stripped = strip_trigger_words(str(selection))
            index, modes, error = parse_user_input(stripped)
            result["selection"] = {
                "raw": str(selection),
                "stripped": stripped,
                "index": index,
                "modes": modes,
                "error": error,
            }
        return result

    @tool(
        "music_capabilities",
        "查点歌功能的完整度：哪些部分可用、哪些发送模式缺平台动作。"
        "用户问「点歌能不能发卡片/语音」时用它。",
        {"type": "object", "properties": {}},
    )
    async def music_capabilities(self, args: Mapping[str, Any] | None = None):
        missing = platform_api.missing_actions(MISSING_ACTIONS)
        return {
            "plugin": PLUGIN_ID,
            "status": "partial",
            "complete_parts": [
                "网易云搜索（POST /api/search/get/web）",
                "聚合端点搜索（QQ/酷狗/酷我/百度/一听/咪咕/荔枝/蜻蜓/喜马/5sing/全民K歌）",
                "触发词解析与平台识别（整词匹配，避免误触发）",
                "选歌输入解析（序号 / 序号+模式 / 剥触发词 / 剥斜杠）",
                "LRC 解析与歌词文本",
                "发送模式判定（按平台 + 配置白名单挑第一个可用）",
                "纯文本发送（message.send_text）",
            ],
            "missing_parts": [
                {
                    "what": "音乐分享卡片（CQ:music / OneBot music 段）",
                    "action": MODE_ACTIONS["card"],
                    "reason": "动作未在 platform_api.CATALOG 登记，宿主没有音乐卡片通道",
                },
                {
                    "what": "语音（Record 段）",
                    "action": MODE_ACTIONS["record"],
                    "reason": "同上；文本回退可用",
                },
                {
                    "what": "音频文件（File 段 / 本地下载后上传）",
                    "action": MODE_ACTIONS["file"],
                    "reason": "同上；文本回退可用",
                },
                {
                    "what": "歌词图片渲染（原插件用 Pillow 逐像素画渐变 + 贴字）",
                    "action": None,
                    "reason": "宿主零第三方依赖，没有图像库；歌词降级为文本",
                },
                {
                    "what": "多轮选歌（session_waiter 挂起等下一句）",
                    "action": None,
                    "reason": "工具是一问一答，候选序号由调用方显式传回",
                },
            ],
            "required_actions": list(MISSING_ACTIONS),
            "missing_actions": missing,
            "timeout_seconds": self.timeout,
        }
