"""Event-time intersection and knowledge-time visibility are applied independently."""
from __future__ import annotations

from datetime import datetime

from ..contracts import Json, digest, require
from ..tsm.binding import Calendar, EvidenceBinding
from .calendar import instant


def select_events(raw: dict[str, list[Json]], bindings: dict[str, EvidenceBinding], *, start: datetime,
                  end: datetime, cutoff: datetime, subject: str, calendar: Calendar) -> list[Json]:
    items = []
    for name, records in raw.items():
        link = bindings[name]
        for source in records:
            row = source["row"]
            if str(row[link.subject]) != subject:
                continue
            known_at = instant(row[link.known_at], calendar)
            if known_at > cutoff:
                continue
            a, b = instant(row[link.start], calendar), instant(row[link.end], calendar)
            require(a < b, "event_duration", "事件结束不晚于开始，无法核算暴露时间。")
            a, b = max(a, start), min(b, end, cutoff)
            if a >= b:
                continue
            require(row[link.event_id] is not None and row[link.status] is not None
                    and (not link.asset or row[link.asset] is not None), "missing_event_id", "取证材料缺少事件身份或状态。")
            items.append({"id": str(row[link.event_id]), "source": link.source_id,
                          "asset": str(row[link.asset]) if link.asset else subject,
                          "status": str(row[link.status]), "known_at": known_at.isoformat(),
                          "start": a.isoformat(), "end": b.isoformat(),
                          "origin": digest(str(row[link.origin])) if link.origin and row[link.origin] else link.source_id,
                          "coordinate": [source["query_id"], source["index"]]})
            require(len(items) <= 10000, "investigation_budget", "匹配事件过多，请收窄对象或窗口。")
    return items
