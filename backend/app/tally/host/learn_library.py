"""Read and reuse a specific confirmed registration. No copied decision is a new approval."""
from __future__ import annotations

from copy import deepcopy

from pydantic import Field, StrictInt
from sqlalchemy import select

from app.db.models_tally import TallyStudy
from ..contracts import Contract, Member, digest, require
from . import learn_eligibility, learn_registration, learn_signing, learning_turn
from .access import identity, manager


class Reuse(Contract):
    revision: StrictInt = Field(ge=1)
    registration_id: str = Field(min_length=64, max_length=64)
    request_id: Member


async def resolve(session, actor, task_id, registration_id, revision=None):
    """A reuse source is an anchored root, never an arbitrary client object or another copy."""
    manager(actor, admin=True)
    source = await session.scalar(select(TallyStudy).where(
        TallyStudy.id == task_id, TallyStudy.actor_id == identity(actor)
    ).execution_options(populate_existing=True).with_for_update())
    require(source and source.state.get("based_on") is None,
            "registration_missing", "请选择可访问的原登记。", status=409)
    require(revision is None or revision == source.revision,
            "stale_study", "登记任务已经变化，请重新读取。", status=409)
    await learning_turn.scope(session, actor, source.state)
    await learn_eligibility.load_activity(session, source)
    await learn_signing.authenticate(session, source, actor)
    require(source.live_signature == registration_id and learn_eligibility.current(source),
            "registration_retired", "原登记已变化、缺证或已撤回。", status=409)
    original = learn_signing.projection(source)["current"]
    signed = learn_registration.confirmed(original)
    pointer = dict(task_id=task_id, registration_id=signed["registration_id"],
                   version=original["mandate"]["version"], signed_revision=signed["revision"],
                   policy=signed["policy"], grant=signed["authority"],
                   sources=digest(original["tables"]), material=digest(original["materials"]),
                   answers=digest(original.get("answers", [])))
    return pointer, original


async def validate_parent(session, actor, state):
    ref = state.get("based_on")
    if ref is None:
        return
    expected, original = await resolve(session, actor, ref["task_id"], ref["registration_id"])
    require(ref == expected and original["zone"] == state["zone"]
            and digest(state["tables"]) == ref["sources"] and digest(state["materials"]) == ref["material"]
            and state.get("answers", [])[:len(original.get("answers", []))] == original.get("answers", []),
            "registration_retired", "原登记所依据的材料、范围或权限已变化。", status=409)


async def reuse(session, actor, task_id, body: Reuse):
    from . import learning
    owner = identity(actor)
    uid = digest(["new-registration", owner, body.request_id])[:32]
    async with learn_eligibility.reservation(uid):
        ref, source = await resolve(session, actor, task_id, body.registration_id, body.revision)
        existing = await session.get(TallyStudy, uid, populate_existing=True)
        if existing is not None:
            require(existing.actor_id == owner and existing.state.get("based_on") == ref,
                    "request_conflict", "操作编号已用于其他登记。", status=409)
            return learning.view(await learning.study(session, actor, uid))
        # Copy only the input and the selected execution definition. The roster's
        # attestation, previous signature, verdict and trial are never transferable.
        candidate = {k: deepcopy(source[k]) for k in (
            "zone", "materials", "tables", "source_log", "proposal", "locations", "answers", "additional_status"
        ) if k in source}
        candidate.update(object="m_" + uid, based_on=ref, question="")
        return await learning.save(session, actor, None, candidate, reuse_id=uid)
