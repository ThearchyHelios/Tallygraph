"""Authorized, resumable investigations over a fixed report. No free-form SQL or model actions."""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.exc import IntegrityError

from app.api import deps
from app.auth.sessions import groups_of
from app.cluster.workloads import admit
from app.core.coded import CodedHTTPException
from app.db import base
from app.db.base import new_id, utcnow
from app.db.portable import json_eq
from app.db.models_identity import User
from app.db.models_investigation import (
    Investigation as Job, InvestigationSlot as Slot, InvestigationStep as Step, Reservation,
)
from app.monitoring.investigation_hypotheses import (
    Material, PREDICTIONS, comparison_design, counter_evidence, findings, hypotheses,
    planner_order, reread, sealed_findings,
)
from app.monitoring.investigation_meter import Limits, Meter, Refused, TOOLS
from app.monitoring.projection import resolve_report
from app.monitoring.quality import _canonical_sha256 as fingerprint

TERMINAL = {"completed", "failed", "limited", "cancelled"}
ACTIVE = ("queued", "paused", "running")
POLICY = "investigation.v1"
LEASE = timedelta(seconds=30)


class Start(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_revision: int = Field(ge=1)
    mode: Literal["deterministic", "ai_assisted", "autonomous"] = "deterministic"
    manual: bool = False
    budget: Limits = Field(default_factory=Limits)
    question: str = Field(default="", max_length=400)
    dimensions: list[str] = Field(default_factory=list, max_length=8)
    scope: dict[str, str] | None = None
    material: Material | None = None
    previous_id: str | None = Field(default=None, max_length=32)


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_revision: int = Field(ge=1)
    action: Literal["pause", "resume", "cancel", "advance"]


def enabled():
    return os.getenv("AGENTLAB_MONITORING_INVESTIGATIONS") == "1"


def unavailable():
    return CodedHTTPException(404, "当前调查不可用。", "not_visible")


def conflict():
    return CodedHTTPException(409, "调查或来源版本已变更，请刷新。", "revision_conflict")


def actor(principal):
    if deps.auth_mode() == "off" and principal.mode == "off":
        return "local"
    if (principal.mode == deps.auth_mode() and principal.verified and principal.user_id
            and principal.at_least("builder") and principal.via == "session"):
        return "person:" + principal.user_id
    raise unavailable()


async def current_actor(db, ref):
    mode = deps.auth_mode()
    if ref == "local" and mode == "off":
        return deps.Principal(username=None)
    if mode == "off" or not ref.startswith("person:"):
        raise unavailable()
    user = await db.get(User, ref.split(":", 1)[1], populate_existing=True)
    if not user or user.disabled or user.kind != "person":
        raise unavailable()
    current = deps.Principal(username=user.username, user_id=user.id, mode=mode, role=user.role,
                             groups=await groups_of(db, user.id), verified=True)
    if actor(current) != ref:
        raise unavailable()
    return current


async def authorized(db, job, principal, *, current=True):
    if not enabled() or not job or actor(principal) != job.actor_ref:
        raise unavailable()
    refreshed = await current_actor(db, job.actor_ref)
    report, bundle = await resolve_report(db, run_id=job.run_id, principal=refreshed, current=current)
    if not bundle or fingerprint(bundle) != job.context["source_digest"] or job.context["policy"] != POLICY:
        raise conflict()
    return report, bundle


async def expire_if_due(db, jid, now):
    """Seal a timeout and free its slot together, including when scheduling is off."""
    result = await db.execute(update(Job).where(
        Job.id == jid, Job.deadline <= now, Job.state.in_(ACTIVE),
    ).values(state="limited", stop_reason="budget_timeout", revision=Job.revision+1,
             token=None, expires=None))
    if result.rowcount:
        await db.execute(delete(Slot).where(Slot.investigation_id == jid))


async def create(db, principal, run, body: Start, key):
    if not enabled():
        raise unavailable()
    owner = actor(principal)
    principal = await current_actor(db, owner)
    report, bundle = await resolve_report(db, run_id=run, principal=principal, current=True, revision=body.expected_revision)
    if not bundle or report.get("evidence_status") != "verified" or not {"base","target","delta"} <= bundle["facts"].keys():
        raise CodedHTTPException(422, "需要通过独立核验且有完整两期数据的检查。", "non_comparable")
    ctx = bundle["context"]
    scope = ctx.get("scope") or {}
    axes = {row["object_path"]["axis"] for row in bundle["facts"].values() if row.get("kind") == "slice"}
    if ((body.scope is not None and body.scope != scope) or not set(body.dimensions) <= axes):
        raise CodedHTTPException(422, "调查不得改变已核验对象或引入未获准的维度。", "invalid_binding")
    slot = fingerprint([ctx["boundary_id"], owner, run, body.expected_revision])
    request = fingerprint([slot, "create", key])
    digest = fingerprint(body.model_dump(mode="json"))
    previous = await db.scalar(select(Job).where(Job.request_key == request))
    if previous:
        if previous.digest != digest:
            raise conflict()
        await authorized(db, previous, principal)
        return previous, False
    # GET is read-only. Reconcile the actor's slot on the next write without
    # depending on the scheduler or making the actor cancel a timed-out job.
    occupying = await db.scalar(select(Slot.investigation_id).where(Slot.slot == slot))
    if occupying:
        await expire_if_due(db, occupying, utcnow())
    if body.previous_id is not None:
        prior = await db.get(Job, body.previous_id)
        await authorized(db, prior, principal)
        if prior.run_id != run or prior.state not in TERMINAL:
            raise conflict()
    budget = body.budget.model_dump()
    for name, cap in (ctx.get("budget") or {}).items():
        if name in budget and cap is not None:
            budget[name] = min(cap, budget[name])
    if body.mode == "deterministic":
        budget["max_llm_calls"] = 0
    if min(budget["max_queries"], budget["max_source_requests"]) < 1:
        raise CodedHTTPException(429, "最低复算需要一次来源请求。", "budget_unavailable")
    context = {"policy": POLICY, "source_digest": fingerprint(bundle), "source": ctx, "manual": body.manual,
               "comparison": comparison_design(ctx, report, bundle["facts"] if budget["max_hops"] else {}),
               "question": body.question, "previous_id": body.previous_id,
               "dimensions": sorted(set(body.dimensions)), "material": body.material.model_dump(mode="json") if body.material else None,
               "checklist": list(TOOLS[:5])}
    job = Job(id=new_id(), run_id=run, actor_ref=owner, context=context, digest=digest, request_key=request,
              limits=budget, mode=body.mode, deadline=utcnow()+timedelta(seconds=budget["max_seconds"]))
    db.add_all([job, Slot(slot=slot, investigation_id=job.id)])
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        previous = await db.scalar(select(Job).where(Job.request_key == request))
        if previous and previous.digest == digest:
            await authorized(db, previous, principal)
            return previous, False
        raise conflict() from None
    return job, True


async def steps(db, jid):
    return list(await db.scalars(select(Step).where(Step.investigation_id == jid).order_by(Step.ordinal)))


async def methods(db, job, principal):
    from app.monitoring.case_search import recommend_methods
    return await recommend_methods(db, run_id=job.run_id, principal=principal,
                                   execution_principal=await current_actor(db, job.actor_ref),
                                   as_of=datetime.fromisoformat(job.context["source"]["as_of_utc"]))


async def view(db, job, principal):
    report, _ = await authorized(db, job, principal, current=False)
    records = await steps(db, job.id)
    outputs = {s.tool: s.output for s in records}
    available = {"queued": ["pause", "cancel"], "running": ["pause", "cancel"], "paused": ["resume", "cancel"]}
    expired = job.state in ACTIVE and job.deadline <= utcnow()
    state = "limited" if expired else job.state
    actions = list(available.get(state, []))
    if job.context["manual"] and state == "queued":
        actions.append("advance")
    if not report["supersession"]["current"]:
        actions = [x for x in actions if x == "cancel"]
    meter = Meter(job.id, job.token or "")
    usage, attempts = await meter.snapshot()
    usage.update(query_snapshots=0, metadata_steps=sum(s.tool not in ("verify_metric", "inspect_counter_examples", "plan") for s in records))
    suggestions = []
    if "recommend_methods" in outputs and report["supersession"]["current"]:
        suggestions = await methods(db, job, principal)
        await authorized(db, job, principal)
    return {"id": job.id, "status_url": f"/api/monitoring/investigations/{job.id}", "run_id": job.run_id, "revision": job.revision, "state": state, "mode": job.mode,
            "question": job.context["question"], "previous_id": job.context["previous_id"], "manual": job.context["manual"],
            "budget": job.limits, "usage": usage, "attempts": attempts,
            "deadline": job.deadline, "stop_reason": "budget_timeout" if expired else job.stop_reason,
            "current": report["supersession"]["current"], "allowed_actions": actions,
            "comparison": job.context["comparison"], "method_suggestions": suggestions,
            "steps": [{"ordinal": s.ordinal, "tool": s.tool, "output": s.output, "at": s.sealed_at} for s in records],
            "hypotheses": hypotheses(job.context["source"]["scope"], outputs),
            "next_checks": [t for t in job.context["checklist"] if t not in outputs]}


async def act(db, job, principal, item: Action, key):
    await authorized(db, job, principal, current=item.action != "cancel")
    operation = fingerprint([job.actor_ref, job.id, item.action, key])
    digest = fingerprint(item.model_dump())
    if operation in job.actions:
        if job.actions[operation] != digest:
            raise conflict()
        return False
    state = {"pause": "paused", "resume": "queued", "cancel": "cancelled", "advance": "running"}[item.action]
    if (item.expected_revision != job.revision or job.state in TERMINAL
            or (item.action == "pause" and job.state == "paused")
            or (item.action == "resume" and job.state != "paused")
            or (item.action == "advance" and (not job.context["manual"] or job.state != "queued"))
            or job.deadline <= utcnow()):
        raise conflict()
    # Claim a manual step in the same revision as its receipt. A delayed callback must
    # never pick up a later queue entry after the user has paused and resumed.
    token = new_id() if item.action == "advance" else None
    update_result = await db.execute(update(Job).where(Job.id == job.id, Job.revision == item.expected_revision)
        .values(revision=Job.revision+1, state=state, token=token, expires=utcnow()+LEASE if token else None,
                actions={**job.actions, operation: digest}, stop_reason="user_cancelled" if state == "cancelled" else ""))
    if not update_result.rowcount:
        await db.rollback()
        await db.refresh(job)
        if job.actions.get(operation) == digest:
            return False
        raise conflict()
    if state in TERMINAL:
        await db.execute(delete(Slot).where(Slot.investigation_id == job.id))
    await db.commit()
    return True


def claimable(now, *, recovering=False):
    queued = Job.state == "queued"
    if recovering:
        queued = and_(queued, json_eq(Job.context, "manual", False))
    return or_(queued, and_(Job.state == "running", Job.expires <= now))


async def claim(jid, *, recovering=False):
    now, token = utcnow(), new_id()
    async with base.SessionLocal() as db:
        acquired = await db.execute(update(Job).where(Job.id == jid, claimable(now, recovering=recovering)).values(
            token=token, expires=now+LEASE, state="running", revision=Job.revision+1).execution_options(synchronize_session=False))
        await db.commit()
        return token if acquired.rowcount else None


async def finish(jid, token, state, reason):
    async with base.SessionLocal() as db:
        result = await db.execute(update(Job).where(Job.id == jid, Job.state == "running", Job.token == token,
                                                   Job.expires > utcnow()).values(
            token=None, expires=None, state=state, stop_reason=reason, revision=Job.revision+1))
        if result.rowcount and state in TERMINAL:
            await db.execute(delete(Slot).where(Slot.investigation_id == jid))
        await db.commit()
        return bool(result.rowcount)


async def load(jid, token):
    async with base.SessionLocal() as db:
        job = await db.get(Job, jid)
        if not job or job.state != "running" or token != job.token or job.expires <= utcnow():
            raise Refused("lost_lease")
        principal = await current_actor(db, job.actor_ref)
        report, bundle = await authorized(db, job, principal)
        history = await steps(db, jid)
        return job, principal, report, bundle, history


def next_tool(job, history, historical=()):
    done = {s.tool: s.output for s in history}
    if any(r.get("stop") for r in done.values()):
        return None
    if "verify_metric" not in done:
        return "verify_metric"
    if (job.mode != "deterministic" and job.limits["max_llm_calls"] and "plan" not in done
            and job.queries < min(job.limits["max_queries"], job.limits["max_source_requests"])
            and os.getenv("AGENTLAB_INVESTIGATION_MODEL") == "1"):
        return "plan"
    from app.monitoring.case_search import enabled as retrieval_enabled
    if retrieval_enabled() and "recommend_methods" not in done:
        return "recommend_methods"
    preferred = [t for t in done.get("plan", {}).get("suggested", []) if t in job.context["checklist"]]
    authorized = [h for h in historical if h in job.context["checklist"]]
    order = list(dict.fromkeys([*authorized, *preferred, *job.context["checklist"]]))
    for tool in order:
        if tool in done or (tool == "drill_dimension" and not job.limits["max_depth"]):
            continue
        if tool in ("verify_factors", "inspect_events") and not job.limits["max_hops"]:
            continue
        return tool
    return None


async def plan(model, available):
    # Only predefined categories and availability flags leave the service.
    from langchain_core.messages import HumanMessage, SystemMessage
    try:
        response = await model.ainvoke([
            SystemMessage(content="仅返回由 category 和 tool 字符串组成的 JSON 数组。已先核对指标。按核查优先级排列后续步骤，仅使用给出的类别和工具。"),
            HumanMessage(content=json.dumps({"tools": {k: list(v[3]) for k, v in PREDICTIONS.items()},
                                             "available": available})),
        ])
        order = planner_order(json.loads(str(response.content)[:4096]))
    except Exception:
        order = []
    return {"suggested": order, "fallback": not order}


def outcome(job, history):
    # A worker may exit after sealing a step but before releasing its lease.
    sealed = {s.tool: s.output for s in history}
    for result in sealed.values():
        if result.get("stop"):
            return "limited", result["stop"]
    if all(t in sealed and not sealed[t].get("gaps") for t in job.context["checklist"]):
        return "completed", "evidence_sufficient"
    return "limited", "no_new_information"


async def process(jid, token):
    try:
        job, principal, report, bundle, history = await load(jid, token)
        if job.deadline <= utcnow():
            return await finish(jid, token, "limited", "budget_timeout")
        async with base.SessionLocal() as db:
            unresolved = await db.scalar(select(Reservation.state).where(
                Reservation.investigation_id == jid, Reservation.state != "sealed").limit(1))
        if unresolved:
            reason = {"expired": "budget_timeout", "failed": "tool_unavailable"}.get(unresolved, "uncertain_dispatch")
            return await finish(jid, token, "limited", reason)
        ctx, facts = bundle["context"], bundle["facts"]
        historical = []
        if any(s.tool == "recommend_methods" for s in history):
            async with base.SessionLocal() as db:
                current = await methods(db, job, principal)
                historical = [item for method in current for item in method.get("tool_suggestions", [])]
        tool = next_tool(job, history, historical)
        if not tool:
            return await finish(jid, token, *outcome(job, history))
        model = None
        if tool == "plan":
            from app.monitoring.ai_runtime import resolve_monitoring_llm
            async with base.SessionLocal() as db:
                model, _ = await resolve_monitoring_llm(db, max_retries=0)
        meter = Meter(jid, token)

        async def validate():
            await load(jid, token)

        async def operation():
            if tool == "plan":
                if model is None:
                    return {"suggested": [], "fallback": True}
                return await plan(model, {"has_events": any(f["kind"] == "event" for f in facts.values()),
                                          "has_slices": any(f["kind"] == "slice" for f in facts.values())})
            if tool == "verify_metric":
                return await reread(report, ctx)
            if tool == "recommend_methods":
                async with base.SessionLocal() as db:
                    await methods(db, job, principal)
                # Never persist recommendations. Their current visibility and validity can change.
                return {"live_lookup": True}
            if tool == "inspect_counter_examples":
                material = job.context["material"]
                if job.limits["max_hops"]:
                    out = counter_evidence(report, facts, ctx, Material.model_validate(material) if material else None)
                else:
                    out = findings(gaps=["当前上限不允许沿关系核查事件，仅检查对象历史。"])
                comparison = await reread(report, ctx, controls=True)
                out["history"] = comparison
                for key in ("gaps", "opposition"):
                    out[key].extend(comparison[key])
                return out
            return sealed_findings(tool, facts, dimensions=job.context["dimensions"] if tool == "drill_dimension" else ())

        bound = deps.set_principal(principal)
        try:
            result = await meter.call(
                tool, fingerprint([job.context["source_digest"], job.context["dimensions"], tool]),
                operation, sources=int(tool in ("verify_metric", "inspect_counter_examples")),
                model=tool == "plan" and model is not None, authorize=validate, ordinal=len(history)+1,
                hops=int(tool == "inspect_counter_examples" and bool(job.limits["max_hops"])),
            )
        finally:
            deps.reset_principal(bound)
        if result.get("stop"):
            return await finish(jid, token, "limited", result["stop"])
        async with base.SessionLocal() as db:
            job, records = await db.get(Job, jid), await steps(db, jid)
        if next_tool(job, records):
            return await finish(jid, token, "queued", "")
        return await finish(jid, token, *outcome(job, records))
    except Refused as exc:
        if str(exc) == "lost_lease":
            return False
        reason = {"duplicate_step": "uncertain_dispatch", "expired": "budget_timeout"}.get(str(exc), "budget_exhausted")
    except HTTPException as exc:
        reason = "input_changed" if exc.status_code == 409 else "permission_changed" if exc.status_code in (403,404) else "source_blocked"
    except (ValueError, PermissionError):
        reason = "source_blocked"
    except Exception:
        reason = "tool_unavailable"
    return await finish(jid, token, "limited", reason)


@admit("diagnosis")
async def advance(jid, *, recovering=False):
    token = await claim(jid, recovering=recovering)
    return bool(token and await process(jid, token))


async def run(jid):
    for _ in range(16):
        if not await advance(jid):
            break


async def recover():
    if not enabled():
        return []
    now = utcnow()
    async with base.SessionLocal() as db:
        expired = list(await db.scalars(select(Job.id).where(Job.deadline <= now, Job.state.in_(ACTIVE)).limit(32)))
        for jid in expired:
            await expire_if_due(db, jid, now)
        await db.commit()
        # Exclude queued manual jobs before LIMIT. They wait for a person, potentially for many ticks.
        candidates = select(Job.id).where(claimable(now, recovering=True)).order_by(Job.created_at, Job.id).limit(32)
        ids = list(await db.scalars(candidates))
    handled = []
    for jid in ids:
        async with admit("diagnosis", wait=False) as ready:
            if not ready:
                break
            if await advance(jid, recovering=True):
                handled.append("investigation:" + jid)
        if len(handled) >= 3:
            break
    return handled
