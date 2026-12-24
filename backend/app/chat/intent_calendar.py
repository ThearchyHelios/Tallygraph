"""Check a model's calendar quotes against the full question and the business day."""
from __future__ import annotations

from datetime import date, timedelta
import re
from typing import TYPE_CHECKING

from app.chat.period import Period, period_reply, resolve_period, without_period

if TYPE_CHECKING:
    from app.chat.intent import Reading
    from app.ledger.semantic import TimeBinding


def published_wording(question: str, reading: Reading, binding: TimeBinding, today: date) -> str | None:
    """Restate one verified day/month for the original published parameter binder."""
    from app.chat import period
    from app.chat.intent import wording

    quote = reading.date_text
    if reading.kind != "lookup" or reading.group or len(reading.metrics) > 1 or not quote:
        return None
    window = verify_calendar(question, today, date_text=quote)
    if not window or not window.start or not window.end or window.grain not in (None, "total"):
        return None
    # On Monday a week to date can look like one day. On January 31 both a
    # quarter and a year to date can look like one month. Keep the requested unit.
    for token in period._TOKEN.finditer(period._normalize(quote)):
        if (token["week"] and not token["weekday"] or token["year"] and not token["month"]
                or token["kind"] and not token["relative_day"]
                and (token["kind"] != "月" or window.start == window.end)):
            return None
    if window.start == window.end and "day" in binding.periods:
        stamp = window.start.isoformat()
    elif ("month" in binding.periods and window.start.day == 1 and window.start.month == window.end.month
          and window.start.year == window.end.year and (window.end + timedelta(days=1)).day == 1):
        stamp = window.start.isoformat()[:7]
    else:
        return None
    # Leave every non-calendar constraint for semantic.bind and the exact-name check.
    return wording(question.replace(quote, " " + stamp + " ", 1))


def verify_calendar(question: str, today: date, *, date_text: str = "", grain_text: str = "",
                    existing: Period | None = None) -> Period | None:
    """Return only an independently reproducible window, never model-supplied dates.

    Quotes may omit the date or grouping. In that case the complete question still
    determines the omitted constraint. None means to retain the usual calendar
    handling, including pending clarifications and multi-period analysis.
    """
    if not (date_text or grain_text) or (existing and existing.reason):
        return None
    remaining = question
    for quote in (date_text, grain_text):
        if quote:
            if quote.strip() != quote or question.count(quote) != 1 or quote not in remaining:
                return None
            remaining = remaining.replace(quote, "\ufffc", 1)

    whole = resolve_period(question, today)
    if whole.reason or whole == Period():
        return None
    if existing and any((existing.start and existing.start != whole.start,
                         existing.end and existing.end != whole.end,
                         existing.grain and existing.grain != whole.grain)):
        return None

    if date_text:
        quoted = resolve_period(date_text, today)
        if (not quoted.start or not quoted.end or quoted.reason or quoted.grain
                or (quoted.start, quoted.end) != (whole.start, whole.end)):
            return None
        # A quote cannot swallow an object or omit e.g. the year just because
        # the implied date happens to coincide with the explicit one today.
        if re.sub(r"开始|截至|截止|为止|起|的|内|从|自|至|到|[\s,.。()~-]", "", without_period(date_text)):
            return None
        rest = resolve_period(remaining, today)
        if rest.start or rest.end or rest.reason:
            return None

    if grain_text:
        quoted = resolve_period(grain_text, today)
        if not quoted.grain or quoted != Period(grain=whole.grain):
            return None
        if not period_reply(grain_text) and not re.fullmatch(r"(?:一共|总共|累计)?(?:是|有)?(?:多少)?", grain_text):
            return None
    return whole
