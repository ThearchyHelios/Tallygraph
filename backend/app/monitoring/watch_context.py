"""Resolve authorized check, publication and draft rules on the server."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models_metrics import SemanticMetric
from app.db.models_modeling import ModelingCandidate, ModelingPublishSnapshot, ModelingWorkspace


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
            "timezone": str(settings.get("timezone") or "Asia/Shanghai"), "rule": rule}


async def published_watch_context(session: AsyncSession, metric: SemanticMetric) -> dict[str, Any]:
    """Use the last published candidate for the same owner and source, never its pending edits."""
    workspace = metric.owner_workspace_id
    if not workspace:
        return {}
    candidate = await session.scalar(
        select(ModelingCandidate).where(
            ModelingCandidate.workspace_id == workspace,
            ModelingCandidate.kind == "metric", ModelingCandidate.target_ref == metric.key,
            ModelingCandidate.status == "published",
        ).order_by(ModelingCandidate.updated_at.desc(), ModelingCandidate.id.desc()).limit(1)
    )
    if candidate is None:
        return {}
    payload = candidate.baseline_payload or candidate.payload or {}
    technical = payload.get("technical") or {}
    source = technical.get("source_id") or payload.get("source_id")
    if source and source != metric.source_id:
        return {}
    spec = technical.get("reconcile_spec") or {}
    snap = await session.scalar(
        select(ModelingPublishSnapshot).where(
            ModelingPublishSnapshot.workspace_id == workspace,
            ModelingPublishSnapshot.status == "committed",
            ModelingPublishSnapshot.action == "publish",
        ).order_by(ModelingPublishSnapshot.snapshot_version.desc()).limit(1)
    )
    settings = (snap.applied_summary or {}).get("effective_business_settings") if snap else None
    if settings is None:
        # Backwards compatibility with publications preceding calendar snapshots.
        ws = await session.get(ModelingWorkspace, workspace)
        settings = (ws.last_analysis_summary or {}).get("business_settings") if ws and ws.status == "published" else {}
    result = calendar_defaults(settings or {})
    if isinstance(spec, Mapping) and spec.get("fact_table"):
        result["reconcile_spec"] = dict(spec)
    return result


def merge_watch_config(defaults: Mapping[str, Any], edits: Mapping[str, Any]) -> dict[str, Any]:
    """The form edits thresholds independently from date policy. Keep both."""
    if (defaults.get("metric_key") and edits.get("metric_key")
            and edits["metric_key"] != defaults["metric_key"]):
        # A different metric starts its own source, scope and calendar policy.
        defaults = {k: v for k, v in defaults.items() if k in {"schedule", "budget", "notifications"}}
    merged = {**defaults, **edits}
    if defaults.get("rule"):
        merged["rule"] = {**defaults["rule"], **(edits.get("rule") or {})}
    if defaults.get("calendar_tags"):
        merged["calendar_tags"] = {**defaults["calendar_tags"], **(edits.get("calendar_tags") or {})}
    if defaults.get("reconcile_spec") and not edits.get("reconcile_spec"):
        merged["reconcile_spec"] = dict(defaults["reconcile_spec"])
    return merged


def from_check(report: Mapping[str, Any], edits: Mapping[str, Any]) -> dict[str, Any]:
    context = report.get("verification_context") or {}
    defaults = {
        "metric_key": report["metric_key"], "scope": report.get("scope") or {},
        "grain": report.get("time_grain") or "day",
        "timezone": context.get("timezone") or report.get("timezone") or "Asia/Shanghai",
        "calendar_ref": context.get("calendar_ref") or "",
        "calendar_tags": context.get("calendar_tags") or {},
        "rule": context.get("calendar_rule") or {},
        "require_verified_trust": bool(context.get("require_verified_trust")),
    }
    merged = merge_watch_config(defaults, edits)
    # Never let a client-supplied spec override the run's verification policy.
    merged.pop("reconcile_spec", None)
    if (context.get("reconcile_spec") or {}).get("fact_table"):
        merged["reconcile_spec"] = dict(context["reconcile_spec"])
    return merged
