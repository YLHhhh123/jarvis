"""解析结果的统一数据模型。

原插件（``astrbot_plugin_parser``）用 ``ParseResult`` + 一堆 ``MediaContent``
子类，每个子类带一个「下载 Task」——下载在解析阶段就已经起跑了，结果对象里
存的是 ``Task[Path]``。那套设计的动因是「解析要快、下载要并行」，代价是
结果对象**不可序列化**（Task 不能进 JSON），所以原插件只能在自己进程里直接
拿去渲染。

Jarvis 里结果要跨进程（工具返回值是 JSON），所以这里把「媒体」拍平成
**纯数据**：

    {"kind": "video", "url": "...", "cover": "...", "duration": 12.0}

下载交给平台侧（``message.send_image`` 收 URL 就够）。这样解析结果可以
缓存、可以进日志、可以在测试里逐字段断言。

# 与原实现的字段对应

| 原插件 | 这里 | 说明 |
| --- | --- | --- |
| ``ParseResult.platform.name`` | ``platform`` | 只留 name，display_name 由 ``PLATFORM_NAMES`` 查 |
| ``ParseResult.contents[]`` | ``media[]`` | 子类名 → ``kind`` |
| ``VideoContent.duration`` | ``media[].duration`` | 秒 |
| ``VideoContent.cover`` | ``media[].cover`` | URL |
| ``GraphicsContent.text/alt`` | ``media[].text/alt`` | 图文块 |
| ``TextContent.text`` | ``media[].text`` | 纯文本块（kind=text） |
| ``Author.avatar`` | ``author.avatar`` | URL |
| ``ParseResult.extra`` | ``extra`` | 原样透传 |
| ``ParseResult.get_resource_id()`` | ``resource_id()`` | 同算法（blake2b-8） |
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

#: 媒体类型。原插件的类名 → 这里的 kind。
KIND_VIDEO = "video"
KIND_IMAGE = "image"
KIND_AUDIO = "audio"
KIND_FILE = "file"
KIND_DYNAMIC = "dynamic"
KIND_GRAPHICS = "graphics"
KIND_TEXT = "text"

KNOWN_KINDS = (
    KIND_VIDEO,
    KIND_IMAGE,
    KIND_AUDIO,
    KIND_FILE,
    KIND_DYNAMIC,
    KIND_GRAPHICS,
    KIND_TEXT,
)

#: 结果整体类型（由 media 推导，也可显式指定）。
TYPE_VIDEO = "video"
TYPE_IMAGES = "images"
TYPE_AUDIO = "audio"
TYPE_ARTICLE = "article"
TYPE_TEXT = "text"

#: 平台名 → 中文显示名。原插件每个 Parser 的 ``Platform(display_name=...)``。
PLATFORM_NAMES: dict[str, str] = {
    "bilibili": "B站",
    "weibo": "微博",
    "douyin": "抖音",
    "tiktok": "TikTok",
    "xhs": "小红书",
    "kuaishou": "快手",
    "youtube": "油管",
    "zhihu": "知乎",
    "acfun": "A站",
    "ncm": "网易云音乐",
    "twitter": "X",
    "instagram": "Instagram",
    "pixiv": "Pixiv",
    "nga": "NGA",
    "iwara": "Iwara",
    "qzone": "QQ空间",
    "xiaoheihe": "小黑盒",
    "allcpp": "CPP",
    "shipinhao": "视频号",
    "generic": "网页",
}


def display_name(platform: str) -> str:
    """平台名 → 中文显示名。未登记的按原名回显，不编造。"""
    return PLATFORM_NAMES.get(platform, platform)


@dataclass(slots=True)
class Media:
    """一条媒体。``url`` 永远是远端地址，不是本地路径。"""

    kind: str
    url: str = ""
    cover: str = ""
    duration: float = 0.0
    name: str = ""
    text: str = ""
    alt: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.kind not in KNOWN_KINDS:
            raise ValueError(f"未知媒体类型 {self.kind!r}，允许：{', '.join(KNOWN_KINDS)}")

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"kind": self.kind}
        if self.url:
            out["url"] = self.url
        if self.cover:
            out["cover"] = self.cover
        if self.duration:
            out["duration"] = round(float(self.duration), 3)
        if self.name:
            out["name"] = self.name
        if self.text:
            out["text"] = self.text
        if self.alt:
            out["alt"] = self.alt
        if self.extra:
            out["extra"] = dict(self.extra)
        return out

    @property
    def display_duration(self) -> str:
        """与原 ``VideoContent.display_duration`` 同格式：``时长: m:ss``。"""
        minutes = int(self.duration) // 60
        seconds = int(self.duration) % 60
        return f"时长: {minutes}:{seconds:02d}"


@dataclass(slots=True)
class Author:
    name: str = ""
    avatar: str = ""
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name}
        if self.avatar:
            out["avatar"] = self.avatar
        if self.description:
            out["description"] = self.description
        return out


@dataclass(slots=True)
class ParseResult:
    """一次解析的完整结果。

    ``type`` 不传时由 ``media`` 推导（有视频→video，有图→images，
    有音频→audio，只有文本→text，什么都没有→article）。
    """

    platform: str
    type: str = ""
    title: str = ""
    author: Author | None = None
    text: str = ""
    timestamp: int | None = None
    url: str = ""
    media: list[Media] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)
    repost: "ParseResult | None" = None
    #: 这次结果来自哪个关键词（诊断用，不进对外结构）
    keyword: str = ""
    #: 解析器的自评：缺了什么。非空表示降级，README 里对得上。
    notes: list[str] = field(default_factory=list)

    # -- 推导 -----------------------------------------------------------

    def resolved_type(self) -> str:
        if self.type:
            return self.type
        kinds = {m.kind for m in self.media}
        if KIND_VIDEO in kinds or KIND_DYNAMIC in kinds:
            return TYPE_VIDEO
        if KIND_AUDIO in kinds:
            return TYPE_AUDIO
        if KIND_IMAGE in kinds or KIND_GRAPHICS in kinds:
            return TYPE_IMAGES
        if kinds:
            return TYPE_TEXT
        return TYPE_ARTICLE

    def media_of(self, kind: str) -> list[Media]:
        return [m for m in self.media if m.kind == kind]

    # -- 指纹（与 ``ParseResult.get_resource_id`` 同构） ------------------

    def resource_id(self) -> str:
        h = hashlib.blake2b(digest_size=8)

        def add(value: object | None) -> None:
            if value is not None:
                h.update(str(value).encode("utf-8"))
            h.update(b"|")

        add(self.platform)
        add(self.url)
        add(self.timestamp)
        if self.author:
            add(self.author.name)
        add(len(self.media))
        for item in self.media:
            add(item.kind)
            add(item.url)
            add(item.duration or None)
            add(item.name or None)
            add(item.text or None)
            add(item.alt or None)
        if self.repost:
            add(self.repost.resource_id())
        return h.hexdigest()

    # -- 序列化 ---------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "platform": self.platform,
            "platform_name": display_name(self.platform),
            "type": self.resolved_type(),
            "title": self.title,
            "text": self.text,
            "url": self.url,
            "media": [m.to_dict() for m in self.media],
            "resource_id": self.resource_id(),
        }
        if self.author:
            out["author"] = self.author.to_dict()
        if self.timestamp is not None:
            out["timestamp"] = self.timestamp
        if self.extra:
            out["extra"] = dict(self.extra)
        if self.repost:
            out["repost"] = self.repost.to_dict()
        if self.notes:
            out["notes"] = list(self.notes)
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ParseResult":
        """把 ``to_dict`` 的结果读回来（缓存用）。坏数据抛 ``ValueError``。"""
        if not isinstance(data, Mapping):
            raise ValueError("ParseResult 必须是对象")
        platform = str(data.get("platform") or "")
        if not platform:
            raise ValueError("ParseResult 缺 platform")
        author_raw = data.get("author")
        author = None
        if isinstance(author_raw, Mapping):
            author = Author(
                name=str(author_raw.get("name") or ""),
                avatar=str(author_raw.get("avatar") or ""),
                description=str(author_raw.get("description") or ""),
            )
        media: list[Media] = []
        for raw in data.get("media") or ():
            if not isinstance(raw, Mapping):
                continue
            media.append(
                Media(
                    kind=str(raw.get("kind") or KIND_TEXT),
                    url=str(raw.get("url") or ""),
                    cover=str(raw.get("cover") or ""),
                    duration=float(raw.get("duration") or 0.0),
                    name=str(raw.get("name") or ""),
                    text=str(raw.get("text") or ""),
                    alt=str(raw.get("alt") or ""),
                    extra=dict(raw.get("extra") or {}),
                )
            )
        repost_raw = data.get("repost")
        repost = cls.from_dict(repost_raw) if isinstance(repost_raw, Mapping) else None
        return cls(
            platform=platform,
            type=str(data.get("type") or ""),
            title=str(data.get("title") or ""),
            author=author,
            text=str(data.get("text") or ""),
            timestamp=int(data["timestamp"]) if data.get("timestamp") is not None else None,
            url=str(data.get("url") or ""),
            media=media,
            extra=dict(data.get("extra") or {}),
            repost=repost,
            notes=[str(n) for n in (data.get("notes") or ())],
        )


def build_result(
    platform: str,
    *,
    title: str = "",
    text: str = "",
    url: str = "",
    author: Author | None = None,
    timestamp: int | None = None,
    media: Iterable[Media] = (),
    extra: Mapping[str, Any] | None = None,
    repost: ParseResult | None = None,
    result_type: str = "",
    keyword: str = "",
    notes: Iterable[str] = (),
) -> ParseResult:
    """构造结果的便捷函数，等价于原 ``BaseParser.result(**kwargs)``。"""
    return ParseResult(
        platform=platform,
        type=result_type,
        title=title,
        author=author,
        text=text,
        timestamp=timestamp,
        url=url,
        media=list(media),
        extra=dict(extra or {}),
        repost=repost,
        keyword=keyword,
        notes=[n for n in notes if n],
    )
