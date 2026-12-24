"""Published metric business time and reconciliation settings shared by all consumers."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models_metrics import SemanticMetric
from app.db.models_modeling import ModelingCandidate, ModelingPublishSnapshot, ModelingWorkspace


ZONE = ZoneInfo("Asia/Shanghai")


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
    calendar = str(settings.get("calendar_ref") or "standard_daily")
    days = list(settings.get("non_working_days") or [])
    dates = list(settings.get("non_working_dates") or [])
    rule = {
        "skip_weekends": calendar == "workdays_mon_fri" or {"sat", "sun"} <= {d.lower() for d in days},
        "non_working_days": days, "non_working_dates": dates,
        "skip_calendar_tags": ["non_working_day", "holiday", "planned_shutdown"],
        "business_day_cutoff_hour": int(settings.get("business_day_cutoff_hour") or 0),
    }
    if settings.get("shift_mode"):
        rule["shift_mode"] = settings["shift_mode"]
    return {"calendar_ref": calendar, "calendar_tags": {day: "non_working_day" for day in dates},
            "timezone": str(settings.get("timezone") or ZONE.key), "rule": rule}


async def published_context(session: AsyncSession, metric: SemanticMetric) -> dict[str, Any]:
    """Use the last published candidate for the same owner and source, never its pending edits."""
    workspace = metric.owner_workspace_id
    if not workspace:
        return {}
    candidate = await session.scalar(
        select(ModelingCandidate).where(
            ModelingCandidate.workspace_id == workspace,
            ModelingCandidate.kind == "metric", ModelingCandidate.target_ref == metric.key,
            ModelingCandidate.status.in_(("published", "confirmed", "verified")),
        ).order_by((ModelingCandidate.status == "published").desc(),
                   ModelingCandidate.updated_at.desc(), ModelingCandidate.id.desc()).limit(1)
    )
    if candidate is None:
        return {}
    # Accepting an edit changes the candidate's status before the published
    # metric changes. Only its previous publication may be used here.
    pending = candidate.status != "published"
    payload = candidate.baseline_payload or ({} if pending else candidate.payload or {})
    technical = payload.get("technical") or {}
    source = technical.get("source_id") or payload.get("source_id")
    if source and source != metric.source_id:
        return {}
    if pending and (not source or technical.get("table_name") != metric.table_name):
        return {}
    spec = technical.get("reconcile_spec") or {}
    snap = await session.scalar(
        select(ModelingPublishSnapshot).where(
            ModelingPublishSnapshot.workspace_id == workspace,
            ModelingPublishSnapshot.status == "committed",
            ModelingPublishSnapshot.action == "publish",
        ).order_by(ModelingPublishSnapshot.snapshot_version.desc()).limit(1)
    )
    if pending and snap is None:
        return {}
    settings = (snap.applied_summary or {}).get("effective_business_settings") if snap else None
    if settings is None:
        # Backwards compatibility with publications preceding calendar snapshots.
        ws = await session.get(ModelingWorkspace, workspace)
        settings = (ws.last_analysis_summary or {}).get("business_settings") if ws and ws.status == "published" else {}
    result = calendar_defaults(settings or {})
    if isinstance(spec, Mapping) and spec.get("fact_table"):
        result["reconcile_spec"] = dict(spec)
    return result
