"""A case is usable only after an independent decision on the exact submitted revision."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api.coded import CodedHTTPException
from app.db.base import utcnow
from app.db.models_monitoring_cases import CaseFeedback, CaseRevision
from app.monitoring import cases
from app.monitoring.case_sources import check_dependency, conflict, fingerprint, identity, invisible


def compatible_reasons(row):
    available = cases.dictionary()
    return bool(row.content["reasons"]) and all(
        available.get(reason["code"]) == reason for reason in row.content["reasons"]
    )


def signature(row):
    # A harmful method copied into another review of the same scope stays blocked.
    return fingerprint([row.boundary, row.compatibility, " ".join(row.content["method"].casefold().split())])


async def blocked(session, row):
    return bool(await session.scalar(select(CaseFeedback.id).where(
        CaseFeedback.signature == signature(row), CaseFeedback.rating == "misleading",
    ).limit(1)))


async def history(session, row):
    return list(await session.scalars(select(CaseRevision).where(
        CaseRevision.case_id == row.case_id, CaseRevision.revision <= row.revision,
    ).order_by(CaseRevision.revision)))


def audit(trail):
    return [dict(revision=r.revision, actor=r.actor, action=r.action, state=r.state, decision=r.decision,
                 at=r.created_at.isoformat(), restored_from=r.content.get("restored_from") if r.action == "restore" else None)
            for r in trail]


async def rollback_target(session, trail):
    current = signature(trail[-1])
    for old in reversed(trail[:-1]):
        if (old.state == "approved" and signature(old) != current and old.valid_until > utcnow()
                and compatible_reasons(old) and not await blocked(session, old)):
            return old
    return None


def independent(actor_ref, trail):
    return all(r.actor_ref != actor_ref for r in trail if r.action in ("review", "revise", "submit"))


async def allowed(session, principal, trail):
    row = trail[-1]
    if not principal.verified or row.valid_until <= utcnow() or trail[0].actor_ref == "local":
        return []
    rights = []
    active = compatible_reasons(row) and not await blocked(session, row)
    if row.state == "draft" and row.content["case_type"] != "unresolved" and active:
        rights.append("submit")
    if row.state in ("draft", "approved") and row.content["case_type"] != "unresolved":
        rights.append("revise")
    if principal.at_least("admin"):
        if row.state == "in_review" and independent(identity(principal), trail):
            rights += (["approve"] if active else []) + ["reject"]
        if row.state == "approved":
            rights.append("retire")
        if row.state in ("draft", "approved", "retired") and await rollback_target(session, trail):
            rights.append("restore")
    return rights


def revision(row, principal, action, decision, state, content, request):
    return CaseRevision(
        case_id=row.case_id, revision=row.revision + 1, state=state, incident_id=row.incident_id,
        review_ref=row.review_ref, boundary=row.boundary, compatibility=row.compatibility,
        source=row.source, content=content, actor=principal.username, actor_ref=identity(principal),
        action=action, decision=decision, valid_until=row.valid_until, **request,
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
    if not principal.verified or (action in ("approve", "reject", "retire", "restore") and not principal.at_least("admin")):
        raise CodedHTTPException(403, "需要登录后的相应审核权限。", "forbidden")
    receipt, request = await cases.receipt(session, principal, row.boundary, action, case_id, key, payload)
    if receipt:
        return cases.project(receipt)
    if payload.expected_revision != row.revision or row.valid_until <= utcnow():
        raise conflict()
    state = {
        ("draft", "submit"): "in_review", ("in_review", "approve"): "approved",
        ("in_review", "reject"): "draft", ("approved", "retire"): "retired",
        ("approved", "revise"): "draft", ("draft", "revise"): "draft",
        ("approved", "restore"): "approved", ("retired", "restore"): "approved", ("draft", "restore"): "approved",
    }.get((row.state, action))
    if not state:
        raise conflict()
    trail = await history(session, row)
    if action in ("approve", "reject") and not independent(actor_ref, trail):
        raise CodedHTTPException(403, "原复核人和提交人不可审核自己的案例。", "independent_review_required")
    if action not in await allowed(session, principal, trail):
        raise CodedHTTPException(422, "需有明确复核结果、可用的方法和分类。", "not_publishable")
    content = dict(row.content)
    content.pop("restored_from", None)
    if action == "revise":
        if not payload.method or not payload.impact or payload.method == content["method"]:
            raise CodedHTTPException(422, "请填写新的核查方法和预期影响。", "invalid_binding")
        content.update(method=payload.method, impact=payload.impact)
    elif payload.method or payload.impact:
        raise CodedHTTPException(422, "审批时不可改写待审方法。", "invalid_binding")
    if action == "restore":
        old = await rollback_target(session, trail)
        if not old:
            raise conflict()
        content = {**old.content, "restored_from": old.revision}
    # No mutable index: one unique revision wins two simultaneous decisions.
    return await cases.persist(session, revision(row, principal, action, payload.decision, state, content, request))


async def feedback(session, principal, case_id, payload, key):
    from app.monitoring.case_search import recommend_methods
    from app.monitoring.projection import authorized_report

    if not cases.enabled() or not principal.verified:
        raise invisible()
    actor_ref = identity(principal)
    row = await session.scalar(cases.latest().where(CaseRevision.case_id == case_id))
    if not row:
        raise invisible()
    await check_dependency(session, row, principal)
    await authorized_report(session, run_id=payload.run_id, principal=principal, current=True)
    request_key = fingerprint([row.boundary, actor_ref, "feedback", case_id, key])
    digest = fingerprint(payload.model_dump(mode="json"))
    prior = await session.scalar(select(CaseFeedback).where(CaseFeedback.request_key == request_key))
    if prior and prior.request_digest != digest:
        raise conflict()
    if not prior:
        suggestions = await recommend_methods(session, run_id=payload.run_id, principal=principal, as_of=utcnow())
        if not any((case_id, payload.expected_revision) == (s["case_id"], s["revision"]) for s in suggestions):
            raise conflict()
        session.add(CaseFeedback(
            case_id=row.case_id, revision=row.revision, run_id=payload.run_id, actor_ref=actor_ref,
            signature=signature(row), rating=payload.rating, decision=payload.decision,
            request_key=request_key, request_digest=digest,
        ))
        if payload.rating == "misleading":
            session.add(revision(row, principal, "misleading", "复核者反馈方法导致错误方向，已停止推荐。", "retired", row.content,
                                 dict(request_key=request_key, request_digest=digest)))
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            raise conflict() from None
    return {"rating": payload.rating, "state": "retired" if payload.rating == "misleading" else "recorded"}
