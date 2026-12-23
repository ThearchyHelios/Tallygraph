"""Local, explicitly approved methods. No review is a new fact about another investigation."""
from __future__ import annotations

import asyncio
import json
import os
from typing import Any

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased

from app.api.coded import CodedHTTPException
from app.db.base import new_id, utcnow
from app.db.models_monitoring import MetricIncident, MetricIncidentEvent
from app.db.models_monitoring_cases import CaseRevision
from app.monitoring.case_sources import check_dependency, conflict, fingerprint, identity, invisible, resolve_source
from app.monitoring.episodes import apply_incident_action
from app.monitoring.store import MonitoringConflictError, MonitoringValidationError

# Each draft freezes the selected dictionary versions. Keep old definitions for audit.
REASONS = {
    "availability": ("可用时段变化", "capacity", "inspect_events", "核查可用区间与停用记录", "对照同样停用的正常期间"),
    "mix": ("对象构成变化", "composition", "drill_dimension", "比较对象占比与分母", "固定对象权重后复算"),
    "process": ("流程变化", "operation", "inspect_counter_examples", "核对流程切换时间", "检查未切换的对照范围"),
    "measurement": ("数据口径问题", "quality", "verify_metric", "复算原始口径", "对照独立数据源与结算版本"),
}
VERDICTS = {
    "confirmed": ("confirm", "method"), "additional": ("confirm", "method"),
    "rejected": ("reject", "counterexample"), "invalid_data": ("ack", "unresolved"),
    "uncertain": ("ack", "unresolved"),
}


def enabled():
    return os.getenv("AGENTLAB_MONITORING_CASES") == "1"


def dictionary():
    disabled = set(os.getenv("AGENTLAB_DISABLED_CASE_REASONS", "").split(","))
    return {code: dict(code=code, version=1, name=name, parent=parent, tool=tool, evidence=evidence,
                       counterexample=counter, applicable="current_metric")
            for code, (name, parent, tool, evidence, counter) in REASONS.items() if code not in disabled}


def suggestions(document):
    """Untrusted text stays local. Return ranked questions, never executable document instructions."""
    from app.memory.embeddings import BM25

    lines = document.text.splitlines()
    index = BM25(lines)
    hits = []
    for code, reason in dictionary().items():
        scores = index.score(" ".join([reason["name"], reason["evidence"], reason["counterexample"]]))
        if scores and max(scores) > 0:
            line = scores.index(max(scores))
            hit = dict(code=code, line=line + 1, quote=lines[line][:240], question=reason["evidence"])
            hits.append((scores[line], hit))
    return [row for _, row in sorted(hits, key=lambda pair: -pair[0])[:3]]


async def propose_questions(session, document):
    """A governed model can order local hits and choose a question, never write a claim or a locator."""
    local = suggestions(document)
    fallback = {"items": local, "strategy": "local_bm25"}
    if not local or os.getenv("AGENTLAB_CASE_SUGGESTION_MODEL") != "1":
        return fallback
    from langchain_core.messages import HumanMessage, SystemMessage
    from app.monitoring.ai_runtime import resolve_monitoring_llm

    try:
        model, meta = await resolve_monitoring_llm(session, model_spec={"max_tokens": 160, "timeout": 8}, max_retries=0)
        if model is None:
            return fallback
        # No customer text, names, excerpts, line numbers, identifiers or credentials leave the instance.
        inputs = {"kind": document.kind, "choices": [
            {"id": i, "category": row["code"]} for i, row in enumerate(local, 1)
        ]}
        response = await asyncio.wait_for(model.ainvoke([
            SystemMessage(content='按资料类型选出应先核查的候选，并选择核对依据 evidence 或反例 counterexample。'
                          '只返回 JSON 数组，每项仅含候选 id 和 question，不得新增候选、推断事实或输出正文。'),
            HumanMessage(content=json.dumps(inputs)),
        ]), timeout=10)
        plan = json.loads(str(response.content)[:2048])
        if not isinstance(plan, list) or not 1 <= len(plan) <= len(local):
            return fallback
        seen = set()
        selected = []
        catalog = dictionary()
        for step in plan:
            if not isinstance(step, dict) or set(step) != {"id", "question"}:
                return fallback
            index, question = step["id"], step["question"]
            if (type(index) is not int or not 1 <= index <= len(local)
                    or index in seen or question not in ("evidence", "counterexample")):
                return fallback
            row = local[index - 1]
            selected.append({**row, "question": catalog[row["code"]][question]})
            seen.add(index)
        strategy = "controlled_stub" if meta.get("provider_kind") == "controlled_stub" else "model_assisted"
        return {"items": selected, "strategy": strategy}
    except Exception:
        # A provider failure must not stop field review or expose its error to the client.
        return fallback


def latest():
    newer = aliased(CaseRevision)
    return select(CaseRevision).where(CaseRevision.revision == select(func.max(newer.revision)).where(
        newer.case_id == CaseRevision.case_id).correlate(CaseRevision).scalar_subquery())


def project(row: CaseRevision) -> dict[str, Any]:
    expired = row.valid_until <= utcnow() and row.state != "retired"
    return {
        **row.content, "case_id": row.case_id, "revision": row.revision,
        "state": "expired" if expired else row.state, "source": row.source,
        "review_ref": row.review_ref, "actor": row.actor, "updated_at": row.created_at.isoformat(),
        "decision": row.decision, "valid_until": row.valid_until.isoformat(),
    }


