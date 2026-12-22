"""Monitoring decisions share the process inbox, not the automatic execution path."""
from __future__ import annotations

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.core.coded import CodedHTTPException
from app.auth.sessions import principal_of
from app.db.base import new_id, utcnow
from app.db.models import User
from app.db.models_monitoring_scenarios import ScenarioDecision, ScenarioRevision
from app.db.models_process import Task, TaskAssignment
from app.monitoring import scenarios
from app.monitoring.scenario_basis import fingerprint, identity, read_basis
from app.monitoring.scenario_recheck import reread_counts
from app.process import tasks

FORMAT = "agentlab.scenario_approval/1"


def seal(sheet, choice, reason, actor_ref):
    return fingerprint([sheet.run_id, sheet.id, sheet.revision, sheet.basis, sheet.body, choice, reason, actor_ref])


def forbidden():
    return CodedHTTPException(403, "需要已登录的独立授权人员确认当前修订。", "approval_forbidden")


async def decision_view(session, row, principal, sheet_state):
    pending = row.state == "pending"
    current = row.state != "needs_revalidation" and sheet_state in ("ready", "discussion")
    if current and row.state in {"pending", "approved"}:
        sheet = await session.get(ScenarioRevision, row.scenario_id)
        current = bool(sheet and sheet_state == "ready" and principal.verified
                       and row.seal == seal(sheet, row.choice, row.reason, row.actor_ref)
                       and await _valid_actors(session, sheet, row, principal.mode))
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


async def invalidate_pending(session, run_id, receipt_id=None):
    """Retire pending inbox entries in the same transaction that supersedes a revision."""
    query = update(ScenarioDecision).where(ScenarioDecision.run_id == run_id, ScenarioDecision.state == "pending")
    if receipt_id:
        query = query.where(ScenarioDecision.id == receipt_id)
    task_ids = list(await session.scalars(query.values(state="needs_revalidation")
                                          .returning(ScenarioDecision.approval_task_id)))
    if task_ids:
        await session.execute(update(Task).where(Task.id.in_(task_ids), Task.status == "pending")
                              .values(status="cancelled", resolved_at=utcnow()))
        await session.execute(update(TaskAssignment).where(TaskAssignment.task_id.in_(task_ids),
                                                           TaskAssignment.status == "pending")
                              .values(status="withdrawn"))


async def _active_user(session, ref, name, role, mode):
    if not ref.startswith("account:"):
        return None
    user = await session.get(User, ref.removeprefix("account:"), populate_existing=True)
    if not user or user.disabled or user.kind != "person" or user.username != name:
        return None
    actor = await principal_of(session, user, mode)
    return actor if actor.at_least(role) else None


async def _valid_actors(session, sheet, row, mode):
    control = await session.get(ScenarioRevision, sheet.control_id)
    if not control or scenarios.view(control) != sheet.body["control"]:
        return False
    people = {}
    for item, role in ((control, "admin"), (sheet, "builder"), (row, "builder")):
        if item.actor_ref not in people:
            actor = await _active_user(session, item.actor_ref, item.actor, role, mode)
            if not actor:
                return False
            try:
                card, _ = await read_basis(session, row.run_id, actor)
            except CodedHTTPException as exc:
                if exc.status_code == 403:
                    return False
                raise
            if not card or card["fingerprint"] != sheet.basis:
                return False
            people[item.actor_ref] = actor.username
        if item.actor != people[item.actor_ref]:
            return False
    return True


async def review(session, scenario_id, receipt_id, principal, payload, key):
    return await _review(session, scenario_id, receipt_id, principal, payload, key, recheck=None)


