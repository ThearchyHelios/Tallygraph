"""Resolve a live incident and report on every use. Never trust a cached source projection."""
from __future__ import annotations

from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.api.coded import CodedHTTPException
from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.db.models_monitoring import (
    MetricIncident, MetricIncidentEvent, MetricObservation, MetricWatch, MetricWatchVersion,
)
from app.db.models_monitoring_cases import CaseRevision
from app.monitoring.diagnose import authorize_diagnosis_access
from app.monitoring.projection import resolve_report
from app.monitoring.quality import _canonical_sha256 as fingerprint
from app.monitoring.worker import _resolve_watch_principal


def invisible() -> CodedHTTPException:
    return CodedHTTPException(404, "找不到可用的复核记录或来源。", "not_visible")


def conflict() -> CodedHTTPException:
    return CodedHTTPException(409, "来源或修订已变更，请刷新后重选。", "revision_conflict")


def identity(principal: deps.Principal) -> str:
    if deps.auth_mode() == "off" and principal.mode == "off":
        return "local"
    if not principal.verified or not principal.user_id or not principal.at_least("builder"):
        raise invisible()
    return "account:" + principal.user_id


# A manual check seals default calendar fields as None. A watch saves the
# same defaults as empty strings and dictionaries. Never collapse a named calendar.
_EMPTY_CALENDARS = {fingerprint([ref, rule, tags]) for ref in (None, "")
                    for rule in (None, {}) for tags in (None, {})}


def binding_keys(metric, ctx):
    binding = {key: ctx[key] for key in ("metric_key", "metric_version", "scope", "definition_hash", "time_grain")}
    calendar = ctx["calendar_revision"]
    return (fingerprint([ctx["boundary_id"], metric.id]),
            fingerprint([binding, ctx["timezone"], None if calendar in _EMPTY_CALENDARS else calendar]))


def timing(report):
    # Compare the lag class only. Raw historical events never become a current tool input.
    rows = (report.get("conclusions") or {}).get("evidenced_associations", [])
    windows = [row.get("event_window") for row in rows if row.get("kind") == "enriched_event"]
    lags = {w.get("lag_periods") for w in windows if isinstance(w, dict) and type(w.get("lag_periods")) is int}
    return sorted(lags)


