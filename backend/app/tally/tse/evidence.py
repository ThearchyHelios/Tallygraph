"""Distinct clocks for event validity, revisions, recording and the investigation."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from ..contracts import Json, digest, require
from ..tsm.binding import Calendar, EvidenceBinding, FactBinding
from ..tsm.model import Fact
from .calendar import cut, instant
from .facts import effective


def coverage(link: EvidenceBinding, calendar: Calendar, start: datetime, end: datetime, cutoff: datetime) -> Json:
    complete = None
    if link.coverage:
        complete = (cut(link.coverage.start, calendar).astimezone(UTC) <= start
                    and cut(link.coverage.end, calendar).astimezone(UTC) >= end)
    matured = cutoff >= end + timedelta(minutes=link.late_minutes) if link.late_minutes is not None else None
    return {"role": link.role, "period": link.coverage.wire() if link.coverage else None,
            "window_covered": complete, "late_minutes": link.late_minutes, "reporting_closed": matured}


def select_events(raw: dict[str, list[Json]], bindings: dict[str, EvidenceBinding], *, start: datetime,
                  end: datetime, cutoff: datetime, subject: str, calendar: Calendar, asset: str | None = None) -> list[Json]:
    items = []
    for name, records in raw.items():
        link = bindings[name]
        # Resolve the full visible event chain BEFORE applying subject, status or
        # event time. A correction can move an event out of any of those sets.
        chain = FactBinding(source_id=link.source_id, table=link.table, date_column=link.start,
                            key=[link.event_id], revision=link.revision, cancelled=link.cancelled,
                            known_at=link.known_at, known_at_kind=link.time_kind)
        fact = Fact(label="调查记录", grain="事件标识", revision="latest" if link.revision else "unique")
        for _, source in effective(records, chain, fact, calendar, cutoff):
            row = source["row"]
            if row[link.subject] is None or str(row[link.subject]) != subject:
                continue
            if asset and (not link.asset or str(row[link.asset]) != asset):
                continue
            if link.accepted and str(row[link.status]) not in link.accepted:
                continue
            known_at = instant(row[link.known_at], calendar, kind=link.time_kind)
            a, b = (instant(row[c], calendar, kind=link.time_kind) for c in (link.start, link.end))
            require(a < b, "event_duration", "事件结束不晚于开始，无法核算暴露时间。")
            a, b = max(a, start), min(b, end, cutoff)
            if a >= b:
                continue
            require(row[link.status] is not None and str(row[link.status]).strip() and
                    (not link.asset or row[link.asset] is not None and str(row[link.asset]).strip()),
                    "missing_event_id", "取证材料缺少事件身份或状态。")
            items.append({"id": str(row[link.event_id]), "source": link.source_id, "role": link.role,
                          "stream": digest([link.source_id, link.table, link.event_id]),
                          "revision": str(row[link.revision]) if link.revision else None,
                          "asset": str(row[link.asset]) if link.asset else subject,
                          "status": str(row[link.status]), "known_at": known_at.isoformat(),
                          "start": a.isoformat(), "end": b.isoformat(),
                          "origin": digest(str(row[link.origin])) if link.origin and row[link.origin] else link.source_id,
                          "coordinate": [source["query_id"], source["index"]]})
            require(len(items) <= 10000, "investigation_budget", "匹配事件过多，请收窄对象或窗口。")
    return items
