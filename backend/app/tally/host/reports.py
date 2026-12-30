"""Issue from verified structured claims. A report fixes points, order and audience projection."""
from __future__ import annotations

from typing import Literal

from pydantic import Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal
from app.cluster.mutex import lock
from app.db.base import new_id
from app.db.models_tally import TallyDelivery, TallyRecord
from app.engine.issuance import decide_tier

from .. import editions
from ..contracts import Contract, Json, Label, Member, Operation, Refusal, digest, require
from ..tae.analysis import claim
from ..v2_contracts import DefinitionGraph, INVESTIGATION_EDITION_V4
from . import actions, correction, cutover, investigation, records, service, versions
from .access import authorize, event, identity, presented_descriptor, resolve_person, signer

EDITION = "tally.report/1"
VERIFIERS = {"analysis": service.verify, "investigation": investigation.verify, "version": versions.verify}


class Issue(Contract):
    points: list[Member] = Field(min_length=1, max_length=50)
    key: Member


class Change(Contract):
    reason: Label
    replacement: Member | None = None
    operation: Operation | None = None


class Delivery(Contract):
    channel: Literal["inbox", "export"] = "inbox"
    username: Label | None = None
    replaces: Member | None = None


def panel(row: TallyRecord, graph: dict[str, TallyRecord]) -> Json:
    """Only allowlisted fields enter audience and offline projections."""
    body = row.body
    fixed = {"record_id": row.id, "fingerprint": row.fingerprint, "kind": row.kind,
             "method_fingerprint": body["method_manifest"]["fingerprint"],
             "at": row.created_at.isoformat(), "release": row.release_id, "run_id": row.run_id,
             "basis": [{"id": k, "fingerprint": graph[k].fingerprint} for k in row.parents]}
    if row.kind == "analysis":
        analysis = body["analysis"]
        point = graph[body["endpoints"]["target"]].body["endpoint"]
        views = {}
        for op, view in analysis["views"].items():
            views[op] = {k: v for k, v in view.items() if k not in {"basis_table", "proofs"}}
        items = [{**c, "required": next(n["required"] for n in analysis["needs"]
                                        if n["operation"] == c["kind"])} for c in analysis["claims"]]
        grouped = any(c["kind"] == "C02" for c in items)
        return {**fixed, "claims": items, "method": analysis["edition"], "window": point["window"],
                "filters": [{k: f[k] for k in ("dimension", "op", "members")} for f in body["request"]["filters"]],
                "reference": graph[body["endpoints"]["reference"]].body["endpoint"]["window"]
                if "reference" in body["endpoints"] else {k: v for k, v in (body.get("approval") or {}).items()
                                                          if k in ("id", "kind", "label", "revision", "period")},
                "groups": point["groups"] if grouped else [], "cells": [
                    {k: c[k] for k in ("members", "labels", "value")} for c in point["cells"]] if grouped else [],
                "checks": analysis["checks"], "missing": analysis["missing"], "views": views,
                "tier": body["tier"], "value": point["parent"]["value"], "comparison": analysis["comparison"]}
    if row.kind == "investigation":
        result = body["investigation"]
        if body.get("edition") == INVESTIGATION_EDITION_V4:
            payload = {k: result[k] for k in ("known_at", "window_start", "window_end", "causal_boundary",
                                               "unknown_alternatives_notice", "stopping_reason")}
            payload["directions"] = [[p["direction"] for p in h["predictions"]] for h in result["hypotheses"]]
            # Preserve the report panel's single-proposition vocabulary. Count
            # predictions on each side, including a refutation by closed absence.
            predictions = [p for h in result["hypotheses"] for p in h["predictions"]]
            assessment = {"confirmed": "supported", "refuted": "contradicted", "conflict_requires_review": "conflict"}
            defect = any(h["status"] == "supported" and (h["is_definition_defect"] or h["origin"] == "definition_defect")
                         for h in result["hypotheses"])
            outcome = "definition_amendment_required" if defect else result["stopping_reason"]
            gaps = dict.fromkeys(gap for probe in result["probes"] for gap in probe["coverage_proof"]["gaps"])
            payload.update(
                subject=result["subject"], start=result["window_start"], end=result["window_end"], stopping_reason=outcome,
                proposition="竞争假设的预测核验", assessment=assessment.get(outcome, "unresolved"),
                support=sum(p["direction"] in ("supported", "conflicted") for p in predictions),
                contradict=sum(p["direction"] in ("refuted", "conflicted") for p in predictions),
                gaps=list(gaps), alternative=result["unknown_alternatives_notice"],
                limit=result["causal_boundary"]["disclosure"],
            )
            c = claim("C09", row.id, [row.id], payload, limit=result["causal_boundary"]["disclosure"])
            return {**fixed, "method": INVESTIGATION_EDITION_V4, "claims": [{**c, "required": True}],
                    "tier": "formal" if outcome in ("confirmed", "refuted") else "degraded"}
        q = body["request"]
        payload = {k: result[k] for k in ("method", "proposition", "alternative", "assessment", "gaps",
                                           "coverage_confirmed", "response_minutes", "window_basis",
                                           "distinct_origins", "minutes", "limit", "stop")}
        payload["asset"] = result["context"]["asset"]
        payload.update({k: q[k] for k in ("subject", "start", "end", "known_at", "hypothesis")})
        payload.update(support=len(result["support"]), contradict=len(result["contradict"]))
        c = claim("C09", row.id, [row.id], payload, limit=result["claim_limit"])
    else:
        result = body["version_analysis"]
        payload = {k: v for k, v in result.items() if k != "cells"}
        payload["cells"] = {k: {f: v[f] for f in ("rules", "input", "window", "value")}
                            for k, v in result["cells"].items()}
        c = claim("C10", row.id, [row.id], payload, limit="仅解释获批共同域内的规则与输入变化。")
    return {**fixed, "method": result["method"], "claims": [{**c, "required": True}], "tier": "formal"}


