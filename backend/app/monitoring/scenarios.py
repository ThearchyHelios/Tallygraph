"""Serialize versioned writes to one authorized run; replay only currently authorized receipts."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.coded import CodedHTTPException
from app.db.base import new_id, utcnow
from app.db.models import Run
from app.db.models_monitoring_scenarios import ScenarioRevision
from app.monitoring.scenario_basis import MODEL_REF, enabled, fingerprint, identity, read_basis


def conflict():
    return CodedHTTPException(409, "来源、配置或方案修订已经变化，请刷新后重选。", "revision_conflict")


def invalid(message):
    return CodedHTTPException(422, message, "invalid_binding")


def require_enabled():
    if not enabled():
        raise CodedHTTPException(409, "情景试算已经暂停，只能查看已有记录。", "scenarios_disabled")


async def latest(session, run_id, kind):
    return await session.scalar(select(ScenarioRevision).where(
        ScenarioRevision.run_id == run_id, ScenarioRevision.kind == kind
    ).order_by(ScenarioRevision.revision.desc()).limit(1))


def view(row):
    return {**row.body, "id": row.id, "revision": row.revision, "valid_until": row.valid_until.isoformat(),
            "expired": row.valid_until <= utcnow(), "actor": row.actor, "created_at": row.created_at.isoformat()}


async def workspace(session, run_id, principal):
    if not enabled():
        return {"enabled": False}
    card, gaps = await read_basis(session, run_id, principal)
    control = await latest(session, run_id, "control")
    return {"enabled": True, "state": "ready" if card else "unsupported", "baseline": card, "gaps": gaps,
            "can_configure": principal.at_least("admin"), "control_revision": control.revision if control else 0,
            "control": view(control) if control and card and control.basis == card["fingerprint"] else None}


async def lock_source(session, run_id):
    await session.scalar(select(Run.id).where(Run.id == run_id).with_for_update())


async def append(session, run_id, principal, key, payload, kind):
    require_enabled()
    who = identity(principal)
    if kind == "control" and not principal.at_least("admin"):
        raise CodedHTTPException(403, "只有管理员可以确认可控量和业务上限。", "forbidden")
    await lock_source(session, run_id)
    card, _ = await read_basis(session, run_id, principal)
    if (not card or payload.basis != card["fingerprint"] or payload.expected_revision != card["report_revision"]
            or payload.model_ref.model_dump() != MODEL_REF):
        raise conflict()
    request_key = fingerprint([card["boundary_id"], who, run_id, kind, key])
    digest = fingerprint(payload.model_dump(mode="json"))
    replay = await session.scalar(select(ScenarioRevision).where(ScenarioRevision.request_key == request_key))
    if replay:
        if replay.request_digest != digest:
            raise conflict()
        return view(replay)
    previous = await latest(session, run_id, kind)
    if payload.prior_revision != (previous.revision if previous else 0):
        raise conflict()
    if payload.valid_until <= utcnow():
        raise invalid("假设必须具有尚未过期的有效期。")
    row = ScenarioRevision(id=new_id(), kind=kind, run_id=run_id, revision=payload.prior_revision + 1,
                           basis=payload.basis, actor=principal.username if principal.verified else "本机演练",
                           actor_ref=who, request_key=request_key, request_digest=digest, valid_until=payload.valid_until)
    if payload.maximum > card["denominator"] - card["numerator"] or payload.maximum % payload.step:
        raise invalid("限制必须落在步长上，并且不能超过固定总量减已核验数量。")
    row.body = {"variable": payload.variable, "model_ref": MODEL_REF, "unit": payload.unit,
                "owner": payload.owner, "source": payload.source, "maximum": payload.maximum, "step": payload.step,
                "verified_actor": principal.verified, "depends_on": ["numerator", "denominator"]}
    session.add(row)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        # A concurrent delivery of the same idempotent request may already have committed.
        receipt = await session.scalar(select(ScenarioRevision).where(ScenarioRevision.request_key == request_key))
        if receipt and receipt.request_digest == digest:
            current, _ = await read_basis(session, run_id, principal)
            if current and current["fingerprint"] == receipt.basis:
                return view(receipt)
        raise conflict() from None
    return view(row)
