"""Resolve civil times explicitly. A nonexistent local time is never silently shifted."""
from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from ..contracts import Json, Period, Refusal, require
from ..tsm.binding import Calendar


def localize(t: datetime, cal: Calendar) -> datetime:
    zone = ZoneInfo(cal.zone)
    if t.tzinfo:
        return t.astimezone(zone)
    local = t.replace(tzinfo=zone)
    require(local.utcoffset() == local.replace(fold=1).utcoffset()
            and local.astimezone(UTC).astimezone(zone).replace(tzinfo=None) == t,
            "ambiguous_time", "本地时刻存在跳时或重复，请提供带时区偏移的发生时刻。")
    return local


def instant(value: Any, cal: Calendar, *, offset: bool = False) -> datetime:
    try:
        t = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        raise Refusal("bad_instant", "无法还原来源时刻。请核对时区和时间映射。") from None
    require(not offset or t.tzinfo, "offset_required", "实际时刻列缺少时区偏移。")
    return localize(t, cal).astimezone(UTC)


def cut(day: date, cal: Calendar) -> datetime:
    return localize(datetime.combine(day, cal.exceptions.get(day, cal.cutoff)), cal)


def resolve(period: Period, cal: Calendar) -> Json:
    closed = None if not cal.closed_through else period.end - timedelta(days=1) <= cal.closed_through
    require(not cal.require_closed or closed, "not_closed", "该期间尚未确认闭账。")
    start, end = cut(period.start, cal), cut(period.end, cal)
    seconds = int((end.astimezone(UTC) - start.astimezone(UTC)).total_seconds())
    return {**period.wire(), "from": start.isoformat(), "until": end.isoformat(),
            "zone": cal.zone, "seconds": seconds, "closed": closed, "days": period.days}


def locate(raw: Any, kind: str, cal: Calendar) -> tuple[date, datetime]:
    if kind == "business_date":
        try:
            # Date columns must be dates. Never trim a real timestamp into a date.
            day = date.fromisoformat(str(raw))
        except (ValueError, TypeError):
            raise Refusal("bad_business_date", "业务日期列须为日期，时间戳请声明发生时刻。") from None
        return day, cut(day, cal).astimezone(UTC)
    t = instant(raw, cal, offset=kind == "instant")
    day = t.astimezone(ZoneInfo(cal.zone)).date()
    if t < cut(day, cal).astimezone(UTC):
        day -= timedelta(days=1)
    return day, t


def shift(day: date, at: datetime, cal: Calendar) -> str:
    starts = []
    for name, clock in cal.shifts.items():
        if clock == cal.cutoff:
            start = cut(day, cal)
        else:
            when = day if clock > cal.cutoff else day + timedelta(days=1)
            start = localize(datetime.combine(when, clock), cal)
        starts.append((start.astimezone(UTC), name))
    begin, end = cut(day, cal).astimezone(UTC), cut(day + timedelta(days=1), cal).astimezone(UTC)
    require(starts and all(begin <= t < end for t, _ in starts) and len({s for s, _ in starts}) == len(starts),
            "calendar_overlap", "班次与当日例外切日冲突。")
    valid = [pair for pair in starts if pair[0] <= at]
    require(valid, "shift_gap", "事件发生时没有已开始的有效班次。")
    return max(valid)[1]