def compose(panels: list[Json]) -> Json:
    missing, expected, gaps = [], [], []
    for item in panels:
        if item["tier"] == "withheld":
            missing.append(item["record_id"])
        if item["tier"] == "degraded":
            expected.append(item["record_id"])
        if not item["claims"] or any(c["status"] != "verified" for c in item["claims"]):
            gaps.append(item["record_id"])
        search = item.get("views", {}).get("C08")
        if search and not search["complete"]:
            expected.append(item["record_id"])
    grade = decide_tier(missing_required=missing, missing_expected=expected,
                        unmatched=[], gaps=gaps, strict=True)
    return {"edition": EDITION, "panels": panels, "tier": grade, "missing": missing, "limits": expected,
            "points": [item["record_id"] for item in panels],
            "claims": [c["id"] for item in panels for c in item["claims"]]}


async def issue(s: AsyncSession, p: Principal, q: Issue, *, active_run: str | None = None) -> str:
    require(len(set(q.points)) == len(q.points), "duplicate_point", "报告不能重复引用同一原件。")
    intent = digest([q.points, EDITION, active_run] if active_run else [q.points, EDITION])
    if done := await actions.existing(s, p, "report", q.key, intent):
        await records.ensure_unpaused(s, [done, *q.points])
        existing = await records.original(s, done)
        await cutover.enforce_release_cutover(s, p, existing.release_id, surface="weekly_report", purpose="report")
        return done
    first = (await records.load(s, p, q.points[0], active_run=active_run))[q.points[0]]
    rel = await authorize(s, p, first.release_id, purpose="report")
    await cutover.enforce_release_cutover(s, p, first.release_id, surface="weekly_report", purpose="report")
    action = await actions.reserve(s, p, rel, kind="report", purpose="report", key=q.key, intent=intent, vector={},
                                   budget={"queries": 0, "points": len(q.points), "timeout_s": 180})
    async with actions.dispatch(s, p, action) as work:
        panels, dependencies = [], {}
        for uid in q.points:
            graph = await records.load(s, p, uid, active_run=active_run)
            row = graph[uid]
            require(row.release_id == first.release_id and row.kind in VERIFIERS and row.actor_id == identity(p),
                    "incompatible_point", "请使用同一发布下本人生成的分析、调查或跨版结果。")
            await records.ensure_unpaused(s, [uid])
            require(not any(n["kind"] != "reviewed" for n in await records.notices(s, graph, p=p)),
                    "withdrawn", "所选结果已经更正或撤回，不能签发。")
            for rid in {r.release_id for r in graph.values()}:
                await authorize(s, p, rid, purpose="report", historical=True)
            if active_run:
                require(row.run_id == active_run and row.kind == "analysis", "different_run", "报告仅接受本次运行的语义结果。")
                await service.verify(s, p, uid, active_run=active_run)
            else:
                await VERIFIERS[row.kind](s, p, uid)
            item = panel(row, graph)
            service.check_enabled(rel, {c["kind"] for c in item["claims"]})
            panels.append(item)
            dependencies.update(graph)
        require(len(dependencies) < 500, "dependency_limit", "报告引用的原件过多，请分批出具。")
        report = compose(panels)
        row = actions.seal(s, p, rel, action, kind="report", parents=q.points,
                           body={"report": report, "tier": report["tier"]}, run_id=active_run)
        work.finish(row, queries=0, points=len(panels))
    return row.id


