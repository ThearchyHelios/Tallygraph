"""Separate the first continuous warning, alert period and time of discovery.

Read only existing observations and the caller's already authorized report.
An event is dated by its sealed business period, never by parsing a timestamp.
"""
from __future__ import annotations

from datetime import date
from math import isfinite

from sqlalchemy import and_, select

from app.db.models_monitoring import MetricObservation, MetricWatchVersion
from app.monitoring.evaluator import (
    extract_full_calendar_policy,
    is_explicitly_skipped_period,
    resolve_streak_continuity,
)


def _direction(row):
    delta = row.delta_vs_expected
    if delta is None or not isfinite(delta) or delta == 0:
        return "change"
    return "down" if delta < 0 else "up"


def _valid_period(period, grain):
    if not isinstance(period, str):
        return False
    try:
        if grain == "month" and len(period) == 7:
            return date.fromisoformat(period + "-01").isoformat()[:7] == period
        if grain == "week" and "-W" in period:
            return date.fromisoformat(period + "-1").strftime("%G-W%V") == period
        return grain in ("day", "month", "week") and date.fromisoformat(period).isoformat() == period
    except ValueError:
        return False


def _onset(rows):
    trigger = rows[0]
    count = trigger.consecutive_breach_count
    if not 1 <= count <= len(rows):
        return None
    calendar = extract_full_calendar_policy(
        trigger.rule_config, trigger.baseline_config, calendar_ref=trigger.calendar_ref,
        calendar_tags=trigger.calendar_tags,
    )
    calendar.update(grain=trigger.grain, calendar_tags=trigger.calendar_tags)
    for index, row in enumerate(rows[:count]):
        if (row.scope_payload != trigger.scope_payload or row.consecutive_breach_count != count - index
                or row.gate_status != ("warning" if index else "breached")
                or row.breached != (index == 0) or not _valid_period(row.period_end, trigger.grain)
                or row.quality_status not in ("passed", "passed_with_warnings")
                or row.metric_value is None or not isfinite(row.metric_value)
                or _direction(row) != _direction(trigger)
                or is_explicitly_skipped_period(row.period_end, **calendar)):
            return None
        if index:
            following = rows[index - 1].period_end
            if row.period_end >= following or not resolve_streak_continuity(
                prev_period=row.period_end, target_period=following,
                prev_gate_status=row.gate_status, prev_breach=row.consecutive_breach_count,
                prev_recover=0, has_active_incident=False, **calendar,
            ).inherited:
                return None
    return rows[count - 1].period_end


def _later_events(report, incident, trigger, onset):
    if (not report or not onset or not (report.get("supersession") or {}).get("current")
            or report.get("evidence_status") != "verified" or report.get("scope") != trigger.scope_payload
            or report.get("metric_key") != incident["metric_key"] or report.get("time_grain") != trigger.grain
            or (report.get("field_review") or {}).get("incident_id") != incident["id"]):
        return []
    # Only refer to association claims the reader can already see. Row
    # positions are the same ones used by build_facts when sealing event.i.
    refs = {ref for claim in report["verified_claims"] if claim["kind"] == "association"
            for ref in claim["fact_refs"]}
    periods = set()
    for index, row in enumerate(report["conclusions"]["evidenced_associations"]):
        if (f"event.{index}" not in refs or row.get("kind") != "enriched_event"
                or row.get("full_object_scope") != trigger.scope_payload):
            continue
        window = row.get("event_window") or {}
        period = row.get("business_period")
        start, end = window.get("start_period"), window.get("end_period")
        if (window.get("grain") == trigger.grain
                and all(_valid_period(p, trigger.grain) for p in (start, period, end))
                and start <= period <= end
                and onset < period <= report["target_period"]):
            periods.add(period)
    return sorted(periods)


async def incident_timing(session, item, report):
    if item.get("state") == "retracted" or not item.get("first_observation_id"):
        return None
    o, v = MetricObservation, MetricWatchVersion
    # Monitoring rules permit at most 30 consecutive periods. Do not filter
    # invalid readings out of the sequence and accidentally bridge a gap.
    rows = (await session.execute(select(
        o.id, o.scope_payload, o.period_end, o.gate_status, o.quality_status, o.consecutive_breach_count, o.breached,
        o.metric_value, o.delta_vs_expected, v.grain, v.rule_config, v.baseline_config,
        v.calendar_ref, v.calendar_tags,
    ).join(v, and_(v.watch_id == o.watch_id, v.version == o.version)).where(
        o.watch_id == item["watch_id"], o.version == item["watch_version"], v.metric_key == item["metric_key"],
        o.scope_hash == item["scope_hash"], o.is_replay.is_(False), o.is_superseded.is_(False),
        o.period_end <= item["first_period"],
    ).order_by(o.period_end.desc(), o.observed_at.desc()).limit(30))).all()
    if not rows:
        return None
    trigger = rows[0]
    if (trigger.id != item["first_observation_id"] or trigger.period_end != item["first_period"]
            or trigger.gate_status != "breached"):
        return None
    onset = _onset(rows)
    later = _later_events(report, item, trigger, onset)
    direction = _direction(trigger)
    label = {"down": "下降", "up": "上升", "change": "越线"}[direction]
    return {
        "onset_period": onset, "trigger_period": trigger.period_end,
        "first_detected_at": item["opened_at"], "direction": direction,
        "later_event_periods": later,
        "limitation": (f"{onset} 已出现{label}，{later[0]} 记录的事件无法单独解释此前的{label}。"
                       if later else None),
    }
