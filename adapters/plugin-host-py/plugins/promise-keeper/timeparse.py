"""中文时间表达解析（纯标准库，不引 dateparser）。

# 原插件怎么做的

`astrbot_plugin_promise_keeper` 用 ``dateparser.parse(text, settings={"PREFER_DATES_FROM": "future"})``，
一行搞定「明天下午三点」「下周五」「3 天后」。零第三方依赖的约束下没有 dateparser，
所以这里手写一个**够用的子集**。

# 支持什么（明确边界）

| 形式 | 例子 | 结果 |
|---|---|---|
| 「N 秒/分钟/小时/天/周/月 后」 | `3天后`、`半小时后` | now + N 单位 |
| 「明天/后天/大后天」+ 可选时刻 | `明天下午3点` | 次日 15:00 |
| 「今天/今晚」+ 可选时刻 | `今晚8点半` | 今日 20:30 |
| 「下周X」「这周X」「周X」 | `下周五`、`周三` | 最近的该星期 |
| 「N 月 N 号/日」+ 可选时刻 | `3月15日 14:00` | 今年（已过则明年） |
| 纯时刻 | `18点`、`下午三点` | 今日，已过则明日 |
| 绝对 ISO | `2026-03-15 14:00` | 原样 |

# 不支持什么（也明确说）

- 「过两天」「月底」「年底」这类模糊表达 → 返回 ``None``（当成"没定时间"）
- 时区：全部按**本地时区**算。原插件用 ``datetime.now().timestamp()``，同口径。
- 农历、节假日。

``parse_due`` 返回 ``(timestamp, matched_text)`` 或 ``None``。``timestamp`` 是
unix 秒（与原插件的 ``due_timestamp`` 单位一致）。
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta
from typing import Any

#: 中文数字 → 整数。只做到 60，够表达分秒与"半小时"这类。
_CN_DIGITS: dict[str, int] = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}

_WEEKDAY_CN: dict[str, int] = {
    "一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6,
}


def cn_to_int(text: str) -> int | None:
    """``"三"`` → 3，``"十五"`` → 15，``"二十"`` → 20，``"23"`` → 23。

    只处理 0~99：时间表达用不到更大的数，硬要支持三位会让解析变脆。
    """
    raw = (text or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        return int(raw)
    raw = unicodedata.normalize("NFKC", raw)
    if raw.isdigit():
        return int(raw)

    total = 0
    if "十" in raw:
        head, _, tail = raw.partition("十")
        tens = _CN_DIGITS.get(head, None) if head else 1
        if tens is None:
            return None
        ones = _CN_DIGITS.get(tail, 0) if tail else 0
        if ones is None:
            return None
        total = tens * 10 + ones
        return total if 0 <= total <= 99 else None

    for ch in raw:
        digit = _CN_DIGITS.get(ch)
        if digit is None:
            return None
        total = total * 10 + digit
    return total if 0 <= total <= 99 else None


#: 单位 → 秒。``月`` 按 30 天算 —— 模糊单位，只求"大概那个时间"。
_UNIT_SECONDS: dict[str, int] = {
    "秒": 1, "秒钟": 1, "s": 1,
    "分": 60, "分钟": 60, "min": 60,
    "小时": 3600, "时": 3600, "h": 3600,
    "天": 86400, "日": 86400, "d": 86400,
    "周": 604800, "星期": 604800, "礼拜": 604800, "w": 604800,
    "月": 2592000, "个月": 2592000,
}

_RELATIVE = re.compile(
    r"(?P<num>\d+|[零〇一二两三四五六七八九十]+)?\s*"
    r"(?P<half>半)?\s*"
    # 「2**个**小时」「一**个**月」：量词「个」必须吃掉，否则 num 匹配不到，
    # 「2个小时后」会被当成「1小时后」（实测踩过）。
    r"(?:个)?\s*"
    r"(?P<unit>个月|秒钟|分钟|小时|星期|礼拜|秒|分|时|天|日|周|月|s|min|h|d|w)"
    r"\s*(?:之后|以后|后|内)"
)

_DAY_WORD = re.compile(r"(?P<word>大后天|大前天|后天|明天|今天|今晚|今早|明早|明晚|昨天|前天)")

_CLOCK = re.compile(
    r"(?P<period>凌晨|早上|早晨|上午|中午|下午|傍晚|晚上|夜里|半夜)?\s*"
    r"(?P<hour>\d{1,2}|[零〇一二两三四五六七八九十]{1,3})\s*"
    r"(?:[:：点時时])\s*"
    r"(?:(?P<minute>\d{1,2}|[零〇一二两三四五六七八九十]{1,3})\s*分?)?"
    r"\s*(?P<half>半)?"
)

_WEEKDAY = re.compile(r"(?P<which>下下|下|这|本|上)?\s*(?:周|星期|礼拜)(?P<day>[一二三四五六日天])")

_MONTH_DAY = re.compile(
    r"(?P<month>\d{1,2}|[一二三四五六七八九十]{1,2})\s*月\s*"
    r"(?P<day>\d{1,2}|[一二三四五六七八九十]{1,3})\s*[号日]"
)

_ISO = re.compile(r"(?P<y>\d{4})-(?P<m>\d{1,2})-(?P<d>\d{1,2})(?:[ T](?P<H>\d{1,2}):(?P<M>\d{2}))?")

#: 明确表示"没有时间"的说法。命中就返回 None，别去猜。
_NO_TIME = re.compile(r"没有|没定|不确定|以后再说|看情况|none", re.I)


def _inject_period(clock: re.Match[str], day_word: str) -> re.Match[str]:
    """日词里的「晚/早」补进时刻的时段组。

    ``今晚8点半`` 里时钟匹配到的是 ``8点半``（period 为空），单看它会被理解成
    早上 8 点。日词已经说了「晚」，就得补成 ``晚上``。

    ``re.Match`` 不可改，所以这里用同样的 groupdict 重新造一个可用的替身。
    """
    implied = ""
    if day_word in ("今晚", "明晚"):
        implied = "晚上"
    elif day_word in ("今早", "明早"):
        implied = "早上"
    if not implied or (clock.group("period") or "").strip():
        return clock
    hour = cn_to_int(clock.group("hour") or "")
    if hour is None or hour > 12:
        return clock  # 「今晚 20 点」已经用 24 小时制表达，不用补

    class _Patched:
        def __init__(self, inner: re.Match[str], period: str) -> None:
            self._inner = inner
            self._period = period

        def group(self, key: str | int = 0) -> str | None:
            if key == "period":
                return self._period
            return self._inner.group(key)

    return _Patched(clock, implied)  # type: ignore[return-value]


def _apply_clock(base: datetime, clock: re.Match[str] | None) -> datetime:
    """把"下午3点半"这种时刻应用到 ``base`` 上。"""
    if clock is None:
        return base
    hour = cn_to_int(clock.group("hour") or "")
    if hour is None or not (0 <= hour <= 24):
        return base
    minute = cn_to_int(clock.group("minute") or "") if clock.group("minute") else 0
    if minute is None or not (0 <= minute < 60):
        minute = 0
    if clock.group("half"):
        minute = 30

    period = (clock.group("period") or "").strip()
    if period in ("下午", "傍晚", "晚上", "夜里") and hour < 12:
        hour += 12
    elif period == "中午" and hour < 11:
        hour += 12
    elif period == "半夜" and hour == 12:
        hour = 0
    elif period in ("凌晨",) and hour == 12:
        hour = 0

    hour = min(hour, 23)
    return base.replace(hour=hour, minute=minute, second=0, microsecond=0)


def parse_due(
    text: str,
    *,
    now: datetime | None = None,
    max_days: int = 365,
) -> dict[str, Any] | None:
    """解析一句中文时间表达。返回 ``{timestamp, iso, matched, kind}`` 或 ``None``。

    ``None`` 的两种含义都合法：**没有时间表达**，或**时间表达太模糊**
    （「过两天」「月底」）。调用方据此决定"只记不提醒"。
    """
    raw = (text or "").strip()
    if not raw or _NO_TIME.search(raw):
        return None
    base = now or datetime.now()

    # 1) 绝对 ISO 优先（最不含糊）
    m = _ISO.search(raw)
    if m:
        try:
            moment = datetime(
                int(m.group("y")),
                int(m.group("m")),
                int(m.group("d")),
                int(m.group("H") or 0),
                int(m.group("M") or 0),
            )
        except ValueError:
            moment = None
        if moment is not None:
            return _result(moment, m.group(0), "iso")

    # 2) 相对量：「3天后」「半小时后」
    m = _RELATIVE.search(raw)
    if m:
        unit = m.group("unit")
        unit_seconds = _UNIT_SECONDS.get(unit)
        if unit_seconds:
            number = cn_to_int(m.group("num") or "") if m.group("num") else None
            if number is None and m.group("half"):
                number = 0.5
            if number is None:
                number = 1
            seconds = int(unit_seconds * float(number))
            if seconds > 0:
                moment = base + timedelta(seconds=seconds)
                return _result(moment, m.group(0), "relative", max_days=max_days)

    # 3) 月日
    m = _MONTH_DAY.search(raw)
    if m:
        month = cn_to_int(m.group("month"))
        day = cn_to_int(m.group("day"))
        if month and day and 1 <= month <= 12 and 1 <= day <= 31:
            year = base.year
            for candidate_year in (year, year + 1):
                try:
                    moment = datetime(candidate_year, month, day)
                except ValueError:
                    continue
                moment = _apply_clock(moment, _CLOCK.search(raw))
                if moment >= base:
                    return _result(moment, m.group(0), "month_day", max_days=max_days)

    # 4) 星期
    m = _WEEKDAY.search(raw)
    if m:
        target = _WEEKDAY_CN.get(m.group("day") or "")
        if target is not None:
            which = (m.group("which") or "").strip()
            delta = (target - base.weekday()) % 7
            if which in ("下", "下下"):
                delta += 7 if which == "下" else 14
                if delta == 0:
                    delta = 7
            elif which in ("上",):
                delta -= 7
            elif delta == 0:
                delta = 7  # 「周三」说在周三这天 → 指下一个周三
            moment = _apply_clock(
                (base + timedelta(days=delta)).replace(hour=9, minute=0, second=0, microsecond=0),
                _CLOCK.search(raw),
            )
            return _result(moment, m.group(0), "weekday", max_days=max_days)

    # 5) 日词 + 可选时刻
    m = _DAY_WORD.search(raw)
    if m:
        word = m.group("word")
        offsets = {
            "大前天": -3, "前天": -2, "昨天": -1,
            "今天": 0, "今晚": 0, "今早": 0,
            "明天": 1, "明早": 1, "明晚": 1,
            "后天": 2, "大后天": 3,
        }
        delta = offsets.get(word, 0)
        default_hour = 9
        if word == "今晚":
            default_hour = 20
        elif word == "明晚":
            default_hour = 20
        moment = (base + timedelta(days=delta)).replace(
            hour=default_hour, minute=0, second=0, microsecond=0
        )
        clock = _CLOCK.search(raw)
        if clock is not None:
            # 「今晚8点半」里的「晚」既是日词也是时刻的时段前缀。
            # 只把 day_word 里的「晚/早」当日期偏移，时段交给 _apply_clock 时，
            # 「8点」会被当成早上 8 点 —— 必须把日词隐含的时段也补进去。
            clock = _inject_period(clock, word)
        moment = _apply_clock(moment, clock)
        if moment <= base and delta == 0:
            moment += timedelta(days=1)  # 「今天 8 点」而现在已经 10 点 → 明早
        return _result(moment, m.group(0), "day_word", max_days=max_days)

    # 6) 裸时刻：「18点」「下午三点」
    m = _CLOCK.search(raw)
    if m:
        moment = _apply_clock(base.replace(second=0, microsecond=0), m)
        if moment <= base:
            moment += timedelta(days=1)
        return _result(moment, m.group(0), "clock", max_days=max_days)

    return None


def _result(
    moment: datetime,
    matched: str,
    kind: str,
    *,
    max_days: int | None = None,
) -> dict[str, Any] | None:
    """收口：超出 ``max_days`` 的时间当成没定（防「十年后」这种解析事故）。"""
    if max_days is not None:
        limit = timedelta(days=max_days)
        if moment - datetime.now() > limit:
            return None
    return {
        "timestamp": moment.timestamp(),
        "iso": moment.isoformat(timespec="seconds"),
        "matched": matched.strip(),
        "kind": kind,
    }


def format_ts(value: float | int | None) -> str:
    """把 unix 秒渲染成 ``MM-DD HH:MM``。0/None 返回空串。"""
    try:
        stamp = float(value or 0)
    except (TypeError, ValueError):
        return ""
    if stamp <= 0:
        return ""
    try:
        return datetime.fromtimestamp(stamp).strftime("%m-%d %H:%M")
    except (OSError, ValueError, OverflowError):  # pragma: no cover
        return ""


def describe_remaining(due_ts: float | int, *, now: float | None = None) -> str:
    """「还有 3 小时」/「已经过了 2 天」。给人看的相对时间。"""
    try:
        due = float(due_ts or 0)
    except (TypeError, ValueError):
        return ""
    if due <= 0:
        return ""
    current = float(now if now is not None else datetime.now().timestamp())
    delta = due - current
    past = delta < 0
    seconds = abs(int(delta))

    if seconds < 60:
        value, unit = seconds, "秒"
    elif seconds < 3600:
        value, unit = seconds // 60, "分钟"
    elif seconds < 86400:
        value, unit = seconds // 3600, "小时"
    else:
        value, unit = seconds // 86400, "天"
    return f"已过 {value} {unit}" if past else f"还有 {value} {unit}"
