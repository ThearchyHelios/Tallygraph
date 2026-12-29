"""Resolve civil times explicitly. A nonexistent local time is never silently shifted."""
from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from ..contracts import Json, Period, Refusal, require
from ..tsm.binding import Calendar, TimeKind


def localize(t: datetime, cal: Calendar) -> datetime:
    zone = ZoneInfo(cal.zone)
    if t.tzinfo:
        return t.astimezone(zone)
    local = t.replace(tzinfo=zone, fold=0)
    require(local.utcoffset() == local.replace(fold=1).utcoffset()
            and local.astimezone(UTC).astimezone(zone).replace(tzinfo=None) == t,
            "ambiguous_time", "本地时刻存在跳时或重复，请提供带时区偏移的发生时刻。")
    return local


def native_instant(dialect: str, physical: str) -> bool:
    """Whether a native column represents an instant independently of the business zone."""
    declared = physical.upper()
    return (dialect == "mysql" and declared.startswith("TIMESTAMP")
            or dialect == "postgres" and ("WITH TIME ZONE" in declared or declared.startswith("TIMESTAMPTZ")))


def native_boundary(at: datetime, cal: Calendar, dialect: str, physical: str) -> datetime:
    """Bind an absolute cutoff in the native column's comparison domain."""
    if physical and dialect in {"postgres", "mysql"} and not native_instant(dialect, physical):
        return localize(at, cal).replace(tzinfo=None)
    utc = at.astimezone(UTC)
    return utc if dialect == "postgres" else utc.replace(tzinfo=None)


def native_key(value: Any, cal: Calendar, dialect: str, physical: str) -> str:
    # Only MySQL TIMESTAMP uses the verified UTC session to return a naive
    # datetime. PostgreSQL TIMESTAMP WITHOUT TIME ZONE and DATETIME are wall
    # times. SQLite ISO strings carry their own offset when one is present.
    absolute = native_instant(dialect, physical)
    if absolute and dialect == "mysql" and isinstance(value, datetime) and value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return instant_key(value, cal, offset=absolute)


# Calendar cuts have microsecond resolution. Floor (never round up) the fractional
# tail so that 23:59:59.999999999 stays on the correct side of a business cut.
_ISO_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}"
                       r"(?::[0-9]{2}(?:\.[0-9]{1,9})?)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?")


def instant(value: Any, cal: Calendar, *, kind: TimeKind | None = None, offset: bool = False) -> datetime:
    try:
        if isinstance(value, datetime):
            t = value
        else:
            require(isinstance(value, str) and _ISO_TIME.fullmatch(value) and not value.endswith("-00:00"),
                    "bad_instant", "发生时刻须有完整日期和时间，精度最多为纳秒。")
            t = datetime.fromisoformat(re.sub(r"(\.\d{6})\d{1,3}", r"\1", value))
        require(not (offset or kind == "instant") or t.utcoffset() is not None,
                "offset_required", "实际时刻列缺少时区偏移。")
        require(kind != "local_time" or t.tzinfo is None,
                "unexpected_offset", "本地墙钟列不能带偏移，请声明按实际时刻换算。")
        return localize(t, cal).astimezone(UTC)
    except (TypeError, ValueError, OverflowError):
        raise Refusal("bad_instant", "无法还原来源时刻。请核对时区和时间映射。") from None


def cut(day: date, cal: Calendar) -> datetime:
    return localize(datetime.combine(day, cal.exceptions.get(day, cal.cutoff)), cal)


def instant_key(value: Any, cal: Calendar, *, offset=False) -> str:
    """Fixed-width UTC for SQLite comparisons at a knowledge/closure boundary."""
    at = instant(value, cal, offset=offset)
    fraction = re.search(r"\.(\d{1,9})", value) if isinstance(value, str) else None
    nanos = fraction[1].ljust(9, "0")[6:] if fraction else "000"
    return at.replace(tzinfo=None).isoformat(timespec="microseconds") + nanos + "Z"


def resolve(period: Period, cal: Calendar) -> Json:
    closed = None if not cal.closed_through else period.end - timedelta(days=1) <= cal.closed_through
    require(not cal.require_closed or closed, "not_closed", "该期间尚未确认闭账。")
    start, end = cut(period.start, cal), cut(period.end, cal)
    # A gap or fold at an interior boundary is just as material as one at an endpoint.
    previous = start.astimezone(UTC)
    for n in range(1, period.days + 1):
        current = cut(period.start + timedelta(days=n), cal).astimezone(UTC)
        require(previous < current, "calendar_overlap", "业务日必须对应非空、递增的实际时间区间。")
        previous = current
    seconds = int((end.astimezone(UTC) - start.astimezone(UTC)).total_seconds())
    exceptions = {day.isoformat(): t.isoformat() for day, t in cal.exceptions.items()
                  if period.start <= day <= period.end}
    return {**period.wire(), "from": start.isoformat(), "until": end.isoformat(),
            "zone": cal.zone, "cutoff": cal.cutoff.isoformat(), "exceptions": exceptions,
            "seconds": seconds, "closed": closed, "days": period.days}


def locate(raw: Any, kind: str, cal: Calendar) -> tuple[date, datetime]:
    if kind == "business_date":
        try:
            # Date columns must be dates. Never trim a real timestamp into a date.
            day = date.fromisoformat(str(raw))
            if day.isoformat() != str(raw):
                raise ValueError
        except (ValueError, TypeError):
            raise Refusal("bad_business_date", "业务日期列须为日期，时间戳请声明发生时刻。") from None
        return day, cut(day, cal).astimezone(UTC)
    require(kind in {"local_time", "instant"} and "zone" in cal.model_fields_set,
            "clock_required", "请明确时间戳转换方式与业务日历时区。")
    t = instant(raw, cal, kind=kind)
    return business_day(t, cal), t


def business_day(t: datetime, cal: Calendar) -> date:
    """Project an instant through the same cutoff (including exceptions) as fact clocks."""
    require(t.utcoffset() is not None, "offset_required", "实际时刻列缺少时区偏移。")
    try:
        day = t.astimezone(ZoneInfo(cal.zone)).date()
        if t.astimezone(UTC) < cut(day, cal).astimezone(UTC):
            day -= timedelta(days=1)
        return day
    except (ValueError, OverflowError):
        raise Refusal("bad_instant", "发生时刻超出可核对的日历范围。") from None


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
