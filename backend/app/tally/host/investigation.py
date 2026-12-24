"""Host-owned investigation approval, resource budget, immutable assessment and review."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from pydantic import AwareDatetime, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal
from app.db.base import utcnow

from .. import editions
from ..contracts import Contract, Json, Key, Member, digest, require
from ..tae.investigation import assess
from ..tse.evidence import select_events
from ..tse.reader import describe_sources, read
from . import actions, records
from .access import authorize, current_sources, event, identity, manager
from .governance import pin_metadata
from .service import check_enabled


class Inquiry(Contract):
    anchor: Member
    hypothesis: Key
    subject: Member
    start: AwareDatetime
    end: AwareDatetime
    known_at: AwareDatetime
    query_budget: int = Field(default=3, ge=1, le=8)
    row_budget: int = Field(default=30000, ge=1, le=100000)
    timeout_s: int = Field(default=30, ge=1, le=120)
    previous: Member | None = None


async def plan(s: AsyncSession, p: Principal, q: Inquiry) -> Json:
    graph = await records.load(s, p, q.anchor)
    row = graph[q.anchor]
    require(row.kind in {"observation", "analysis"} and row.actor_id == identity(p),
            "bad_anchor", "请选择有权限调查的原始观测或比较。")
    require(not any(n["kind"] != "reviewed" for n in await records.notices(s, graph)),
            "invalid_anchor", "原件已更正或撤回，请从有效版本重新发起。")
    rel = await authorize(s, p, row.release_id, purpose="investigation")
    check_enabled(rel, {"C09"})
    d = rel.d
    require("C09" in d.model.policy.allowed and q.hypothesis in d.binding.evidence, "unknown_hypothesis",
            "未找到获批的证据规则。")
    rule = d.model.hypotheses[q.hypothesis]
    obs = row if row.kind == "observation" else graph[row.body["endpoints"]["target"]]
    endpoint = obs.body["endpoint"]
    groups = endpoint["groups"]
    if rule.subject in groups:
        eligible = {r["members"][groups.index(rule.subject)] for r in endpoint["cells"]}
    else:
        eligible = {f["members"][0] for f in obs.body["request"]["filters"] if f["dimension"] == rule.subject
                    and f["op"] == "in" and len(f["members"]) == 1}
    require(q.subject in eligible, "object_not_visible", "调查对象无法回指到原观测，请先按对应角色分组或限定唯一成员。")
    window = endpoint["window"]
    lower, upper = (datetime.fromisoformat(window[k]).astimezone(UTC) for k in ("from", "until"))
    require(lower - timedelta(minutes=rule.before_minutes) <= q.start < q.end <= upper + timedelta(
        minutes=rule.after_minutes) and q.start < q.known_at <= utcnow(), "outside_window",
        "调查窗口超出获批区间，或知识截止时点无效。")
    if q.previous:
        prior = (await records.load(s, p, q.previous))[q.previous]
        require(prior.kind == "investigation" and prior.actor_id == identity(p)
                and all(prior.body["request"][k] == q.wire()[k] for k in ("anchor", "subject", "hypothesis")),
                "different_case", "不能关联不同观测、假设或主体的调查。")
    links = {str(i): link for i, link in enumerate(d.binding.evidence[q.hypothesis])}
    source = await describe_sources(s, links, p)
    require(source["queries"] <= q.query_budget, "budget", "批准查询预算不足。")
    require(pin_metadata(source) == rel.row.manifest["contracts"]["evidence"][q.hypothesis],
            "evidence_binding_changed", "调查来源已变化，请重新确认。")
    context = {"request": q.wire(), "anchor_point": obs.id, "release": rel.context, "source": source,
               "method_fingerprint": editions.active("investigation")["fingerprint"],
               "proposition": rule.proposition, "alternative": rule.alternative, "role": rule.subject,
               "limit": rule.evidence_limit, "checks": ["support", "contradict", "exposure", "coverage"],
               "coverage": [link.coverage.wire() if link.coverage else None for link in links.values()]}
    return {**context, "plan_id": digest([identity(p), context])}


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
        events = select_events(raw, links, start=q.start.astimezone(UTC), end=q.end.astimezone(UTC),
                               cutoff=q.known_at.astimezone(UTC), subject=q.subject, calendar=d.binding.calendar)
        context = {k: v for k, v in proposal.items() if k not in ("source", "release")}
        result = assess(d.model.hypotheses[q.hypothesis], events, context=context)
        await current_sources(s, p, vector)
        await authorize(s, p, rel.row.id, purpose="investigation")
        parents = [q.anchor] + ([q.previous] if q.previous else [])
        investigation = actions.seal(s, p, rel, action, kind="investigation", parents=parents,
                                     material={"events": events}, body={"vector": vector, "receipts": receipts,
                                         "request": q.wire(), "investigation": result, "plan_id": plan_id})
        work.finish(investigation, queries=len(receipts), rows=sum(r["row_count"] for r in receipts))
    return investigation.id


async def verify(s: AsyncSession, p: Principal, uid: str) -> Json:
    row = (await records.load(s, p, uid))[uid]
    require(row.kind == "investigation", "invalid_kind", "请选择调查记录。")
    editions.check(row.body)
    rel = await authorize(s, p, row.release_id, historical=True)
    events = (await records.materials(s, row))["events"]
    result = row.body["investigation"]
    rule = rel.d.model.hypotheses[row.body["request"]["hypothesis"]]
    require(result["method"] == "evidence.interval_union/1"
            and assess(rule, events, context=result["context"]) == result,
            "not_reproducible", "调查结果与封存材料不一致或原始方法已不可用。")
    return {"id": uid, "verified": True, "edition": result["method"], "scope": "authorized_events",
            "method_fingerprint": row.body["method_manifest"]["fingerprint"],
            "checks": ["identity", "exposure", "hypothesis", "support", "contradict", "limits"]}


async def annotate(s: AsyncSession, p: Principal, uid: str, reason: str) -> Json:
    manager(p)
    record = (await records.load(s, p, uid))[uid]
    require(record.kind == "investigation", "not_investigation", "请选择调查记录。")
    review = event(p, uid, "reviewed", reason, rule=record.body["investigation"]["rule"])
    s.add(review)
    await s.commit()
    return {"id": review.id, "reviewed": uid}