async def verify(s: AsyncSession, p: Principal, uid: str) -> Json:
    graph = await records.load(s, p, uid)
    root = graph[uid]
    require(root.kind == "report", "not_report", "请选择报告。")
    editions.check(root.body)
    actual = compose([panel(graph[k], graph) for k in root.parents])
    require(actual == root.body["report"], "report_mismatch", "报告与原始声明或点集不一致。")
    owned = root.actor_id == identity(p)
    if owned:
        for key in root.parents:
            await VERIFIERS[graph[key].kind](s, p, key)
    return {"id": uid, "verified": True, "edition": actual["edition"], "points": len(actual["panels"]),
            "method_fingerprint": root.body["method_manifest"]["fingerprint"],
            "checks": ["identity", "points", "claims", "limits", "issuance"] + (["sources"] if owned else []),
            "scope": "points_and_methods" if owned else "fixed_projection", "notices": [
                n["kind"] for n in await records.notices(s, graph, p=p) if n["kind"] != "reviewed"]}


async def correct(s: AsyncSession, p: Principal, uid: str, q: Change) -> Json:
    async with lock("tally-distribution"):
        graph = await records.load(s, p, uid)
        row = graph[uid]
        require(row.actor_id == identity(p), "not_owner", "只有出具人可以撤回或更正。", status=403)
        operations = []
        if q.operation:
            require(row.kind == "analysis" and q.operation in {c["kind"] for c in row.body["analysis"]["claims"]},
                    "not_claim", "指定声明不属于本次分析。")
            from ..tsm.capabilities import dependencies
            rel = await authorize(s, p, row.release_id, historical=True)
            operations = sorted({c["kind"] for c in row.body["analysis"]["claims"]
                                 if q.operation in dependencies(rel.d.model, c["kind"])})
        if q.replacement:
            other = await records.load(s, p, q.replacement)
            replacement = other[q.replacement]
            require(uid not in other and replacement.actor_id == identity(p) and row.kind == replacement.kind
                    and replacement.created_at > row.created_at
                    and row.body.get("edition") == replacement.body.get("edition")
                    and not any(n["kind"] != "reviewed" for n in await records.notices(s, other, p=p))
                    and replacement.body.get("tier") != "withheld",
                    "different_coordinate", "更正需选择同一范围、期间和用途的较新独立有效原件。")
            await correction.check(s, p, row, replacement, graph, other, q.operation)
        existing = [n for n in await records.notices(s, graph, p=p)
                    if n["kind"] in ("corrected", "withdrawn") and n["record_id"] == uid]
        for n in existing:
            if n["details"]["operations"] == operations and n["details"].get("replacement") == q.replacement:
                return n
            require(operations and n["details"]["operations"] and q.operation not in n["details"]["operations"],
                    "already_changed", "原件或指定声明已经更新。", status=409)
        change = event(p, uid, "corrected" if q.replacement else "withdrawn", q.reason,
                       replacement=q.replacement, operations=operations)
        s.add(change)
        await s.commit()
        return {"id": change.id, "record_id": uid, "kind": change.kind, "details": change.details}


def delivery_info(row: TallyDelivery) -> Json:
    return {"id": row.id, "record_id": row.record_id, "channel": row.channel,
            "replaces": row.replaces, "created_at": row.created_at.isoformat(), "issuer": row.actor,
            "recipient": row.projection["recipient"], "fingerprint": row.projection["fingerprint"]}


