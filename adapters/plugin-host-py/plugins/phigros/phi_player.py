"""存档数据 → 玩家视图。

# 原实现的解析散在哪

`main.py` 的 `_extract_b30_data`（140 行）+ `renderer.py` 里各渲染函数的取字段逻辑
+ `design_system.py` 的段位颜色判定。三者对同一份存档各取各的字段，于是
「存档改了字段名，三处都要改」—— 原代码里有 `get_nickname` / `get_player_id`
这种「按 5 个候选键名依次试」的救火函数。

这里收成**一个解析入口** `build_player_view(save_payload)`，输出一份稳定的
结构，所有格式化 / 排行 / 对比都只认这一份。

# 存档的三种形状

原插件同时兼容三种服务端返回（`_extract_b30_data` 里逐条试）：

1. **新版**：``{"save": {"summaryParsed": {...}, "user": {...},
   "game_progress": {...}, "game_record": {...}}, "rks": {"totalRks": ..., "b30Charts": [...]}}``
2. **扁平**：``{"nickname": ..., "rks": 12.5, "game_record": {...}}``
3. **只有 summaryParsed**：``{"summaryParsed": {"nickname": ...}}``

`extract_save()` 逐个试，**返回它实际用的是哪一种**（进 `shape` 字段），这样
「字段取不到」能立刻定位到「服务端换了形状」而不是「我的代码错了」。

# b30 的两套来源

- ``rks.b30Charts`` —— 服务端算好的 30 条（只有 ``songId`` / ``difficulty`` /
  ``rks``）；
- ``game_record[songId]`` —— 每首歌各难度的完整成绩（``score`` / ``accuracy`` /
  ``is_full_combo``）。

原实现的做法：拿 ``b30Charts`` 的 id 去 ``game_record`` 里**查完整成绩**，
查不到就只填 rks、score/acc 归零。这个「查不到也保留条目」的决定是对的
（否则 b30 会比 30 条少），这里保留。

# 课题模式段位

原 `design_system.py` 的阈值（**逐字照抄**）：

    450+ → 彩色   420+ → 金色   390+ → 红色
    360+ → 蓝色   330+ → 绿色   其余 → 白色

段位名按中文回显（原实现是去 `resources/img/other/{色}.png` 找图，这里只给色名）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

import phi_songdata
from phi_songdata import DIFFICULTIES, constants_of, max_constant, song_payload

#: 课题模式段位阈值 → 颜色名。原 `design_system.py:703-721` 逐字照抄。
CHALLENGE_RANK_THRESHOLDS: tuple[tuple[float, str], ...] = (
    (450, "彩色"),
    (420, "金色"),
    (390, "红色"),
    (360, "蓝色"),
    (330, "绿色"),
    (0, "白色"),
)

#: 判定为「满分」的准确率阈值（Phigros 的 1000000 = 100%）
PERFECT_SCORE = 1_000_000
#: 判定为 FC / AP 的准确率门槛（原渲染器用 100 与 99）
ACC_PHI = 100.0
ACC_FC = 99.0

#: 昵称 HTML 清理（原 `_extract_b30_data` 里的 `clean_nickname`）
_TAG_RE = re.compile(r"<[^>]+>")


@dataclass(slots=True)
class ChartRecord:
    """一条成绩（一首歌的一个难度）。"""

    song_id: str
    difficulty: str
    score: int = 0
    accuracy: float = 0.0
    rks: float = 0.0
    full_combo: bool = False
    constant: float = 0.0

    @property
    def song_name(self) -> str:
        """``Song.Composer`` → ``Song``（原实现 ``song_id.split(".")[0]``）。"""
        return self.song_id.split(".")[0] if "." in self.song_id else self.song_id

    @property
    def is_perfect(self) -> bool:
        return self.score >= PERFECT_SCORE or self.accuracy >= ACC_PHI

    @property
    def rating(self) -> str:
        """评级（原渲染器的 S/A/B/C 分档，按 accuracy 判）。

        Phigros 的官方评级看的是「偏离满分的程度」，不是分数本身。原渲染器用
        accuracy 分档，这里沿用：100 → φ，99+ → S，98+ → A，96+ → B，其余 C。
        """
        if self.is_perfect:
            return "φ"
        if self.accuracy >= 99:
            return "S"
        if self.accuracy >= 98:
            return "A"
        if self.accuracy >= 96:
            return "B"
        return "C"

    def to_dict(self) -> dict[str, Any]:
        return {
            "song_id": self.song_id,
            "song": self.song_name,
            "difficulty": self.difficulty,
            "score": self.score,
            "accuracy": round(self.accuracy, 4),
            "rks": round(self.rks, 4),
            "constant": self.constant,
            "full_combo": self.full_combo,
            "rating": self.rating,
        }


@dataclass(slots=True)
class PlayerView:
    """一个玩家的存档视图。所有格式化都从这里取数，不再回头翻原始 JSON。"""

    nickname: str = ""
    player_id: str = ""
    avatar: str = ""
    rks: float = 0.0
    challenge_mode_rank: float = 0.0
    records: list[ChartRecord] = field(default_factory=list)
    #: 服务端返回的形状（``save`` / ``flat`` / ``summary`` / ``unknown``）
    shape: str = "unknown"
    #: 解析过程中的降级说明
    notes: list[str] = field(default_factory=list)
    #: 原始存档（诊断用，不进对外结构）
    raw: dict[str, Any] = field(default_factory=dict)

    # -- 派生 -----------------------------------------------------------

    @property
    def challenge_color(self) -> str:
        """课题模式段位颜色。原 `design_system.py:703` 的阈值表。"""
        return challenge_rank_color(self.challenge_mode_rank)

    @property
    def b30(self) -> list[ChartRecord]:
        """按 rks 降序的 best 30。"""
        ordered = sorted(self.records, key=lambda item: item.rks, reverse=True)
        return ordered[:30]

    @property
    def b30_average(self) -> float:
        """b30 的 rks 均值（原渲染器算「b30 平均」用）。空列表给 0。"""
        rows = self.b30
        if not rows:
            return 0.0
        return sum(item.rks for item in rows) / len(rows)

    def highest_constant(self, limit: int = 5) -> list[ChartRecord]:
        """玩家打过的定数最高的几条（「最难的曲子」）。"""
        ordered = sorted(self.records, key=lambda item: item.constant, reverse=True)
        return ordered[: max(1, limit)]

    def by_difficulty(self) -> dict[str, list[ChartRecord]]:
        buckets: dict[str, list[ChartRecord]] = {level: [] for level in DIFFICULTIES}
        for record in self.records:
            buckets.setdefault(record.difficulty, []).append(record)
        return {key: value for key, value in buckets.items() if value}

    def to_dict(self, *, include_records: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "nickname": self.nickname,
            "player_id": self.player_id,
            "avatar": self.avatar,
            "rks": round(self.rks, 4),
            "challenge_mode_rank": self.challenge_mode_rank,
            "challenge_color": self.challenge_color,
            "record_count": len(self.records),
            "b30_average": round(self.b30_average, 4),
            "shape": self.shape,
        }
        if include_records:
            payload["b30"] = [item.to_dict() for item in self.b30]
        if self.notes:
            payload["notes"] = list(self.notes)
        return payload


# ---------------------------------------------------------------------------
# 存档解析
# ---------------------------------------------------------------------------


def clean_nickname(raw: Any) -> str:
    """去 HTML 标签。原 `_extract_b30_data` 里的 `clean_nickname`。"""
    if not isinstance(raw, str) or not raw:
        return ""
    return _TAG_RE.sub("", raw).strip()


def pick_nickname(source: Mapping[str, Any]) -> str:
    """按候选键名依次取昵称。原 `get_nickname` 的键序：nickname/name/userName/alias/displayName/selfIntro。"""
    for key in ("nickname", "name", "userName", "alias", "displayName"):
        value = clean_nickname(source.get(key))
        if value:
            return value
    return clean_nickname(source.get("selfIntro"))


def pick_player_id(source: Mapping[str, Any]) -> str:
    """按候选键名取玩家 id。原 `get_player_id`：playerId/objectId/id/userId/uid。"""
    for key in ("playerId", "objectId", "id", "userId", "uid"):
        value = source.get(key)
        if value in (None, ""):
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


def _as_float(value: Any) -> float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> int | None:
    number = _as_float(value)
    if number is None:
        return None
    try:
        return int(number)
    except (ValueError, OverflowError):
        return None


def build_record_index(game_record: Any) -> dict[str, dict[str, Any]]:
    """``game_record`` → ``{"Song.Diff": record}``。

    原实现的键构造：``song_key.split(".")[0]`` + ``record["difficulty"]``。
    注意它取的是**曲名部分**（``song_key`` 是 ``Song.Composer``），不是完整 id ——
    照抄，因为 b30 里的 ``songId`` 也是同一套。
    """
    index: dict[str, dict[str, Any]] = {}
    if not isinstance(game_record, Mapping):
        return index
    for song_key, records in game_record.items():
        if not isinstance(records, list):
            continue
        name = str(song_key).split(".")[0] if "." in str(song_key) else str(song_key)
        for record in records:
            if not isinstance(record, Mapping):
                continue
            difficulty = str(record.get("difficulty") or "IN")
            index[f"{name}.{difficulty}"] = dict(record)
    return index


def _resolve_constant(song_id: str, difficulty: str) -> float:
    """查定数。``songId`` 可能带曲师也可能不带，两种都试。"""
    table = constants_of(song_id)
    if difficulty in table:
        return table[difficulty]
    # b30 的 songId 常常只给曲名，需要用「曲名 → id」反查。
    # 注意：不能在这里 lazy import —— 宿主的 loader 只在 exec_module 期间把插件
    # 目录放进 sys.path，退出就删；函数体内的 import 会 ModuleNotFoundError。
    for full_id, info in phi_songdata.INFO.items():
        if str(info.get("song")) == song_id.split(".")[0]:
            table = constants_of(full_id)
            if difficulty in table:
                return table[difficulty]
            break
    return 0.0


def build_records(
    charts: Any,
    record_index: Mapping[str, dict[str, Any]],
    *,
    notes: list[str] | None = None,
) -> list[ChartRecord]:
    """``rks.b30Charts`` + ``game_record`` 索引 → 成绩列表。

    查不到完整成绩时**仍保留条目**（rks 有值、score/acc 归零），原实现同 ——
    否则 b30 会不足 30 条。这种情况记一条 note，让人知道「分数缺失不是显示 bug」。
    """
    out: list[ChartRecord] = []
    if not isinstance(charts, list):
        return out
    missing = 0
    for entry in charts:
        if not isinstance(entry, Mapping):
            continue
        song_id = str(entry.get("songId") or "")
        if not song_id:
            continue
        difficulty = str(entry.get("difficulty") or "IN")
        name = song_id.split(".")[0] if "." in song_id else song_id
        full = record_index.get(f"{name}.{difficulty}")
        rks = _as_float(entry.get("rks")) or 0.0
        constant = _resolve_constant(song_id, difficulty)
        if isinstance(full, Mapping):
            out.append(
                ChartRecord(
                    song_id=song_id,
                    difficulty=difficulty,
                    score=_as_int(full.get("score")) or 0,
                    accuracy=_as_float(full.get("accuracy")) or 0.0,
                    rks=rks,
                    full_combo=bool(full.get("is_full_combo") or full.get("fullCombo")),
                    constant=constant,
                )
            )
        else:
            missing += 1
            out.append(
                ChartRecord(
                    song_id=song_id,
                    difficulty=difficulty,
                    rks=rks,
                    constant=constant,
                )
            )
    if missing and notes is not None:
        notes.append(f"{missing} 条 b30 记录在 game_record 里没有完整成绩（score/acc 缺失）")
    return out


def extract_save(payload: Any) -> PlayerView:
    """把任意一种存档形状解析成 `PlayerView`。

    三种形状按原实现的兼容顺序试：``save`` → 扁平 → ``summaryParsed``。
    """
    view = PlayerView()
    if not isinstance(payload, Mapping):
        view.notes.append(f"存档不是对象（{type(payload).__name__}）")
        return view

    view.raw = dict(payload)
    save_block = payload.get("save")
    if isinstance(save_block, Mapping):
        view.shape = "save"
        summary = save_block.get("summaryParsed")
        summary = dict(summary) if isinstance(summary, Mapping) else {}
        user = save_block.get("user")
        user = dict(user) if isinstance(user, Mapping) else {}
        progress = save_block.get("game_progress")
        progress = dict(progress) if isinstance(progress, Mapping) else {}

        view.nickname = pick_nickname(summary) or pick_nickname(user)
        view.player_id = pick_player_id(summary) or pick_player_id(user)
        view.avatar = str(user.get("avatar") or summary.get("avatar") or "")
        view.challenge_mode_rank = _as_float(progress.get("challengeModeRank")) or 0.0

        rks_block = payload.get("rks")
        if isinstance(rks_block, Mapping):
            view.rks = _as_float(rks_block.get("totalRks")) or 0.0
            charts = rks_block.get("b30Charts")
        else:
            view.rks = _as_float(rks_block) or 0.0
            charts = None

        index = build_record_index(save_block.get("game_record"))
        view.records = build_records(charts, index, notes=view.notes)
        if not view.records:
            view.notes.append("rks.b30Charts 为空或缺失，b30 无法生成")
        return view

    if "summaryParsed" in payload:
        view.shape = "summary"
        summary = payload.get("summaryParsed")
        summary = dict(summary) if isinstance(summary, Mapping) else {}
        view.nickname = pick_nickname(summary)
        view.player_id = pick_player_id(summary)
        view.avatar = str(summary.get("avatar") or "")
        view.rks = _as_float(payload.get("rks")) or 0.0
        view.notes.append("存档只有 summaryParsed，缺 game_record：b30 与 score 不可用")
        return view

    # 扁平形状
    view.shape = "flat"
    view.nickname = pick_nickname(payload)
    view.player_id = pick_player_id(payload)
    view.avatar = str(payload.get("avatar") or "")
    view.rks = _as_float(payload.get("rks")) or 0.0
    progress = payload.get("game_progress")
    if isinstance(progress, Mapping):
        view.challenge_mode_rank = _as_float(progress.get("challengeModeRank")) or 0.0
    else:
        view.challenge_mode_rank = _as_float(payload.get("challengeModeRank")) or 0.0
    charts = payload.get("b30Charts")
    index = build_record_index(payload.get("game_record"))
    view.records = build_records(charts, index, notes=view.notes)
    if not view.records:
        view.notes.append("扁平存档里没有 b30Charts，b30 无法生成")
    return view


def challenge_rank_color(value: Any) -> str:
    """课题模式段位颜色。阈值与顺序**逐字照抄**原 `design_system.py`。"""
    number = _as_float(value)
    if number is None or number <= 0:
        return ""
    for threshold, color in CHALLENGE_RANK_THRESHOLDS:
        if number >= threshold:
            return color
    return "白色"


def compare_players(left: PlayerView, right: PlayerView) -> dict[str, Any]:
    """两个玩家的对比（原插件没有，但 `_render_and_send` 的排行榜逻辑需要均值排序）。"""
    left_avg = left.b30_average
    right_avg = right.b30_average
    winner = ""
    if left_avg > right_avg:
        winner = "left"
    elif right_avg > left_avg:
        winner = "right"
    return {
        "left": {"nickname": left.nickname, "rks": round(left.rks, 4), "b30_average": round(left_avg, 4)},
        "right": {"nickname": right.nickname, "rks": round(right.rks, 4), "b30_average": round(right_avg, 4)},
        "rks_delta": round(left.rks - right.rks, 4),
        "b30_delta": round(left_avg - right_avg, 4),
        "winner": winner,
    }


__all__ = [
    "ACC_FC",
    "ACC_PHI",
    "CHALLENGE_RANK_THRESHOLDS",
    "ChartRecord",
    "PERFECT_SCORE",
    "PlayerView",
    "build_record_index",
    "build_records",
    "challenge_rank_color",
    "clean_nickname",
    "compare_players",
    "extract_save",
    "pick_nickname",
    "pick_player_id",
]