async def _review(session, scenario_id, receipt_id, principal, payload, key, *, recheck):
    scenarios.require_enabled()
    who = identity(principal)
    if not principal.verified or not principal.at_least("admin"):
        raise forbidden()
    reviewer = await _active_user(session, who, principal.username, "admin", principal.mode)
    if not reviewer:
        raise forbidden()
    sheet = await session.get(ScenarioRevision, scenario_id)
    if not sheet or sheet.kind != "sheet":
        raise CodedHTTPException(404, "没有可见的工作表。", "not_visible")
    await scenarios.lock_source(session, sheet.run_id)
    item = await scenarios.read_sheet(session, scenario_id, reviewer)
    row = await session.get(ScenarioDecision, receipt_id, populate_existing=True)
    if not row or row.scenario_id != scenario_id or row.run_id != sheet.run_id:
        raise scenarios.conflict()
    if row.actor_ref == who or row.actor == reviewer.username:
        raise forbidden()
    if row.revision != payload.expected_revision or sheet.revision != row.revision or row.seal != payload.receipt_hash:
        raise scenarios.conflict()
    request_key = fingerprint([scenario_id, receipt_id, who, "review", key])
    digest = fingerprint(payload.model_dump())
    if row.state != "pending":
        if row.review_key == request_key and row.review_digest == digest:
            return await decision_view(session, row, reviewer, item["state"])
        raise scenarios.conflict()
    task = await session.get(Task, row.approval_task_id, with_for_update=True, populate_existing=True)
    if (not task or task.status != "pending" or task.run_id != sheet.run_id or task.node_id != "scenario_review"
            or task.correlation_key != f"scenario:{row.id}"
            or task.form != {"format": FORMAT, "revision": row.revision, "seal": row.seal}):
        raise scenarios.conflict()
    assignments = (await tasks._assignments(session, [task.id], fresh=True)).get(task.id, [])
    try:
        mine = tasks._pick(task, assignments, reviewer)
    except tasks.TaskRefused:
        raise forbidden() from None
    if mine.principal_kind != "user" or mine.principal != reviewer.username:
        raise forbidden()
    if (item["state"] != "ready" or row.seal != seal(sheet, row.choice, row.reason, row.actor_ref)
            or not await _valid_actors(session, sheet, row, principal.mode)
            or sheet.valid_until <= utcnow() or recheck == {}):
        await invalidate_pending(session, row.run_id, row.id)
        await session.commit()
        raise scenarios.conflict()

    if recheck is None and payload.action == "approve":
        checked = await reread_counts(session, sheet.body["baseline"], reviewer)
        return await _review(session, scenario_id, receipt_id, principal, payload, key, recheck=checked or {})

    now = utcnow()
    result = await session.execute(
        update(ScenarioDecision).where(ScenarioDecision.id == row.id, ScenarioDecision.state == "pending")
        .values(state="approved" if payload.action == "approve" else "rejected", review_key=request_key,
                review_digest=digest, reviewed_by=reviewer.username, reviewed_at=now, review_note=payload.note)
    )
    if result.rowcount != 1:
        raise scenarios.conflict()
    response = {"decision": payload.action}
    if recheck:
        response["source_check"] = recheck
    marked = await session.execute(
        update(TaskAssignment).where(TaskAssignment.id == mine.id, TaskAssignment.status == "pending")
        .values(status="responded", responded_by=reviewer.username, responded_at=now, verified=True, response=response)
    )
    closed = await session.execute(
        update(Task).where(Task.id == task.id, Task.status == "pending")
        .values(status="resolved", outcome=response, resolved_by=reviewer.username, resolved_at=now)
    )
    if marked.rowcount != 1 or closed.rowcount != 1:
        await session.rollback()
        raise scenarios.conflict()
    await session.execute(update(TaskAssignment).where(TaskAssignment.task_id == task.id,
                                                       TaskAssignment.status == "pending")
                          .values(status="withdrawn"))
    await session.commit()
    await session.refresh(row)
    return await decision_view(session, row, reviewer, item["state"])


async def inbox_visible(session, task, principal):
    """Only link current, named, actionable tasks. Historical receipts remain on their sheet."""
    if (task.status != "pending" or not getattr(principal, "verified", False)
            or not principal.at_least("admin") or getattr(principal, "mode", "off") == "off"):
        return False
    try:
        reviewer = await _active_user(session, identity(principal), principal.username, "admin", principal.mode)
        if not reviewer:
            return False
        row = await session.scalar(select(ScenarioDecision).where(
            ScenarioDecision.approval_task_id == task.id, ScenarioDecision.state == "pending",
            ScenarioDecision.run_id == task.run_id,
        ))
        if (not row or task.correlation_key != f"scenario:{row.id}"
                or task.form != {"format": FORMAT, "revision": row.revision, "seal": row.seal}):
            return False
        item = await scenarios.read_sheet(session, row.scenario_id, reviewer)
    except CodedHTTPException:
        return False
    return bool(item["decision"] and item["decision"]["can_review"])
