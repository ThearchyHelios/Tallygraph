"""Host-owned investigation approval, resource budget, immutable assessment and review."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from pydantic import AwareDatetime, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal
from app.db.base import utcnow

from .. import editions
from ..contracts import Contract, Json, Key, Member, digest, require
from ..tae import drivers
from ..tae.investigation import assess
from ..tse.evidence import coverage, select_events
from ..tse.reader import describe_sources, read
from ..tsm.capabilities import restriction
from ..v2_contracts import INVESTIGATION_EDITION_V4
from . import actions, records
from .access import authorize, current_sources, event, identity, manager
from .governance import pin_metadata
from .service import check_enabled


class Inquiry(Contract):
    anchor: Member | None = None
    release_id: Member | None = None
    scope_id: Key | None = None
    hypothesis: Key
    subject: Member
    start: AwareDatetime
    end: AwareDatetime
    known_at: AwareDatetime
    query_budget: int = Field(default=3, ge=1, le=8)
    row_budget: int = Field(default=30000, ge=1, le=100000)
    timeout_s: int = Field(default=30, ge=1, le=120)
    previous: Member | None = None


async def _anchor(s: AsyncSession, p: Principal, uid: str):
    graph = await records.load(s, p, uid)
    row = graph[uid]
    require(row.kind in {"observation", "analysis"} and row.actor_id == identity(p),
            "bad_anchor", "请选择有权限调查的原始观测或比较。")
    rel = await authorize(s, p, row.release_id, purpose="investigation")
    check_enabled(rel, {"C09"})
    notices = [n for n in await records.notices(s, graph) if n["kind"] != "reviewed"]
    invalidated = {op for n in notices for op in n["details"].get("operations", [])}
    require(not any(not n["details"].get("operations") for n in notices)
            and not invalidated.intersection({"C01", "C02"}),
            "invalid_anchor", "原件已更正或撤回，请从有效版本重新发起。")
    obs = row if row.kind == "observation" else graph[row.body["endpoints"]["target"]]
    point = obs.body["endpoint"]
    if row.kind == "analysis" and not row.body["analysis"]["options"]["groups"]:
        point = {**point, "groups": [], "cells": []}
    views = {k: v for k, v in row.body.get("analysis", {}).get("views", {}).items()
             if not restriction(rel.d.model, k, invalidated.union(rel.head.disabled))}
    costs = {k: len({link.source_id for link in links}) for k, links in rel.d.binding.evidence.items()}
    suggestions = drivers.propose(rel.d.model, point, obs.body["request"], views, costs)
    return rel, obs, point, suggestions


async def leads(s: AsyncSession, p: Principal, uid: str) -> Json:
    _, _, _, result = await _anchor(s, p, uid)
    return result


async def plan(s: AsyncSession, p: Principal, q: Inquiry) -> Json:
    require((q.anchor and not q.release_id and not q.scope_id) or (not q.anchor and q.release_id and q.scope_id),
            "anchor_required", "请选择一份观测，或一项已批准的对象和窗口。")
    obs, lead, asset = None, None, None
    if q.anchor:
        rel, obs, point, suggestions = await _anchor(s, p, q.anchor)
        lead = next((item for item in suggestions["candidates"]
                     if item["subject"] == q.subject and item["hypothesis"] == q.hypothesis), None)
    else:
        rel = await authorize(s, p, q.release_id, purpose="investigation")
        check_enabled(rel, {"C09"})
    d = rel.d
    require("C09" in d.model.policy.allowed and q.hypothesis in d.binding.evidence, "unknown_hypothesis",
            "未找到获批的证据规则。")
    rule = d.model.hypotheses[q.hypothesis]
    if obs:
        require(q.subject in drivers.members(point, obs.body["request"], rule.subject),
                "object_not_visible", "请先按对应角色分组或限定唯一成员。")
        lower, upper = (datetime.fromisoformat(point["window"][k]).astimezone(UTC) for k in ("from", "until"))
        lower -= timedelta(minutes=rule.before_minutes)
        upper += timedelta(minutes=rule.after_minutes)
    else:
        case = d.binding.inquiry_scopes.get(q.scope_id)
        require(case and case.subject == q.subject and case.hypothesis == q.hypothesis,
                "not_approved", "未获准直接调查此对象或假设。", status=403)
        lower, upper, asset = case.start, case.end, case.asset
    require(lower <= q.start < q.end <= upper and q.start < q.known_at <= utcnow(), "outside_window",
            "调查窗口超出获批区间，或知识截止时点无效。")
    previous = None
    if q.previous:
        prior_graph = await records.load(s, p, q.previous)
        prior = prior_graph[q.previous]
        require(prior.kind == "investigation" and prior.body.get("edition") != INVESTIGATION_EDITION_V4
                and prior.actor_id == identity(p) and prior.release_id == rel.row.id
                and not any(n["kind"] != "reviewed" for n in await records.notices(s, prior_graph)),
                "different_case", "请选择同一发布下的有效调查。")
        old = Inquiry.model_validate(prior.body["request"])
        require(q.known_at >= old.known_at and all(getattr(old, k) == getattr(q, k)
                for k in ("anchor", "scope_id", "subject", "hypothesis", "start", "end")),
                "different_case", "调查修订须保留对象、原件、假设与发生窗口，知识截止时点不能倒退。")
        previous = {k: prior.body["investigation"][k] for k in ("assessment", "minutes")}
        previous.update(known_at=old.known_at.isoformat(), id=prior.id, fingerprint=prior.fingerprint)
    links = {str(i): link for i, link in enumerate(d.binding.evidence[q.hypothesis])}
    source = await describe_sources(s, links, p)
    require(source["queries"] <= q.query_budget, "budget", "批准查询预算不足。")
    require(pin_metadata(source) == rel.row.manifest["contracts"]["evidence"][q.hypothesis],
            "evidence_binding_changed", "调查来源已变化，请重新确认。")
    context = {"request": q.wire(), "anchor_point": obs.id if obs else None, "asset": asset,
               "release": rel.context, "source": source, "lead": lead, "previous": previous,
               "shared_source": bool(obs and obs.body["vector"].keys() & source["vector"].keys()),
               "method_fingerprint": editions.active("investigation")["fingerprint"],
               "proposition": rule.proposition, "alternative": rule.alternative, "role": rule.subject,
               "limit": rule.evidence_limit, "checks": ["support", "contradict", "exposure", "coverage"],
               "required_support": rule.support if rule.require_all_support else [],
               "coverage": [coverage(link, d.binding.calendar, q.start, q.end, q.known_at)
                            for link in links.values()]}
    return {**context, "plan_id": digest([identity(p), p.key_id, p.mode, p.role, sorted(p.groups), context])}


async def investigate(s: AsyncSession, p: Principal, q: Inquiry, *, plan_id: str, key: str) -> str:
    intent = digest([q.wire(), plan_id])
    if prior := await actions.existing(s, p, "investigation", key, intent):
        return prior
    proposal = await plan(s, p, q)
    require(proposal["plan_id"] == plan_id, "stale_plan", "取证条件已改变，请重新审批。", status=409)
    rel = await authorize(s, p, proposal["release"]["release_id"], purpose="investigation")
    d = rel.d
    links = {str(i): link for i, link in enumerate(d.binding.evidence[q.hypothesis])}
    vector = proposal["source"]["vector"]
    action = await actions.reserve(s, p, rel, kind="investigation", purpose="investigation", key=key,
                                   intent=intent, vector=vector, budget={
                                       "queries": len(vector), "rows": q.row_budget, "timeout_s": q.timeout_s})
    async with actions.dispatch(s, p, action) as work:
        raw, receipts = await read(s, links, vector, p, periods=[], row_budget=q.row_budget, timeout=q.timeout_s,
                                   action=action.id, attempt=action.attempt, meter=work)
        events = await asyncio.to_thread(select_events, raw, links, start=q.start.astimezone(UTC),
                                         end=q.end.astimezone(UTC), cutoff=q.known_at.astimezone(UTC),
                                         subject=q.subject, calendar=d.binding.calendar, asset=proposal["asset"])
        context = {k: v for k, v in proposal.items() if k not in ("source", "release")}
        result = await asyncio.to_thread(assess, d.model.hypotheses[q.hypothesis], events, context=context)
        await current_sources(s, p, vector)
        await authorize(s, p, rel.row.id, purpose="investigation")
        # A revision re-reads its evidence. The prior judgement is linked in
        # context for comparison, never an input to the new assessment.
        parents = [q.anchor] if q.anchor else []
        investigation = actions.seal(s, p, rel, action, kind="investigation", parents=parents,
                                     material={"events": events}, body={"vector": vector, "receipts": receipts,
                                         "request": q.wire(), "investigation": result, "plan_id": plan_id})
        work.finish(investigation, queries=len(receipts), rows=sum(r["row_count"] for r in receipts))
    return investigation.id


async def verify(s: AsyncSession, p: Principal, uid: str) -> Json:
    row = (await records.load(s, p, uid))[uid]
    require(row.kind == "investigation", "invalid_kind", "请选择调查记录。")
    if row.body.get("edition") == INVESTIGATION_EDITION_V4:
        from .investigation_v4 import verify_investigation_v4
        return await verify_investigation_v4(s, p, uid)
    editions.check(row.body)
    rel = await authorize(s, p, row.release_id, historical=True)
    events = (await records.materials(s, row))["events"]
    result = row.body["investigation"]
    rule = rel.d.model.hypotheses[row.body["request"]["hypothesis"]]
    receipts = {r["query_id"]: r for r in row.body["receipts"]}
    for item in events:
        qid, index = item["coordinate"]
        receipt = receipts.get(qid)
        require(receipt and receipt["execution_id"] == row.action_id and receipt["source_id"] == item["source"]
                and not receipt["truncated"] and 0 <= index < receipt["row_count"],
                "invalid_coordinate", "证据坐标不属于原取证回执。")
    require(result["method"] == "evidence.interval_union/1" and result["context"]["request"] == row.body["request"]
            and await asyncio.to_thread(assess, rule, events, context=result["context"]) == result,
            "not_reproducible", "调查结果与封存材料不一致或原始方法已不可用。")
    return {"id": uid, "verified": True, "edition": result["method"], "scope": "authorized_events",
            "method_fingerprint": row.body["method_manifest"]["fingerprint"],
            "checks": ["identity", "exposure", "hypothesis", "support", "contradict", "limits"]}


async def annotate(s: AsyncSession, p: Principal, uid: str, reason: str) -> Json:
    manager(p)
    record = (await records.load(s, p, uid))[uid]
    require(record.kind == "investigation", "not_investigation", "请选择调查记录。")
    rule = (INVESTIGATION_EDITION_V4 if record.body.get("edition") == INVESTIGATION_EDITION_V4
            else record.body["investigation"]["rule"])
    review = event(p, uid, "reviewed", reason, rule=rule)
    s.add(review)
    await s.commit()
    return {"id": review.id, "reviewed": uid}