async def resolve_source(session: AsyncSession, incident_id: str, principal: deps.Principal,
                         *, execution_principal=None,
                         review_run_id: str | None = None) -> tuple[MetricIncident, dict[str, Any]]:
    """Freeze only server-derived references. A label is never a boundary or object key."""
    identity(principal)
    # New reviews target the latest diagnosis. A saved review remains tied to
    # the exact evidence the reviewer saw, even if the breach continues.
    diagnosis = MetricIncident.latest_diagnosis_run_id if review_run_id is None else review_run_id
    query = (
        select(MetricIncident, MetricWatchVersion, MetricObservation, SemanticMetric)
        .join(MetricWatch, MetricIncident.watch_id == MetricWatch.id)
        .join(MetricWatchVersion, MetricWatchVersion.watch_id == MetricWatch.id)
        # A later normal observation can recover the metric without changing the diagnosis.
        .join(MetricIncidentEvent, MetricIncidentEvent.incident_id == MetricIncident.id)
        .join(MetricObservation, MetricObservation.id == MetricIncidentEvent.observation_id)
        .join(SemanticMetric, SemanticMetric.key == MetricWatch.metric_key)
        .join(DataSource, DataSource.id == SemanticMetric.source_id)
        .where(
            MetricIncident.id == incident_id, MetricIncident.state != "retracted",
            MetricIncidentEvent.action == "diagnosed",
            MetricIncidentEvent.diagnosis_run_id == diagnosis,
            MetricWatch.active_version == MetricIncident.watch_version,
            MetricWatchVersion.version == MetricIncident.watch_version,
            MetricWatchVersion.metric_key == MetricIncident.metric_key,
            MetricWatchVersion.metric_key == SemanticMetric.key,
            MetricWatchVersion.metric_version == SemanticMetric.version,
            MetricWatchVersion.source_id == DataSource.id, DataSource.enabled.is_(True),
            SemanticMetric.status == "enabled", MetricObservation.watch_id == MetricWatch.id,
            MetricObservation.version == MetricWatchVersion.version, MetricObservation.is_replay.is_(False),
            MetricObservation.is_superseded.is_(False), MetricObservation.scope_hash == MetricIncident.scope_hash,
            MetricObservation.diagnosis_run_id == diagnosis,
            MetricObservation.diagnosis_status == "completed",
        ).execution_options(populate_existing=True)
    )
    if not principal.at_least("admin"):
        query = query.where((MetricWatch.owner == principal.username)
                            | (MetricWatchVersion.execution_principal_ref == principal.username))
    row = (await session.execute(query)).one_or_none()
    if not row:
        raise invisible()
    inc, version, obs, metric = row
    if any(obs.scope_payload.get(key) != value for key, value in version.scope.items()):
        raise invisible()
    try:
        worker = await _resolve_watch_principal(session, version)
        for actor in (principal, worker, execution_principal):
            if actor is not None:
                await authorize_diagnosis_access(session, metric=metric, principal=actor)
        report, bundle = await resolve_report(session, run_id=obs.diagnosis_run_id, principal=principal, current=True)
        for actor in (worker, execution_principal):
            if isinstance(actor, deps.Principal) and actor != principal:
                await resolve_report(session, run_id=obs.diagnosis_run_id, principal=actor, current=True)
    except (PermissionError, HTTPException):
        raise invisible() from None
    binding = {
        "metric_key": metric.key, "definition_hash": version.definition_hash,
        "metric_version": version.metric_version, "scope": obs.scope_payload, "time_grain": version.grain,
    }
    expected = {**binding, "target_period": obs.period_end, "diagnosis_run_id": obs.diagnosis_run_id}
    if (any(report.get(key) != value for key, value in expected.items())
            or report.get("evidence_status") != "verified" or not report.get("report_revision")):
        raise invisible()
    ctx = bundle["context"]
    if ctx.get("observation_id") != obs.id or ctx.get("watch_id") != version.watch_id:
        raise invisible()
    boundary, compatibility = binding_keys(metric, ctx)
    return inc, {
        **binding, "run_id": obs.diagnosis_run_id, "report_revision": report["report_revision"],
        "incident_id": inc.id, "observation_id": obs.id, "period_end": obs.period_end,
        "direction": inc.direction, "watch_version": version.version, "watch_id": version.watch_id,
        "boundary": boundary, "compatibility": compatibility, "timing": timing(report),
    }


async def check_dependency(session: AsyncSession, case: CaseRevision, principal: deps.Principal,
                           *, execution_principal=None) -> None:
    inc, source = await resolve_source(session, case.incident_id, principal,
                                       review_run_id=case.source.get("run_id"),
                                       execution_principal=execution_principal)
    if source != case.source:
        raise conflict()
    event = await session.get(MetricIncidentEvent, case.review_ref, populate_existing=True)
    if (not event or event.incident_id != inc.id or event.diagnosis_run_id != source["run_id"]
            or event.observation_id != source["observation_id"]):
        raise invisible()
    # Resolving the incident closes the work, but leaves the original field
    # verdict intact. Either way of closing can also flag an invalid source.
    later = await session.execute(select(MetricIncidentEvent.action, MetricIncidentEvent.meta).where(
        MetricIncidentEvent.incident_id == inc.id, MetricIncidentEvent.id != event.id,
        MetricIncidentEvent.created_at >= event.created_at,
        MetricIncidentEvent.action.in_(("confirm", "reject", "reopen", "resolve", "close", "ack")),
    ))
    if any(action not in ("resolve", "close") or meta.get("data_issue_flag") for action, meta in later):
        raise conflict()
