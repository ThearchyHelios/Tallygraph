"""Read-only, offline support snapshot. Never serialize ORM rows or raw errors."""
from __future__ import annotations

import asyncio
from collections import Counter
from datetime import timedelta
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.cluster.version import schema_version, source_fingerprint
from app.core.artifact_store import ArtifactSizeLimit, load_bounded_local
from app.core.config import settings
from app.db.base import utcnow
from app.db.models import Artifact
from app.db.models_modeling import ModelingCandidate, ModelingQuestion
from app.db.models_monitoring import (
    INCIDENT_STATES, OBSERVATION_DIAGNOSIS_STATUSES, OBSERVATION_GATE_STATUSES,
    WATCH_STATES, MetricIncident, MetricObservation, MetricWatch,
)

from app.monitoring.snapshot_advice import findings
from app.monitoring.snapshot_signals import event_stage, report_signals


_FACTOR = (
    "closed", "missing_factor_values", "factor_scope_unverified", "factor_scope_ambiguous_parent",
    "factor_scope_restricted", "factor_rollup_restricted", "no_factor_links", "not_applicable", "unclosed",
)
_MODES = ("deterministic", "ai_assisted", "autonomous")
_REPORT_BYTES = 4 * 1024 * 1024
_REPORT_LIMIT = 20
_OBS_LIMIT = 1000


def _known(value: Any, allowed: tuple[str, ...]) -> str:
    # Even status columns can contain strings from an older build or external source.
    return value if isinstance(value, str) and value in allowed else "other"


def _category(error: str | None) -> str:
    if not error:
        return "none"
    lower = error.lower()
    for key, hints in (
        ("timeout", ("timeout", "timed out", "超时")),
        ("access", ("permission", "forbidden", "unauthorized", "权限", "拒绝", "ora-01017")),
        ("connection", ("connection", "connect failed", "连接", "ora-125", "dpy-600")),
        ("definition", ("definition_hash", "定义指纹", "口径变更")),
    ):
        if any(hint in lower for hint in hints):
            return key
    return "other"


def _report_summary(artifact_id: str, size: int) -> tuple[dict[str, Any], set[str]]:
    # Bounded, local reads only. Never echo source identifiers, narratives or sample rows.
    if type(size) is not int or size < 0:
        return {"status": "unreadable"}, {"unreadable"}
    if size > _REPORT_BYTES:
        return {"status": "size_limit"}, {"size_limit"}
    try:
        report = load_bounded_local(artifact_id, max_bytes=_REPORT_BYTES)
    except ArtifactSizeLimit:
        return {"status": "size_limit"}, {"size_limit"}
    except (OSError, ValueError, RecursionError, OverflowError):
        return {"status": "unreadable"}, {"unreadable"}
    sections = ("factor_decomposition", "conclusions", "fact_card", "attribution_tree",
                "investigation", "ai_runtime", "ai_usage", "reevaluation_audit")
    if not isinstance(report, dict) or any(
        report.get(key) is not None and not isinstance(report[key], dict) for key in sections
    ):
        return {"status": "unreadable"}, {"unreadable"}

    def section(key: str) -> dict[str, Any]:
        obj = report.get(key)
        return obj if isinstance(obj, dict) else {}

    factors = section("factor_decomposition")
    events = section("conclusions").get("evidenced_associations")
    events = events if isinstance(events, list) else []
    evidence = [e for e in events if isinstance(e, dict) and e.get("kind") == "enriched_event"]
    comp_issue_count = max(
        len(issues) if isinstance(issues, list) else 0 for issues in (
            section("fact_card").get("event_completeness_issues"), event_stage(report).get("event_completeness_issues"),
        )
    )
    summary = {
        "status": _known(report.get("status"), ("completed", "blocked_by_data_quality", "failed")),
        "independently_verified": report.get("independently_verified") is True,
        "factor": _known(factors.get("status"), _FACTOR),
        "factor_closed": factors.get("closure_verified") is True,
        "event_count": len(evidence),
        "incomplete_trace_count": sum(
            bool(e.get("trace_degraded")) or not all(e.get(k) for k in ("rule_version", "event_window", "full_object_label"))
            for e in evidence
        ),
        "incomplete_event_evidence_count": comp_issue_count,
        "planner": _known(section("investigation").get("planner_mode"), _MODES),
        "reevaluated": bool(section("reevaluation_audit")),
    }
    signals = report_signals(report, summary)
    summary["real_model"] = "real_call_recorded" in signals
    return summary, signals


