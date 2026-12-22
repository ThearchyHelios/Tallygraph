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


async def load_report(session, *, run_id, principal):
    from app.monitoring.projection import authorized_report

    return await authorized_report(session, run_id=run_id, principal=principal, current=True)


async def resolve_source(session: AsyncSession, incident_id: str, principal: deps.Principal,
                         *, execution_principal=None) -> tuple[MetricIncident, dict[str, Any]]:
    """Freeze only server-derived references. A label is never a boundary or object key."""
    identity(principal)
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
            MetricIncidentEvent.diagnosis_run_id == MetricIncident.latest_diagnosis_run_id,
            MetricWatch.active_version == MetricIncident.watch_version,
            MetricWatchVersion.version == MetricIncident.watch_version,
            MetricWatchVersion.metric_key == MetricIncident.metric_key,
            MetricWatchVersion.metric_key == SemanticMetric.key,
            MetricWatchVersion.metric_version == SemanticMetric.version,
            MetricWatchVersion.source_id == DataSource.id, DataSource.enabled.is_(True),
            SemanticMetric.status == "enabled", MetricObservation.watch_id == MetricWatch.id,
            MetricObservation.version == MetricWatchVersion.version, MetricObservation.is_replay.is_(False),
            MetricObservation.is_superseded.is_(False), MetricObservation.scope_hash == MetricIncident.scope_hash,
            MetricObservation.diagnosis_run_id == MetricIncident.latest_diagnosis_run_id,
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
        report = await load_report(session, run_id=obs.diagnosis_run_id, principal=principal)
        for actor in (worker, execution_principal):
            if isinstance(actor, deps.Principal) and actor != principal:
                await load_report(session, run_id=obs.diagnosis_run_id, principal=actor)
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
    boundary = fingerprint([metric.source_id, metric.owner_workspace_id, metric.id])
    return inc, {
        **binding, "run_id": obs.diagnosis_run_id, "report_revision": report["report_revision"],
        "incident_id": inc.id, "observation_id": obs.id, "period_end": obs.period_end,
        "direction": inc.direction, "watch_version": version.version, "watch_id": version.watch_id,
        "boundary": boundary, "compatibility": fingerprint([binding, version.timezone, version.calendar_ref]),
    }


async def check_dependency(session: AsyncSession, case: CaseRevision, principal: deps.Principal,
                           *, execution_principal=None) -> None:
    inc, source = await resolve_source(session, case.incident_id, principal, execution_principal=execution_principal)
    if source != case.source:
        raise conflict()
    event = await session.get(MetricIncidentEvent, case.review_ref, populate_existing=True)
    if (not event or event.incident_id != inc.id or event.diagnosis_run_id != source["run_id"]
            or event.observation_id != source["observation_id"]):
        raise invisible()
    superseded = await session.scalar(select(MetricIncidentEvent.id).where(
        MetricIncidentEvent.incident_id == inc.id, MetricIncidentEvent.id != event.id,
        MetricIncidentEvent.created_at >= event.created_at,
        MetricIncidentEvent.action.in_(("confirm", "reject", "reopen", "resolve", "ack")),
    ).limit(1))
    if superseded:
        raise conflict()
