"""Serialize versioned writes to one authorized run; replay only currently authorized receipts."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.coded import CodedHTTPException
from app.db.base import new_id, utcnow
from app.db.models import Run
from app.db.models_monitoring_scenarios import ScenarioRevision
from app.monitoring.scenario_math import compare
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


def state(row, card, control, current):
    if not enabled():
        return "disabled"
    if current.id != row.id:
        return "superseded"
    if not card or card["fingerprint"] != row.basis or not control or control.id != row.control_id:
        return "needs_revalidation"
    if min(control.valid_until, row.valid_until) <= utcnow():
        return "expired"
    return "ready" if control.body["verified_actor"] and row.body["verified_actor"] else "discussion"


async def read_sheet(session, scenario_id, principal):
    identity(principal)
    item = await session.get(ScenarioRevision, scenario_id)
    if not item or item.kind != "sheet":
        raise CodedHTTPException(404, "没有可见的工作表。", "not_visible")
    card, _ = await read_basis(session, item.run_id, principal)
    control, current = await latest(session, item.run_id, "control"), await latest(session, item.run_id, "sheet")
    from app.monitoring.scenario_decisions import attach

    return await attach(session, {**view(item), "state": state(item, card, control, current)}, principal)


async def workspace(session, run_id, principal):
    if not enabled():
        return {"enabled": False}
    card, gaps = await read_basis(session, run_id, principal)
    control = await latest(session, run_id, "control")
    history = list(await session.scalars(select(ScenarioRevision).where(
        ScenarioRevision.run_id == run_id, ScenarioRevision.kind == "sheet"
    ).order_by(ScenarioRevision.revision.desc()).limit(24)))
    from app.monitoring.scenario_decisions import attach

    sheet = history[0] if history else None
    return {"enabled": True, "state": "ready" if card else "unsupported", "baseline": card, "gaps": gaps,
            "history": [{"id": r.id, "revision": r.revision, "changed": r.body["changed"]} for r in history],
            "sheet": await attach(session, {**view(sheet), "state": state(sheet, card, control, sheet)}, principal) if sheet else None,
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
        return await read_sheet(session, replay.id, principal) if kind == "sheet" else view(replay)
    previous = await latest(session, run_id, kind)
    if payload.prior_revision != (previous.revision if previous else 0):
        raise conflict()
    if payload.valid_until <= utcnow():
        raise invalid("假设必须具有尚未过期的有效期。")
    row = ScenarioRevision(id=new_id(), kind=kind, run_id=run_id, revision=payload.prior_revision + 1,
                           basis=payload.basis, actor=principal.username if principal.verified else "本机演练",
                           actor_ref=who, request_key=request_key, request_digest=digest, valid_until=payload.valid_until)
    if kind == "control":
        if payload.maximum > card["denominator"] - card["numerator"] or payload.maximum % payload.step:
            raise invalid("限制必须落在步长上，并且不能超过固定总量减已核验数量。")
        row.body = {"variable": payload.variable, "model_ref": MODEL_REF, "unit": payload.unit,
                    "owner": payload.owner, "source": payload.source, "maximum": payload.maximum, "step": payload.step,
                    "verified_actor": principal.verified, "depends_on": ["numerator", "denominator"]}
    else:
        control = await latest(session, run_id, "control")
        if (not control or control.basis != row.basis or control.valid_until <= utcnow()
                or payload.control_id != control.id):
            raise conflict()
        if payload.valid_until > control.valid_until:
            raise invalid("方案期限不能晚于可控量的授权期限。")
        row.control_id = control.id
        parameters = payload.model_dump(mode="json", exclude={"basis", "prior_revision", "expected_revision"})
        try:
            result = compare(card, control.body, parameters, row.id)
        except ValueError as exc:
            raise invalid(str(exc)) from None
        prior = previous.body["inputs"] if previous else {}
        row.body = {
            "baseline": card, "control": view(control), "inputs": parameters, "result": result,
            "verified_actor": principal.verified, "previous_id": previous.id if previous else None,
            "changed": sorted(k for k, v in parameters.items() if prior.get(k) != v),
        }
    from app.monitoring.scenario_decisions import invalidate_pending

    await invalidate_pending(session, run_id)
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
                return await read_sheet(session, receipt.id, principal) if kind == "sheet" else view(receipt)
        raise conflict() from None
    return await read_sheet(session, row.id, principal) if kind == "sheet" else view(row)