async def runtime_snapshot(session: AsyncSession, days: int) -> dict[str, Any]:
    """All timestamps refer to the export window, never to production shifts."""
    now = utcnow()
    since = now - timedelta(days=days)

    # Legacy imports can have observations before a version pointer is known.
    # Fall back to the newest observed version, never mix all historic versions.
    last_observed = (
        select(func.max(MetricObservation.version))
        .where(MetricObservation.watch_id == MetricWatch.id, MetricObservation.is_replay.is_(False))
        .correlate(MetricWatch).scalar_subquery()
    )
    version = func.coalesce(MetricWatch.active_version, func.nullif(MetricWatch.latest_version, 0), last_observed)

    async def groups(column: Any, allowed: tuple[str, ...], *, incidents: bool = False) -> dict[str, int]:
        counts: Counter[str] = Counter()
        query = select(column, func.count()).group_by(column)
        if incidents:
            query = query.join(MetricWatch, MetricWatch.id == MetricIncident.watch_id).where(
                MetricIncident.watch_version == version,
            )
        for status, count in await session.execute(query):
            counts[_known(status, allowed)] += count
        return dict(counts)

    watch_states = await groups(MetricWatch.state, WATCH_STATES)
    overdue = await session.scalar(select(func.count()).select_from(MetricWatch).where(
        MetricWatch.state.in_(("shadow", "active")), MetricWatch.next_check_at < now - timedelta(minutes=5),
    ))
    watch_errors = Counter(
        _category(err) for err in (await session.scalars(
            select(MetricWatch.last_error).where(MetricWatch.last_error.is_not(None), MetricWatch.last_error != "")
        ))
    )
    obs = MetricObservation
    rows = (await session.execute(
        select(obs.gate_status, obs.diagnosis_status, obs.trigger_kind, obs.attempts, obs.last_error)
        .join(MetricWatch, MetricWatch.id == obs.watch_id)
        .where(obs.observed_at.between(since, now), obs.is_replay.is_(False), obs.is_superseded.is_(False),
               obs.version == version)
        .order_by(obs.observed_at.desc(), obs.id.desc()).limit(_OBS_LIMIT + 1)
    )).all()
    sample = rows[:_OBS_LIMIT]
    # Rank references in the local DB before reading files. An arbitrary number
    # of revisions of one run must not crowd other runs out of the window.
    # A legacy artifact with no run is its own group, even when another run
    # happens to have the same identifier.
    latest = select(
        Artifact.id, Artifact.run_id, Artifact.size, Artifact.created_at,
        func.row_number().over(
            partition_by=(Artifact.run_id, case((Artifact.run_id == "", Artifact.id), else_="")),
            order_by=(Artifact.created_at.desc(), Artifact.id.desc()),
        ).label("ordinal"),
    ).where(Artifact.kind == "diagnosis_report", Artifact.created_at.between(since, now)).subquery()
    artifacts = (await session.execute(
        select(latest.c.id, latest.c.size)
        .where(latest.c.ordinal == 1)
        .order_by(latest.c.created_at.desc(), latest.c.id.desc(), latest.c.run_id.desc())
        .limit(_REPORT_LIMIT + 1)
    )).all()
    reports = [await asyncio.to_thread(_report_summary, *entry) for entry in artifacts[:_REPORT_LIMIT]]
    # History has its own denominator. Require an explicit revision edge
    # and identical version, scope and period before claiming a successful reread.
    prior = aliased(obs)
    blocked = (
        prior.observed_at.between(since, now), prior.is_replay.is_(False), prior.is_superseded.is_(True),
        prior.gate_status.in_(("source_unavailable", "permission_revoked")),
    )
    eligible = (obs.observed_at.between(since, now), obs.is_replay.is_(False), obs.is_superseded.is_(False))
    direct = select(func.count(func.distinct(prior.id))).select_from(prior).join(
        obs, obs.supersedes_id == prior.id
    ).where(*blocked, *eligible, obs.watch_id == prior.watch_id, obs.scope_hash == prior.scope_hash,
            obs.version == prior.version, obs.period_end == prior.period_end,
            obs.observed_at >= prior.observed_at, obs.metric_value.is_not(None),
            obs.gate_status.in_(("normal", "warning", "breached", "recovered")))
    duplicates = select(obs.watch_id).where(*eligible).group_by(
        obs.watch_id, obs.version, obs.scope_hash, obs.period_end,
    ).having(func.count() > 1).subquery()
    from app.api.deps import auth_mode

    data = {
        "format": "agentlab.monitoring.v1",
        "generated_at_utc": now.isoformat(),
        "window_days": days,
        "runtime": {
            "backend_fingerprint": source_fingerprint(),
            "schema_fingerprint": schema_version(),
            "application_db": _known(settings.db_dialect, ("sqlite", "postgresql")),
            "scheduler_configured": settings.scheduler,
        },
        "current": {
            "watches": watch_states,
            "overdue_by_5m": overdue,
            "watch_errors": dict(watch_errors),
            "incidents": await groups(MetricIncident.state, INCIDENT_STATES, incidents=True),
            "candidate_checks": await groups(ModelingCandidate.verification_status, (
                "verified", "verified_restricted", "failed", "unverified", "blocked", "pending",
            )),
            "open_questions": await session.scalar(select(func.count()).select_from(ModelingQuestion)
                                                  .where(ModelingQuestion.status == "open")),
        },
        "observations": {
            "count": len(sample),
            "truncated": len(rows) > _OBS_LIMIT,
            "gate": dict(Counter(_known(r.gate_status, OBSERVATION_GATE_STATUSES) for r in sample)),
            "diagnosis": dict(Counter(_known(r.diagnosis_status, OBSERVATION_DIAGNOSIS_STATUSES) for r in sample)),
            "trigger": dict(Counter(_known(r.trigger_kind, ("scheduled", "manual", "event", "data_event", "gap_backfill", "cascade_reeval")) for r in sample)),
            "retried": sum(r.attempts > 1 for r in sample),
            "errors": dict(Counter(_category(r.last_error) for r in sample if r.last_error)),
        },
        "reports_truncated": len(artifacts) > _REPORT_LIMIT,
        "recent_reports": [summary for summary, _ in reports],
        "diagnostics": {
            "rules_version": 1,
            "scope": "instance",
            "window": "utc_closed",
            "login_enabled": auth_mode() != "off",
            "history": {
                "prior_blocks": await session.scalar(select(func.count()).select_from(prior).where(*blocked)),
                "linked_success": await session.scalar(direct),
                "conflicts": await session.scalar(select(func.count()).select_from(duplicates)),
            },
            "report_signals": dict(Counter(code for _, signals in reports for code in sorted(signals))),
        },
    }
    data["diagnostics"]["findings"] = findings(data)
    return data
