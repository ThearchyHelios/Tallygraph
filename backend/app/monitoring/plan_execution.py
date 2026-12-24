"""Reproducible inputs and a bounded execution path shared with scheduled observations."""
from __future__ import annotations

import asyncio

from fastapi import HTTPException
from sqlalchemy import select

from app.api import deps
from app.core.artifact_store import canonical_json, content_hash
from app.data.entities import list_entities
from app.data.request_budget import SourceRequestLimitExceeded, source_request_guard
from app.db.models_metrics import SemanticMetric
from app.db.models_plans import PlanRun
from app.monitoring import plan_store as store
from app.monitoring.plan_engine import evaluate_plan
from app.monitoring.plan_types import PlanDocument
from app.monitoring.quality import snapshot_metric_definition
from app.monitoring.subjects import validate_scope_strict
from app.semantics.publication import published_contexts


def digest(data):
    return content_hash(canonical_json(data))


async def fingerprints(session, metric, draft):
    keys = PlanDocument.model_validate(draft).references(metric.key)
    bindings = dict.fromkeys(keys, "")
    entities = await list_entities(session)
    rows = await session.execute(store.available().where(
        SemanticMetric.key.in_(keys), SemanticMetric.source_id == metric.source_id,
        SemanticMetric.default_time_grain == metric.default_time_grain,
    ))
    metrics = [m for m, _ in rows]
    contexts = await published_contexts(session, metrics)
    for m in metrics:
        ctx = contexts[m.key]
        snap = snapshot_metric_definition(m, entities=entities, timezone_name=ctx.get("timezone") or "Asia/Shanghai")
        bindings[m.key] = digest([m.id, m.version, snap.definition_hash, snap.dependency_hash, ctx])
    return bindings


async def execute(session, *, metric, draft, pairs, scope, report=None, ledger=None):
    results = []
    for pair in pairs:
        remaining = 150

        def admit(debit):
            nonlocal remaining
            if remaining <= 0:
                raise SourceRequestLimitExceeded
            if debit:
                remaining -= 1

        with source_request_guard(admit):
            results.append(await evaluate_plan(
                session, metric_key=metric.key, draft=draft, scope=scope, principal=deps.current_principal(),
                report=report, ledger=ledger, **pair))
    return results


def make_run(plan, version, draft, bindings, scope, results, **extra):
    passed = results and all(r["status"] == "passed" for r in results)
    return PlanRun(plan_id=plan.id, actor=store.owner(), version=version, draft=draft, draft_hash=digest(draft),
                   bindings=bindings, scope=scope, status="passed" if passed else "blocked", pairs=results, **extra)


def history_query(plan_id):
    return select(PlanRun).where(PlanRun.plan_id == plan_id).order_by(PlanRun.created_at.desc(), PlanRun.id.desc())


async def history(session, plan, metric):
    rows = (await session.scalars(history_query(plan.id))).all()
    if not rows:
        return []
    current = await fingerprints(session, metric, plan.draft)
    saved = digest(plan.draft)
    return [dict(id=r.id, version=r.version, draft=r.draft, draft_hash=r.draft_hash, scope=r.scope, status=r.status,
                 pairs=r.pairs, created_at=r.created_at, watch_id=r.watch_id, watch_version=r.watch_version,
                 diagnosis_run_id=r.diagnosis_run_id, current=r.draft_hash == saved and current == r.bindings)
            for r in rows]


async def trial(session, plan_id, payload):
    expected = payload.expected_revision
    plan, metric = await store.fetch(session, plan_id, expected)
    draft = plan.draft
    if payload.version:
        from app.monitoring.plan_versions import verified_version
        draft = (await verified_version(session, plan, metric, payload.version)).draft
    before = await fingerprints(session, metric, draft)
    _, source = await store.metric_source(session, metric.key)
    try:
        async with asyncio.timeout(90):
            scope, _ = await validate_scope_strict(session, metric=metric, source=source, raw_scope=payload.scope)
            if payload.scope.keys() != scope.keys():
                raise ValueError
            results = await execute(session, metric=metric, draft=draft, pairs=[p.model_dump() for p in payload.pairs],
                                    scope=scope)
    except ValueError:
        raise HTTPException(422, "请从当前可用范围中选择有效对象。") from None
    except TimeoutError:
        raise HTTPException(408, "历史试运行超时，请减少对比期间或缩小范围。") from None
    # Never reuse the original read transaction as the final authorization check.
    await session.rollback()
    plan, metric = await store.fetch(session, plan_id, expected)
    if before != await fingerprints(session, metric, draft):
        raise store.conflict()
    await store.change(session, plan, expected, "trial")
    session.add(make_run(plan, payload.version, draft, before, scope, results))
    await session.commit()
    return await store.detail(session, plan_id)
