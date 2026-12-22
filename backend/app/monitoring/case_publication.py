"""A case is usable only after an independent decision on the exact submitted revision."""
from __future__ import annotations

from sqlalchemy import select

from app.api.coded import CodedHTTPException
from app.db.base import utcnow
from app.db.models_monitoring_cases import CaseRevision
from app.monitoring import cases
from app.monitoring.case_sources import check_dependency, conflict, identity, invisible


def compatible_reasons(row):
    available = cases.dictionary()
    return bool(row.content["reasons"]) and all(
        available.get(reason["code"]) == reason for reason in row.content["reasons"]
    )


async def transition(session, principal, case_id, payload, key):
    if not cases.enabled():
        raise invisible()
    actor_ref = identity(principal)
    row = await session.scalar(cases.latest().where(CaseRevision.case_id == case_id))
    if not row:
        raise invisible()
    await check_dependency(session, row, principal)
    action = payload.action
    if action in ("approve", "reject", "retire") and not (principal.verified and principal.at_least("admin")):
        raise CodedHTTPException(403, "需要登录后的案例审核权限。", "forbidden")
    receipt, request = await cases.receipt(session, principal, row.boundary, action, case_id, key, payload)
    if receipt:
        return cases.project(receipt)
    if payload.expected_revision != row.revision or row.valid_until <= utcnow():
        raise conflict()
    state = {
        ("draft", "submit"): "in_review", ("in_review", "approve"): "approved",
        ("in_review", "reject"): "draft", ("approved", "retire"): "retired",
    }.get((row.state, action))
    if not state:
        raise conflict()
    author_ref = await session.scalar(select(CaseRevision.actor_ref).where(
        CaseRevision.case_id == case_id, CaseRevision.revision == 1,
    ))
    if action in ("approve", "reject") and actor_ref in {row.actor_ref, author_ref}:
        raise CodedHTTPException(403, "原复核人和提交人不可审核自己的案例。", "independent_review_required")
    if action in ("submit", "approve") and (
        author_ref == "local" or row.content["case_type"] == "unresolved" or not compatible_reasons(row)
    ):
        raise CodedHTTPException(422, "需有登录身份、明确复核结果和适用分类。", "not_publishable")
    # No mutable index: one unique revision wins two simultaneous decisions.
    return await cases.persist(session, CaseRevision(
        case_id=row.case_id, revision=row.revision + 1, state=state, incident_id=row.incident_id,
        review_ref=row.review_ref, boundary=row.boundary, compatibility=row.compatibility,
        source=row.source, content=row.content, actor=principal.username, actor_ref=actor_ref,
        action=action, decision=payload.decision, valid_until=row.valid_until, **request,
    ))
