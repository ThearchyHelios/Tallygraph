"""Published metric business time and reconciliation settings shared by all consumers."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain_packs.registry import CALENDARS
from app.db.models_metrics import SemanticMetric
from app.db.models_modeling import ModelingCandidate, ModelingPublishSnapshot, ModelingWorkspace


ZONE = ZoneInfo("Asia/Shanghai")
VALID_SHIFT_MODES = frozenset({"none", "single_shift", "two_shift", "three_shift", "continuous_24h", "custom"})
WEEKDAY_ORDER = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def business_day(started_ms: int | None = None, *, timezone: str = ZONE.key, cutoff_hour: int = 0) -> date:
    """Interpret the request instant in local wall time, including DST gaps and folds."""
    zone = ZoneInfo(timezone)
    if not 0 <= cutoff_hour <= 23:
        raise ValueError("业务切日小时无效")
    local = datetime.fromtimestamp(started_ms / 1000, zone) if started_ms is not None else datetime.now(zone)
    return local.date() - timedelta(days=int(local.hour < cutoff_hour))


def calendar_defaults(settings: Mapping[str, Any]) -> dict[str, Any]:
    if not settings:
        return {}
    if not isinstance(settings, Mapping):
        raise ValueError("业务日历格式无效")
    calendar = str(settings.get("calendar_ref") or "standard_daily")
    days = settings.get("non_working_days", [])
    dates = settings.get("non_working_dates", [])
    cutoff = settings.get("business_day_cutoff_hour", 0)
    if (not isinstance(days, list) or not isinstance(dates, list)
            or any(not isinstance(day, str) or day.title() not in WEEKDAY_ORDER for day in days)
            or any(not isinstance(day, str) or date.fromisoformat(day).isoformat() != day for day in dates)
            or type(cutoff) not in (int, str) or not str(cutoff).isdecimal() or not 0 <= int(cutoff) < 24):
        raise ValueError("业务日历中的星期、例外日期或切日时间无效")
    rule = {
        "skip_weekends": calendar == "workdays_mon_fri" or {"sat", "sun"} <= {d.lower() for d in days},
        "non_working_days": list(days), "non_working_dates": list(dates),
        "skip_calendar_tags": ["non_working_day", "holiday", "planned_shutdown"],
        "business_day_cutoff_hour": int(cutoff),
    }
    if settings.get("shift_mode"):
        rule["shift_mode"] = settings["shift_mode"]
    return {"calendar_ref": calendar, "calendar_tags": {day: "non_working_day" for day in dates},
            "timezone": str(settings.get("timezone") or ZONE.key), "rule": rule}


async def published_contexts(
    session: AsyncSession, metrics: Sequence[SemanticMetric],
) -> dict[str, dict[str, Any]]:
    """Load the active workspace rules for a bounded group of authorized metrics in one read.

    A confirmed edit may be waiting for publication. Only its old baseline is valid then.
    Never read the draft or the workspace's pending settings as a replacement.
    """
    contexts = {m.key: {} for m in metrics}
    owners = {(m.owner_workspace_id, m.key): m for m in metrics if m.owner_workspace_id}
    if not owners:
        return contexts
    c, snap = ModelingCandidate, ModelingPublishSnapshot
    ranked = select(c.id, func.row_number().over(
        partition_by=(c.workspace_id, c.target_ref),
        order_by=((c.status == "published").desc(), c.updated_at.desc(), c.id.desc()),
    ).label("position")).where(
        tuple_(c.workspace_id, c.target_ref).in_(owners),
        c.kind == "metric", c.status.in_(("published", "confirmed", "verified")),
    ).subquery()
    latest = select(snap.id).where(
        snap.workspace_id == c.workspace_id, snap.status == "committed", snap.action == "publish",
    ).order_by(snap.snapshot_version.desc(), snap.id.desc()).limit(1).correlate(c).scalar_subquery()
    query = select(c.workspace_id, c.target_ref, c.status, c.baseline_payload, c.payload,
                   snap.id, snap.applied_summary).join(
        ranked, c.id == ranked.c.id
    ).outerjoin(snap, snap.id == latest).where(ranked.c.position == 1)

    legacy = {}
    for workspace, key, status, baseline, draft, publication_id, summary in await session.execute(query):
        metric = owners[workspace, key]
        pending = status != "published"
        payload = baseline or ({} if pending else draft or {})
        technical = payload.get("technical") or {}
        source = technical.get("source_id") or payload.get("source_id")
        if source and source != metric.source_id:
            continue
        if pending and (not source or technical.get("table_name") != metric.table_name or not publication_id):
            continue
        settings = (summary or {}).get("effective_business_settings")
        if settings is None:
            legacy.setdefault(workspace, []).append(key)
        contexts[key] = calendar_defaults(settings or {})
        spec = technical.get("reconcile_spec") or {}
        if isinstance(spec, Mapping) and spec.get("fact_table"):
            contexts[key]["reconcile_spec"] = dict(spec)

    if legacy:
        # Publications predating calendar snapshots have no recorded calendar.
        ws = ModelingWorkspace
        for workspace, summary in await session.execute(select(ws.id, ws.last_analysis_summary).where(
            ws.id.in_(legacy), ws.status == "published",
        )):
            for key in legacy[workspace]:
                contexts[key].update(calendar_defaults((summary or {}).get("business_settings") or {}))
    return contexts


async def published_context(session: AsyncSession, metric: SemanticMetric) -> dict[str, Any]:
    return (await published_contexts(session, [metric]))[metric.key]


class CalendarIssue(ValueError):
    """A group cannot be evaluated under a single verified business calendar."""


def _calendar_identity(context: Mapping[str, Any]) -> tuple:
    rule = context.get("rule") or {}
    zone = context.get("timezone", ZONE.key)
    cutoff = rule.get("business_day_cutoff_hour", 0)
    calendar = context.get("calendar_ref") or "standard_daily"
    shift = rule.get("shift_mode") or "none"
    if calendar not in CALENDARS or shift not in VALID_SHIFT_MODES:
        raise ValueError("业务日历或班次无效")
    business_day(0, timezone=zone, cutoff_hour=cutoff)
    weekdays = {day.lower() for day in rule.get("non_working_days", ())}
    if rule.get("skip_weekends"):
        weekdays.update(("sat", "sun"))
    return (
        zone, cutoff, calendar, shift,
        frozenset(weekdays), frozenset(rule.get("non_working_dates", ())),
    )


def check_calendars(contexts: Sequence[Mapping[str, Any]]) -> None:
    try:
        calendars = {_calendar_identity(context) for context in contexts}
    except (ValueError, TypeError, OverflowError, ZoneInfoNotFoundError) as exc:
        raise CalendarIssue("指标的业务日历、时区或切日时间无效，请联系指标维护者核对。") from exc
    if len(calendars) > 1:
        raise CalendarIssue("指标的时区、切日或业务日历不一致，请先核对工作日、例外日期和班次。")


async def comparable_contexts(
    session: AsyncSession, metrics: Sequence[SemanticMetric],
) -> dict[str, dict[str, Any]]:
    """Require the same published calendar before any component dispatches a query."""
    try:
        contexts = await published_contexts(session, metrics)
    except (ValueError, TypeError, OverflowError) as exc:
        raise CalendarIssue("指标的业务日历、时区或切日时间无效，请联系指标维护者核对。") from exc
    check_calendars(list(contexts.values()))
    return contexts
