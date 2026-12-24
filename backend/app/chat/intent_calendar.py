"""Check a model's calendar quotes against the full question and the business day."""
from __future__ import annotations

from datetime import date
import re

from app.chat.period import Period, period_reply, resolve_period, without_period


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
