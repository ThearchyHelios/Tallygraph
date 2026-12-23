"""Execute the plan pinned to this exact watch version, under its remaining budget.

Plan evidence is a separate record. The diagnosis report and its original
manifest have already been sealed. A plan must never replace or edit either.
"""
from __future__ import annotations

import logging

from fastapi import HTTPException
from sqlalchemy import select

from app.api import deps
from app.data.request_budget import SourceRequestLimitExceeded
from app.db.models_monitoring import MetricWatchVersion
from app.db.models_plans import PlanRun, PlanVersion, PlanWatch
from app.monitoring.budget import DiagnosisLedger, InvestigationBudget
from app.monitoring.plan_execution import execute, fingerprints, make_run
from app.monitoring.plan_store import fetch, owner
from app.monitoring.watch_access import visible_watch

log = logging.getLogger(__name__)
_DRIFT = "已发布方案引用的指标有变化，请复核后重新试运行并发布。"


async def watch_owner(session, watch, *, principal=None) -> str | None:
    """Resolve the pinned execution identity, even when a different user edited the watch."""
    from app.monitoring.worker import _resolve_watch_principal

    if deps.auth_mode() == "off":
        return "local"
    version = await session.scalar(select(MetricWatchVersion).where(
        MetricWatchVersion.watch_id == watch.id,
        MetricWatchVersion.version == (watch.active_version or watch.latest_version),
    ))
    if version is None:
        return None
    try:
        actor = await _resolve_watch_principal(session, version)
    except PermissionError:
        return None
    if not isinstance(actor, deps.Principal) or not actor.at_least("builder"):
        return None
    if principal and (principal.role != actor.role or set(principal.groups) != set(actor.groups)
                      or principal.user_id != actor.user_id or principal.username != actor.username):
        return None
    return f"{actor.mode}:{actor.user_id or actor.username}"


def _actor(principal):
    if isinstance(principal, deps.Principal):
        return principal
    if deps.auth_mode() == "off":
        return deps.Principal(username=principal or None, role="admin", mode="off", via="off")
    return None


def _ledger(version, report, started):
    # Reuse the diagnosis's actual source dispatch counters, including retries.
    # All bound plans share this ledger. The clock does not start again.
    usage = report.get("investigation") or {}
    ledger = DiagnosisLedger(InvestigationBudget.from_mapping(version.budget_config))
    ledger.started = started
    ledger.source_requests_by_stage.update(usage.get("source_requests_by_stage") or {})
    if (usage.get("queries_used") != ledger.queries_used
            or usage.get("total_source_requests") != ledger.total_source_requests):
        ledger.refusal = "unavailable"
    return ledger


def _blocked(pair, message):
    return [{**pair, "status": "blocked", "issues": [message], "results": [],
             "base_value": None, "target_value": None, "unit": ""}]


async def _evaluate(session, *, plan_id, version, report, pair, scope, ledger):
    plan, metric = await fetch(session, plan_id)
    release = await session.get(PlanVersion, (plan_id, version))
    if (not release or metric.key != report["metric_key"] or await session.scalar(
        select(PlanRun.id).where(PlanRun.plan_id == plan_id, PlanRun.diagnosis_run_id == report["diagnosis_run_id"])
    )):
        return None
    before = ledger.total_source_requests
    prior_queries = ledger.queries_used
    if release.bindings != await fingerprints(session, metric, release.draft):
        results = _blocked(pair, _DRIFT)
    else:
        try:
            results = await ledger.run("attribution_plan", execute, session, metric=metric, draft=release.draft,
                                       pairs=[pair], scope=scope, report=report, ledger=ledger)
        except SourceRequestLimitExceeded:
            results = _blocked(pair, "监控剩余查询或时间预算不足，未完成本次方案核对。")
    results[0]["watch_source_requests"] = ledger.total_source_requests - before
    results[0]["watch_queries"] = ledger.queries_used - prior_queries
    results[0]["watch_total_source_requests"] = ledger.total_source_requests
    return make_run(plan, version, release.draft, release.bindings, scope, results,
                    diagnosis_run_id=report["diagnosis_run_id"])


async def stage_watch_plans(session, *, watch, version, observation, principal, report, started) -> list[PlanRun]:
    """Read evidence without holding the observation write lock or publishing any work."""
    if (report.get("status") != "completed" or not report.get("diagnosis_run_id")
            or report.get("metric_key") != version.metric_key or report.get("definition_hash") != version.definition_hash):
        return []
    runs = []
    actor = _actor(principal)
    if actor is None:
        return []
    token = deps.set_principal(actor)
    try:
        async with session.begin_nested():
            links = (await session.execute(select(PlanWatch.plan_id, PlanWatch.version).where(
                PlanWatch.watch_id == watch.id, PlanWatch.watch_version == version.version,
            ).order_by(PlanWatch.plan_id))).all()
            if (not links or owner() != await watch_owner(session, watch, principal=actor)
                    or not await visible_watch(session, watch, actor)):
                return []
            ledger = _ledger(version, report, started)
            pair = {"base_period": observation.base_period, "target_period": observation.period_end}
            scope = dict(observation.scope_payload or version.scope or {})
            for plan_id, pinned in links:
                try:
                    async with session.begin_nested():
                        run = await _evaluate(session, plan_id=plan_id, version=pinned, report=report,
                                              pair=pair, scope=scope, ledger=ledger)
                    if run:
                        run.watch_id, run.watch_version = watch.id, version.version
                        runs.append(run)
                except HTTPException:
                    # Revoked access or a deleted plan cannot produce a new record.
                    continue
                except Exception as exc:
                    log.warning("Plan evaluation skipped for %s (%s)", plan_id, type(exc).__name__)
    except Exception as exc:
        log.warning("Watch plan lookup skipped (%s)", type(exc).__name__)
    finally:
        deps.reset_principal(token)
    return runs


async def save_watch_plans(session, runs, *, watch, principal):
    """Called only after the worker has retained its claim and rechecked the watch."""
    if not runs:
        return
    actor = _actor(principal)
    if actor is None:
        return
    token = deps.set_principal(actor)
    try:
        for run in runs:
            try:
                async with session.begin_nested():
                    binding = await session.scalar(select(PlanWatch).where(
                        PlanWatch.plan_id == run.plan_id, PlanWatch.watch_id == watch.id,
                        PlanWatch.watch_version == run.watch_version, PlanWatch.version == run.version,
                    ).with_for_update().execution_options(populate_existing=True))
                    if (not binding or owner() != await watch_owner(session, watch, principal=actor)
                            or not await visible_watch(session, watch, actor)):
                        continue
                    _, metric = await fetch(session, run.plan_id)
                    if run.bindings != await fingerprints(session, metric, run.draft):
                        # A definition can change during long source reads. Never
                        # retain readings attributed to the wrong revision.
                        pair = run.pairs[0]
                        run.pairs = _blocked({k: pair[k] for k in (
                            "base_period", "target_period", "watch_queries", "watch_source_requests",
                            "watch_total_source_requests",
                        )}, _DRIFT)
                        run.status = "blocked"
                    session.add(run)
                    await session.flush()
            except HTTPException:
                continue
            except Exception as exc:
                log.warning("Plan result skipped for %s (%s)", run.plan_id, type(exc).__name__)
    finally:
        deps.reset_principal(token)
