"""Recover an approved rule without relying on a private modeling transcript."""
from __future__ import annotations

from ..contracts import Contract, Member, require
from ..tse.request import Request
from ..tsm.graph import Scoped
from . import learning, probing, records, service
from .access import authorize, identity, manager


class Revise(Contract):
    analysis: Member | None = None
    refresh: bool = False


class Restatement(Contract):
    release_id: Member
    plan_id: Member | None = None
    key: Member | None = None


async def fork(s, p, uid, body):
    manager(p)
    rel = await authorize(s, p, uid)
    d, m = rel.d, rel.d.model
    require(isinstance(d, Scoped), "learned_only", "请选择学习发布的正式定义。")
    program = d.program
    tables = {}
    for code, src in program.sources.items():
        choice = learning.Source(source_id=src.source_id, table=src.table)
        asset = (await learning.tables(s, [choice], p))["T1"]
        if not body.refresh:
            from app.db.models import SourceSnapshot
            snap = await s.get(SourceSnapshot, src.snapshot_id)
            require(snap and not snap.retired_at, "snapshot_expired", "原快照已到期，可选择同来源的新批次。")
            asset["snapshot_id"] = snap.id
            asset["columns"] = {c["name"]: str(c.get("type", "")) for c in snap.schema_cache["tables"][src.table]["columns"]
                                if c["name"] in asset["columns"]}
        tables[code] = asset
    material = f"已发布的业务定义（版本 {rel.row.version}）：{m.name}，单位 {m.unit}。{program.rule.meaning}\n依据：{program.rule.quote}"
    feedback = lead = None
    if body.analysis:
        row = (await records.load(s, p, body.analysis))[body.analysis]
        require(row.kind == "analysis" and row.release_id == uid, "wrong_source", "请从同一发布的原件发起修订。")
        prior = await probing.latest(s, p, row.id)
        feedback = {"record": row.id, "probe": prior.id if prior else None}
        if prior:
            lead = prior.details["next"]
    base = {"name": m.name, "unit": m.unit, "fact": program.fact.wire(), "roster": program.roster.wire(),
            "types": {col: spec.kind for col, spec in program.domains.items()
                       if col not in (*program.fact.keys, program.fact.day)},
            "axes": {col: m.dimensions[k].label for k, col in program.roles.items()}, "rule": program.rule.wire()}
    state = {"zone": d.binding.calendar.zone, "object": m.object_id, "tables": tables, "materials": material, "previous": uid, "base": base,
             "readers": d.binding.readers, "feedback": feedback, "lead": lead,
             "question": "请说明要纠正的业务决定，未涉及的规则沿用原版本。"}
    if body.refresh:
        from app.ledger.docdraft import verify_quote
        location = verify_quote(material, program.rule.quote)
        require(location, "quotation", "未能还原批准的口径依据。")
        state.update(proposal={**{k: v for k, v in base.items() if k != "rule"},
                               "variants": [base["rule"]], "unresolved": [], "question": ""},
                     locations=[list(location)], probes=[], audit={"inherited": uid},
                     question="已沿用原批准定义。请试算新批次后复核是否需要调整。")
    return await learning.save(s, p, None, state)



async def restate(s, p, uid, body):
    graph = await records.load(s, p, uid)
    row = graph[uid]
    require(row.kind == "analysis" and row.actor_id == identity(p), "wrong_anchor", "请从本人获准的分析重述。")
    prior = await authorize(s, p, row.release_id, historical=True)
    rel = await authorize(s, p, body.release_id, purpose="restate")
    require(isinstance(prior.d, Scoped) and isinstance(rel.d, Scoped) and prior.row.family == rel.row.family
            and prior.row.id != rel.row.id and rel.head.release_id == rel.row.id,
            "wrong_lineage", "只能沿同一个已修订定义，按当前有效版本独立重述。")
    previous = Request.model_validate(row.body["request"])
    require(prior.d.program.domains or (not previous.question and not previous.filters),
            "legacy_scope", "旧版没有可复核的原话逻辑或字段类型，请按当前定义重新提出带条件的问题。")
    q = previous.model_copy(update={"release_id": rel.row.id, "question": ""})
    # New request keeps the observed windows and member restrictions. A change of
    # identity, role label or unit cannot masquerade as a simple rule revision.
    old, new = prior.d.program, rel.d.program
    require(prior.d.model.unit == rel.d.model.unit and prior.d.model.format == rel.d.model.format
            and prior.d.binding.calendar == rel.d.binding.calendar and old.fact == new.fact and
            old.sources[old.fact.table].source_id == new.sources[new.fact.table].source_id and
            all(k in rel.d.model.dimensions and prior.d.model.dimensions[k] == rel.d.model.dimensions[k]
                for k in [*q.groups, *(f.dimension for f in q.filters)]),
            "non_comparable", "身份、时间、单位或受限角色已变更，请独立提出新问题。")
    planned = await service.prepare(s, p, q, purpose="restate")
    origin = {"kind": "restate", "original": uid, "version": prior.row.version,
              "original_hash": row.fingerprint, "same_batch": old.sources == new.sources}
    if not body.plan_id:
        return {"plan": records.public_plan(planned.plan, builder=p.at_least("builder")), "origin": origin,
                "before": old.rule.meaning, "after": new.rule.meaning}
    require(body.key, "no_key", "重述需要唯一的操作编号。")
    result = await service.execute(s, p, q, plan_id=body.plan_id, key=body.key, purpose="restate", origin=origin)
    return await records.present(s, p, result)
