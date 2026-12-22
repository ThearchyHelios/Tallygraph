"""Monitoring decisions share the process inbox, not the automatic execution path."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.coded import CodedHTTPException
from app.db.base import new_id
from app.db.models import User
from app.db.models_monitoring_scenarios import ScenarioDecision, ScenarioRevision
from app.db.models_process import Task, TaskAssignment
from app.monitoring import scenarios
from app.monitoring.scenario_basis import fingerprint, identity

FORMAT = "agentlab.scenario_approval/1"


def seal(sheet, choice, reason, actor_ref):
    return fingerprint([sheet.run_id, sheet.id, sheet.revision, sheet.basis, sheet.body, choice, reason, actor_ref])


def forbidden():
    return CodedHTTPException(403, "需要已登录的独立授权人员确认当前修订。", "approval_forbidden")


async def decision_view(session, row, principal, sheet_state):
    pending = row.state == "pending"
    current = sheet_state in ("ready", "discussion")
    state = "needs_revalidation" if pending and not current else row.state
    review = (state == "pending" and principal.verified and principal.at_least("admin")
              and row.actor_ref != identity(principal) and bool(await session.scalar(select(TaskAssignment.id).where(
                  TaskAssignment.task_id == row.approval_task_id, TaskAssignment.status == "pending",
                  TaskAssignment.principal_kind == "user", TaskAssignment.principal == principal.username))))
    return {
        "id": row.id, "scenario_id": row.scenario_id, "revision": row.revision, "state": state,
        "choice": row.choice, "reason": row.reason, "actor": row.actor, "receipt_hash": row.seal,
        "created_at": row.created_at.isoformat(), "approved": row.state == "approved",
        "current": current, "can_review": review, "approval_task_id": row.approval_task_id,
        "reviewed_by": row.reviewed_by, "review_note": row.review_note,
        "reviewed_at": row.reviewed_at.isoformat() if row.reviewed_at else None,
    }


async def attach(session, result, principal):
    row = await session.scalar(select(ScenarioDecision).where(ScenarioDecision.scenario_id == result["id"]))
    result["decision"] = await decision_view(session, row, principal, result["state"]) if row else None
    return result


async def open_approval(session, decision, principal):
    approvers = list(await session.scalars(select(User.username).where(
        User.role == "admin", User.disabled.is_(False), User.kind == "person", User.id != principal.user_id,
        User.username != principal.username,
    )))
    if not approvers:
        raise scenarios.invalid("需另设一名有审批权限的管理员，不能自行审批。")
    # Store no metrics, projections or action parameters in the generic inbox. The user
    # must open the authorized worksheet to read values and sign the frozen revision.
    task = Task(id=new_id(), run_id=decision.run_id, node_id="scenario_review", kind="approve",
                title="情景试验审批，请在原归因详情中核对修订", status="pending",
                correlation_key=f"scenario:{decision.id}", policy={"kind": "any"},
                form={"format": FORMAT, "revision": decision.revision, "seal": decision.seal})
    session.add(task)
    await session.flush()
    for name in approvers:
        session.add(TaskAssignment(task_id=task.id, principal_kind="user", principal=name, source="scenario:admin"))
    decision.approval_task_id = task.id


async def choose(session, scenario_id, principal, payload, key):
    scenarios.require_enabled()
    who = identity(principal)
    row = await session.get(ScenarioRevision, scenario_id)
    if not row or row.kind != "sheet":
        raise CodedHTTPException(404, "没有可见的工作表。", "not_visible")
    await scenarios.lock_source(session, row.run_id)
    sheet = await scenarios.read_sheet(session, scenario_id, principal)
    if payload.expected_revision != row.revision:
        raise scenarios.conflict()
    request_key = fingerprint([row.run_id, scenario_id, who, "decision", key])
    digest = fingerprint(payload.model_dump())
    previous = await session.scalar(select(ScenarioDecision).where(ScenarioDecision.scenario_id == scenario_id))
    if previous:
        if previous.request_key != request_key or previous.request_digest != digest:
            raise scenarios.conflict()
        return await decision_view(session, previous, principal, sheet["state"])
    if sheet["state"] not in ("ready", "discussion"):
        raise scenarios.conflict()
    adopt = payload.choice in ("low", "high")
    if adopt:
        if not principal.verified or sheet["state"] != "ready":
            raise forbidden()
        option = next(p for p in sheet["result"]["options"] if p["id"] == payload.choice)
        if not option["feasible"]:
            raise scenarios.invalid("方案违反约束，不能提交审批。")
    receipt = ScenarioDecision(
        id=new_id(), scenario_id=row.id, run_id=row.run_id, revision=row.revision,
        state="pending" if adopt else "recorded", choice=payload.choice, reason=payload.reason,
        actor=principal.username if principal.verified else "本机演练", actor_ref=who,
        seal=seal(row, payload.choice, payload.reason, who), request_key=request_key, request_digest=digest,
    )
    if adopt:
        await open_approval(session, receipt, principal)
    session.add(receipt)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        receipt = await session.scalar(select(ScenarioDecision).where(ScenarioDecision.request_key == request_key))
        if not receipt or receipt.request_digest != digest:
            raise scenarios.conflict() from None
        sheet = await scenarios.read_sheet(session, scenario_id, principal)
    return await decision_view(session, receipt, principal, sheet["state"])
