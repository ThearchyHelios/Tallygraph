"""Structured retrieval of historical methods only. No vectors or external model calls."""
from __future__ import annotations

from datetime import datetime
import os

from fastapi import HTTPException

from app.api import deps
from app.data.semantic_metrics import get_metric
from app.db.base import utcnow
from app.db.models_identity import User
from app.db.models_monitoring_cases import CaseRevision
from app.monitoring import cases
from app.monitoring.case_publication import blocked, compatible_reasons, signature
from app.monitoring.case_sources import binding_keys, check_dependency, identity, timing
from app.monitoring.projection import resolve_report


def enabled():
    return cases.enabled() and os.getenv("AGENTLAB_CASE_RETRIEVAL") == "1"


async def _current(session, principal):
    if not isinstance(principal, deps.Principal):
        return False
    if principal.mode == "off":
        return deps.auth_mode() == "off"
    if not principal.user_id or not principal.verified or principal.mode != deps.auth_mode():
        return False
    account = await session.get(User, principal.user_id, populate_existing=True)
    return bool(account and not account.disabled and account.username == principal.username
                and account.role == principal.role and account.kind == "person")


async def _target(session, run_id, principal, execution_principal):
    if not enabled() or not await _current(session, principal):
        return None
    identity(principal)
    report, bundle = await resolve_report(session, run_id=run_id, principal=principal, current=True)
    if execution_principal is not None and execution_principal != principal:
        if not await _current(session, execution_principal):
            return None
        await resolve_report(session, run_id=run_id, principal=execution_principal, current=True)
    if not bundle or report.get("evidence_status") != "verified":
        return None
    ctx = bundle["context"]
    metric = await get_metric(session, ctx["metric_key"])
    boundary, compatibility = binding_keys(metric, ctx)
    delta = report.get("delta")
    direction = "down" if delta is not None and delta < 0 else "up" if delta else "flat"
    return {
        "boundary": boundary, "compatibility": compatibility, "direction": direction,
        "timing": timing(report), "period": ctx["target_period"], "cutoff": datetime.fromisoformat(ctx["as_of_utc"]),
    }


def _suggestion(row, target):
    card = row.content
    opposite = card["case_type"] == "counterexample"
    similar = ["指标口径、日历与复合对象一致"]
    differences = ["统计期不同，必须重新取得本期证据", card["differences"]]
    direction = row.source["direction"] == target["direction"]
    lag = bool(target["timing"]) and target["timing"] == row.source["timing"]
    if direction:
        similar.append("变化方向相同")
    else:
        differences.append("变化方向不同")
    if lag:
        similar.append("已核对的事件滞后期相同")
    else:
        differences.append("事件时序不同或缺少可比记录")
    tools = ["inspect_counter_examples"] if opposite else sorted({r["tool"] for r in card["reasons"]})
    # Priority is ordinal, not a probability or an assessment of this month's cause.
    rank = (direction, lag, opposite, row.created_at, row.case_id)
    return rank, {
        "case_id": row.case_id, "revision": row.revision,
        "kind": "historical_counterexample" if opposite else "historical_method",
        "reason_codes": card["reason_codes"], "tool_suggestions": tools, "conditions": card["conditions"],
        "method": card["method"], "similarities": similar, "differences": differences,
        "counterexample": card["counterexample"], "valid_until": row.valid_until.isoformat(),
        "requires_current_evidence": True,
    }


async def recommend_methods(session, *, run_id: str, principal, as_of: datetime, execution_principal=None,
                            limit: int = 3) -> list[dict]:
    """Re-read the current projection under both identities before ranking and before use."""
    if not isinstance(as_of, datetime) or as_of.tzinfo is None or limit < 1:
        return []
    try:
        target = await _target(session, run_id, principal, execution_principal)
    except HTTPException:
        return []
    if not target:
        return []
    cutoff = min(as_of, target["cutoff"], utcnow())
    query = cases.latest().where(
        CaseRevision.boundary == target["boundary"], CaseRevision.compatibility == target["compatibility"],
        CaseRevision.state == "approved", CaseRevision.created_at <= cutoff, CaseRevision.valid_until > utcnow(),
    )
    ranked = []
    for row in await session.scalars(query):
        if (row.source["run_id"] == run_id or row.source["period_end"] >= target["period"]
                or not compatible_reasons(row) or await blocked(session, row)):
            continue
        try:
            await check_dependency(session, row, principal, execution_principal=execution_principal)
        except HTTPException:
            continue
        rank, suggestion = _suggestion(row, target)
        ranked.append((rank, suggestion))
    seen, result = set(), []
    for _, item in sorted(ranked, key=lambda pair: pair[0], reverse=True):
        # The current pointer may have changed while another candidate was checked.
        fresh = await session.scalar(query.where(
            CaseRevision.case_id == item["case_id"], CaseRevision.revision == item["revision"],
        ).execution_options(populate_existing=True))
        if not fresh or fresh.valid_until <= utcnow() or not compatible_reasons(fresh):
            continue
        try:
            await check_dependency(session, fresh, principal, execution_principal=execution_principal)
        except HTTPException:
            continue
        if await blocked(session, fresh):
            continue
        key = signature(fresh)
        if key not in seen:
            result.append(item)
            seen.add(key)
        if len(result) >= min(limit, 10):
            break
    try:
        if result and await _target(session, run_id, principal, execution_principal) != target:
            return []
    except HTTPException:
        return []
    return result
