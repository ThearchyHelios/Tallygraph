"""Reuse exact endpoints. A supplement never queries today's binding for yesterday's point."""
from __future__ import annotations

import asyncio

from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal
from app.db.models_tally import TallyRecord
from app.engine.issuance import decide_tier

from ..contracts import AnalysisOptions, Contract, Json, Member, Reference, digest, require
from ..tse.request import Request
from ..tse.planning import bind
from . import actions, records, service
from .access import authorize, identity


class Reuse(Contract):
    anchor: Member
    options: AnalysisOptions
    reference_id: Member | None = None
    approved: Reference | None = None
    single: bool = False


async def reanalyze(s: AsyncSession, p: Principal, q: Reuse, key: str) -> str:
    intent = digest(q.wire())
    if prior := await actions.existing(s, p, "reanalyze", key, intent):
        return prior
    graph = await records.load(s, p, q.anchor)
    origin_graph = dict(graph)
    anchor = graph[q.anchor]
    require(anchor.kind in ("analysis", "observation") and anchor.actor_id == identity(p),
            "analysis_required", "请选择本人有权限使用的分析或观测。")
    require(sum(bool(v) for v in (q.reference_id, q.approved, q.single)) <= 1,
            "one_reference", "每次比较只能选一个参照。")
    rel = await authorize(s, p, anchor.release_id, purpose="explore")
    base = anchor.body
    target = graph[base["endpoints"]["target"]] if anchor.kind == "analysis" else anchor
    if hasattr(rel.d, "program"):
        from .. import editions
        editions.check(target.body)
    point = target.body["endpoint"]
    reference_id = q.reference_id
    approval, reference = None, None
    if not (q.approved or q.reference_id or q.single) and anchor.kind == "analysis":
        reference_id = base["endpoints"].get("reference")
        approval = base.get("approval")
    request = {**base["request"], **q.options.wire(), "period": {k: point["window"][k] for k in ("start", "end")},
               "reference": None}
    if reference_id:
        other = await records.load(s, p, reference_id)
        await records.ensure_usable(s, other, {"C01"})
        graph.update(other)
        ref = other[reference_id]
        require(ref.kind == "observation" and ref.actor_id == identity(p) and ref.release_id == anchor.release_id,
                "bad_reference", "请选用同一发布、本人有权使用的实际观测。")
        reference = ref.body["endpoint"]
        require(reference["scope"] == point["scope"], "different_scope", "两端范围不同，请进行新的独立查询。")
        request["reference"] = {"kind": "actual", "period": {k: reference["window"][k] for k in ("start", "end")}}
    elif q.approved or approval:
        require(not q.approved or q.approved.kind != "actual", "approval_required", "实际参照应选择已封存的观测。")
        request["reference"] = q.approved.wire() if q.approved else {
            "kind": approval["kind"], "approved_id": approval["id"]}
    request["question"] = ""
    bound = bind(rel.d, Request.model_validate(request), "explore")
    if bound.approval:
        approval = bound.approval
        reference = service.reference_of(rel, point, approval)
    needs = service.demands(bound)
    options = q.options
    if point["groups"] and any(n["rank"] and point["groups"] == [axis] for n in needs for axis in n["alternatives"]):
        # Reuse the sole sealed partition, never pretend to have compared unobserved alternatives.
        options = options.model_copy(update={"groups": point["groups"]})
    await records.ensure_usable(s, origin_graph, {n["operation"] for n in needs})
    service.check_enabled(rel, {n["operation"] for n in needs})
    require(not q.options.groups or q.options.groups == point["groups"], "supplement_required",
            "新分组不在原观测中，需显式申请同版补证。")
    action = await actions.reserve(s, p, rel, kind="reanalyze", purpose="explore", key=key,
                                   intent=intent, vector={}, budget={"queries": 0})
    async with actions.dispatch(s, p, action) as work:
        result = await asyncio.to_thread(service.calculate, rel.d.model, options, point, reference,
                                         disabled=rel.head.disabled, needs=needs)
        ids = {"target": target.id, **({"reference": reference_id} if reference_id else {})}
        tier = decide_tier(missing_required=result["missing"], missing_expected=[
            c["operation"] for c in result["checks"] if c["state"] == "violated" and c["operation"] in q.options.preferred
        ], unmatched=[], strict=True)
        row = actions.seal(s, p, rel, action, kind="analysis", parents=list(ids.values()), body={
            "analysis": result, "endpoints": ids, "approval": approval, "tier": tier, "request": request,
            "disabled": rel.head.disabled,
            "origin": {"kind": "reanalyze", "anchor": anchor.id}})
        work.finish(row, queries=0)
    return row.id


async def supplement_plan(s: AsyncSession, p: Principal, uid: str, options: AnalysisOptions) -> tuple[service.Planned, Json, Json]:
    graph = await records.load(s, p, uid)
    anchor = graph[uid]
    require(anchor.kind == "analysis" and anchor.actor_id == identity(p), "analysis_required",
            "请选择本人有权使用的分析。")
    endpoints = {side: graph[k] for side, k in anchor.body["endpoints"].items()}
    target = endpoints["target"].body
    vector = target["vector"]
    require(vector and all(v["snapshot"] for v in vector.values()) and not target.get("workflow")
            and all(row.body["vector"] == vector for row in endpoints.values()),
            "cannot_supplement", "无法恢复两端同版材料。可保留原件，另发起重述。")
    pins = {sid: v["snapshot"] for sid, v in vector.items()}
    query = Request.model_validate({**anchor.body["request"], **options.wire(), "question": "", "implementation": target["path"]})
    planned = await service.prepare(s, p, query, pins=pins)
    await records.ensure_usable(s, graph, {n["operation"] for n in planned.plan["needs"]})
    require(planned.choice["source"]["vector"] == vector, "different_snapshot", "补证无法复用原数据版本。")
    origin = {"kind": "supplement", "anchor": uid,
              "observations": {k: item.id for k, item in endpoints.items()}}
    return planned, pins, origin