async def deliver(s: AsyncSession, p: Principal, uid: str, q: Delivery) -> Json:
    require(p.via != "key" and (q.channel == "inbox" or not q.username), "channel_denied",
            "导出仅限本人，分发需要工作区登录身份。", status=403)
    person = await resolve_person(s, name=q.username) if q.username else p
    who = identity(person)
    async with lock("tally-distribution"):
        graph = await records.load(s, p, uid)
        row = graph[uid]
        require(row.kind == "report" and row.actor_id == identity(p), "not_report", "请选择本人出具的报告。")
        await records.ensure_unpaused(s, [uid, *row.parents])
        rel = await authorize(s, p, row.release_id, purpose="report")
        await cutover.enforce_release_cutover(s, p, row.release_id, surface="weekly_report", purpose="report")
        report = row.body["report"]
        require(report["tier"] != "withheld" and not any(n["kind"] != "reviewed"
                for n in await records.notices(s, graph, p=p)), "withheld", "该报告已暂停出具，禁止导出或分发。")
        service.check_enabled(rel, {c["kind"] for item in report["panels"] for c in item["claims"]})
        try:
            await records.load(s, person, uid, recipient=True)
        except Refusal:
            raise Refusal("recipient_denied", "收件人当前无权读取完整报告。", status=403) from None
        if q.replaces:
            prior = await s.get(TallyDelivery, q.replaces)
            require(prior and prior.actor_id == identity(p) and prior.recipient == who and prior.channel == q.channel,
                    "different_recipient", "更正交付必须对应同一收件人和渠道。")
            previous = await records.load(s, p, prior.record_id)
            require(any(n["record_id"] == prior.record_id and n["details"].get("replacement") == uid
                        for n in await records.notices(s, previous, p=p)), "no_correction", "未找到原报告的有效更正。")
        metric = None
        if q.channel == "export" and isinstance(rel.d, DefinitionGraph):
            metric = await presented_descriptor(s, p, rel)
        key = digest([uid, who, q.channel])
        receipt = await s.scalar(select(TallyDelivery).where(TallyDelivery.dedupe == key))
        if not receipt:
            projection = {"recipient": person.username if who != "off" else "本地工作区", "fingerprint": row.fingerprint,
                          "report": digest(report), "points": row.parents, "claims": report["claims"]}
            receipt = TallyDelivery(id=new_id(), **signer(p), dedupe=key, record_id=uid, recipient=who,
                                    channel=q.channel, replaces=q.replaces, projection=projection)
            s.add(receipt)
            await s.commit()
        require(receipt.replaces == q.replaces, "delivery_exists", "该版本已交付，无法重复登记。", status=409)
        info = delivery_info(receipt)
        if q.channel == "export":
            return {"delivery": info, "report": report, "metric": {
                "id": rel.row.object_id, "name": metric["name"] if metric else rel.d.model.name,
                "release": row.release_id, "manifest": rel.row.fingerprint,
                "unit": metric["unit"] if metric else rel.d.model.unit,
                "format": metric["format"] if metric else rel.d.model.format},
                    "expires_at": min(item.expires_at for item in graph.values()).isoformat(),
                    "notice": "离线文件固定于交付时点。复用前请在工作区核对更正、授权和留存状态。"}
        return {"delivery": info}


async def deliveries(s: AsyncSession, p: Principal, limit: int) -> list[Json]:
    who = identity(p)
    rows = await s.scalars(select(TallyDelivery).where(or_(TallyDelivery.recipient == who, TallyDelivery.actor_id == who))
                           .order_by(TallyDelivery.created_at.desc()).limit(limit))
    result = []
    for row in rows:
        try:
            graph = await records.load(s, p, row.record_id)
            updates = [n for n in await records.notices(s, graph, p=p) if n["kind"] != "reviewed"]
            info = {**delivery_info(row), "updates": len(updates), "outgoing": row.actor_id == who}
            if info["outgoing"]:
                info["replacement"] = next((n["details"]["replacement"] for n in updates
                                             if n["record_id"] == row.record_id and n["kind"] == "corrected"), None)
            result.append(info)
        except Refusal:
            result.append({"id": row.id, "created_at": row.created_at.isoformat(), "unavailable": True})
    return result