async def queue(session, principal):
    if not enabled():
        return {"enabled": False, "sources": [], "items": [], "reasons": []}
    identity(principal)
    from app.monitoring.case_publication import allowed, audit, history

    sources, items, decisions, actions = [], [], {}, {}
    ids = await session.scalars(select(MetricIncident.id).where(
        MetricIncident.latest_diagnosis_run_id.is_not(None), MetricIncident.state != "retracted",
    ).order_by(MetricIncident.last_seen_at.desc()))
    for incident_id in ids:
        try:
            inc, source = await resolve_source(session, incident_id, principal)
        except HTTPException:
            # Previously reviewed diagnoses have independent evidence checks.
            pass
        else:
            if inc.state not in ("closed", "rejected"):
                sources.append({**source, "title": inc.summary_title, "expected_revision": inc.revision})
        cases = await session.scalars(latest().where(CaseRevision.incident_id == incident_id))
        for case in cases:
            try:
                await check_dependency(session, case, principal)
            except HTTPException:
                continue
            items.append(project(case))
            trail = await history(session, case)
            decisions[case.case_id] = audit(trail)
            actions[case.case_id] = await allowed(session, principal, trail)
    return {"enabled": True, "sources": sources, "items": items, "reasons": list(dictionary().values()),
            "history": decisions, "actions": actions}


async def receipt(session, principal, scope, operation, resource, key, payload):
    request = fingerprint([scope, identity(principal), operation, resource, key])
    digest = fingerprint(payload.model_dump(mode="json"))
    prior = await session.scalar(select(CaseRevision).where(CaseRevision.request_key == request))
    if prior:
        await check_dependency(session, prior, principal)
        if prior.request_digest != digest:
            raise conflict()
    return prior, dict(request_key=request, request_digest=digest)


async def persist(session, row):
    session.add(row)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise conflict() from None
    return project(row)


async def create_draft(session, principal, incident_id, payload, key):
    if not enabled():
        raise invisible()
    inc, source = await resolve_source(session, incident_id, principal)
    if source["run_id"] != payload.run_id or source["report_revision"] != payload.report_revision:
        raise conflict()
    prior, request = await receipt(session, principal, source["boundary"], "review", incident_id, key, payload)
    if prior:
        return project(prior)
    if inc.revision != payload.expected_revision or inc.state in ("closed", "rejected"):
        raise conflict()
    reasons = dictionary()
    if ((not payload.reason_codes and payload.verdict not in ("uncertain", "invalid_data"))
            or len(set(payload.reason_codes)) != len(payload.reason_codes)
            or any(code not in reasons for code in payload.reason_codes)
            or payload.valid_until <= utcnow()):
        raise CodedHTTPException(422, "请检查原因分类及有效期。", "invalid_binding")
    selected = [reasons[code] for code in payload.reason_codes]
    citation = payload.citation
    document_ref = None
    if citation:
        match = next((c for c in suggestions(citation.document)
                      if (c["code"], c["line"]) == (citation.code, citation.line)), None)
        if not match or citation.code not in payload.reason_codes:
            raise CodedHTTPException(422, "请确认原文位置与所选分类。", "invalid_binding")
        if citation.question is not None:
            category = reasons[citation.code]
            if citation.question not in (category["evidence"], category["counterexample"]):
                raise CodedHTTPException(422, "请选择当前可用的核查问题。", "invalid_binding")
            match["question"] = citation.question
        document_ref = {**match, "kind": citation.document.kind, "title": citation.document.title,
                        "digest": fingerprint(citation.document.text), "metric_impact": citation.metric_impact}
    actor = principal.username or "local"
    action, kind = VERDICTS[payload.verdict]
    case_id = new_id()
    audit_id = "case-review:" + case_id
    try:
        # Keep method text in the protected draft. Legacy review search must never surface it.
        await apply_incident_action(
            session, incident_id=incident_id, expected_revision=inc.revision, action=action, actor=actor,
            evidence_refs=[f"report:{payload.run_id}:v{payload.report_revision}"],
            mark_inconclusive=kind == "unresolved", data_issue_flag=payload.verdict == "invalid_data", request_id=audit_id, commit=False,
        )
    except (MonitoringConflictError, MonitoringValidationError):
        raise conflict() from None
    event = (await session.scalars(select(MetricIncidentEvent).where(
        MetricIncidentEvent.incident_id == incident_id, MetricIncidentEvent.request_id == audit_id,
    ))).one()
    content = payload.model_dump(mode="json", exclude={"expected_revision", "run_id", "report_revision", "valid_until", "citation"})
    content.update(document_ref=document_ref, case_type=kind, reasons=selected, reviewed_by=actor, reviewed_at=event.created_at.isoformat())
    return await persist(session, CaseRevision(
        case_id=case_id, revision=1, state="draft", incident_id=incident_id, review_ref=event.id,
        source=source, compatibility=source["compatibility"], boundary=source["boundary"], content=content,
        actor=actor, actor_ref=identity(principal), action="review", valid_until=payload.valid_until, **request,
    ))
