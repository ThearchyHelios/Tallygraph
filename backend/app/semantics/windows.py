"""Translate business period keys into inclusive query windows, once per read."""
from __future__ import annotations

from calendar import monthrange
from datetime import date, timedelta


def settled_cron(grain: str, hour: int = 8, minute: int = 0) -> str:
    day_fields = {"week": "* * 1", "month": "1 * *"}.get(grain, "* * *")
    return f"{minute} {hour} {day_fields}"


def period_days(key: str, grain: str) -> tuple[date, date]:
    if grain == "month":
        first = date.fromisoformat(key + "-01")
        return first, first.replace(day=monthrange(first.year, first.month)[1])
    first = date.fromisoformat(key)
    if grain == "week":
        if first.weekday():
            raise ValueError("周统计请使用周一的日期。")
        return first, first + timedelta(days=6)
    return first, first


def period_lag(base: str, target: str, grain: str) -> int:
    first, _ = period_days(base, grain)
    last, _ = period_days(target, grain)
    if grain == "month":
        return (last.year - first.year) * 12 + last.month - first.month
    return (last - first).days // (7 if grain == "week" else 1)


def history_start(first: date, grain: str, days: int, lookback: int) -> date:
    """Do not include a partial earliest bucket in a baseline."""
    if grain == "month":
        offset = first.year * 12 + first.month - 1 - max(lookback, (days + 27) // 28)
        return date(offset // 12, offset % 12 + 1, 1)
    if grain == "week":
        return first - timedelta(weeks=max(lookback, (days + 6) // 7))
    return first - timedelta(days=days)


def replay_periods(first: date, last: date, grain: str) -> list[str]:
    keys = []
    cursor = first
    while cursor <= last:
        keys.append(cursor.isoformat()[:7] if grain == "month" else cursor.isoformat())
        if grain == "month":
            cursor = (cursor + timedelta(days=32)).replace(day=1)
        else:
            cursor += timedelta(days=7 if grain == "week" else 1)
    return keys


def calendar_category(tag: str | None) -> str:
    # Unlabelled days are regular. Retain original tags in evidence.
    value = (tag or "").strip().casefold()
    from app.domain_packs.manifests import REGULAR_CALENDAR_TAGS
    return "normal" if value in REGULAR_CALENDAR_TAGS else value
