"""Attach a business decision to evidence without treating the decision as a measured fact."""
from typing import Literal

from fastapi import HTTPException
from pydantic import Field
from sqlalchemy import select

from app.db.base import utcnow
from app.db.models_plans import PlanFeedback, PlanRun
from app.monitoring import plan_store as store
from app.monitoring.plan_execution import fingerprints
from app.monitoring.plan_types import Key, Revision


class Feedback(Revision):
    run_id: Key
    node_id: Key
    decision: Literal["confirmed", "rejected", "uncertain"]
    comment: str = Field(min_length=1, max_length=1000)


def notes(plan_id):
    return select(PlanFeedback).where(PlanFeedback.plan_id == plan_id).order_by(
        PlanFeedback.created_at.desc(), PlanFeedback.id.desc())


def serialize(note):
    return dict(run_id=note.run_id, node_id=note.node_id, actor=note.actor, created_at=note.created_at,
                decision=note.decision, comment=note.comment)


async def history(session, plan_id):
    return [serialize(n) for n in await session.scalars(notes(plan_id))]


async def record(session, plan_id, payload):
    plan, _ = await store.fetch(session, plan_id, payload.expected_revision)
    run = await session.get(PlanRun, payload.run_id)
    if not run or run.plan_id != plan_id or run.status != "passed" or not any(
            step["id"] == payload.node_id and step["status"] in {"verified", "pending"}
            for pair in run.pairs for step in pair["results"]):
        raise HTTPException(422, "请选择本方案中一次通过的运行及实际执行过的分析项。")
    await store.change(session, plan, payload.expected_revision, "feedback")
    actor = store.owner()
    note = await session.scalar(notes(plan_id).where(
        PlanFeedback.run_id == run.id, PlanFeedback.node_id == payload.node_id, PlanFeedback.actor == actor))
    if note is None:
        note = PlanFeedback(plan_id=plan_id, run_id=run.id, node_id=payload.node_id, actor=actor)
        session.add(note)
    note.decision, note.comment, note.created_at = payload.decision, payload.comment, utcnow()
    await session.commit()
    return await store.detail(session, plan_id)


def lineage(draft, node_id):
    nodes = {n["id"]: n for n in draft["nodes"]}
    path = []
    while node_id in nodes:
        node = nodes[node_id]
        path.append(node)
        node_id = node.get("parent_id", "")
    return path


async def trusted_reviews(session, plan, metric, draft):
    current = await fingerprints(session, metric, draft)
    stmt = notes(plan.id).add_columns(PlanRun).join(PlanRun, PlanFeedback.run_id == PlanRun.id).where(
        PlanRun.plan_id == plan.id, PlanRun.status == "passed")
    reviews = []
    for note, run in await session.execute(stmt):
        original = lineage(run.draft, note.node_id)
        if not original or original != lineage(draft, note.node_id):
            continue
        keys = {metric.key}
        for n in original:
            keys.update(k for k in [n["metric_key"], n["evidence_key"], *n["operands"]] if k)
        if any(not current.get(key) or current[key] != run.bindings.get(key) for key in keys):
            continue
        reviews.append(dict(serialize(note), version=run.version, label=original[0]["label"]))
    if not reviews:
        raise HTTPException(422, "暂无与当前步骤和指标口径相符的反馈。请先试运行并记录核实意见。")
    return reviews
