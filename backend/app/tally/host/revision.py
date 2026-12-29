"""Recover an approved rule without relying on a private modeling transcript."""
from __future__ import annotations

from ..contracts import Contract, Member, digest, require
from ..tse.request import Request
from ..v2_contracts import BiTemporalMode, DefinitionGraph, ExecutionRequestV2
from ..tsm.graph import Scoped
from . import access, learning, probing, records, service
from .access import KnowledgeInstant, authorize, identity, manager


class Revise(Contract):
    analysis: Member | None = None
    refresh: bool = False


class Restatement(Contract):
    release_id: Member
    plan_id: Member | None = None
    key: Member | None = None
    as_of_before: KnowledgeInstant | None = None
    as_of_after: KnowledgeInstant | None = None
    mode: BiTemporalMode = "ordered_data_first"


async def fork(s, p, uid, body):
    manager(p)
    rel = await authorize(s, p, uid)
    if isinstance(rel.d, DefinitionGraph):
        return await _fork_graph(s, p, rel, body)
    d, m = rel.d, rel.d.model
    require(isinstance(d, Scoped), "learned_only", "请选择学习发布的正式定义。")
    program = d.program
    tables = {}
    for code, src in program.sources.items():
        choice = learning.Source(source_id=src.source_id, table=src.table)
        asset = (await learning.tables(s, [choice], p))["T1"]
        if not body.refresh and src.snapshot_id:
            from app.db.models import SourceSnapshot
            snap = await s.get(SourceSnapshot, src.snapshot_id)
            require(snap and not snap.retired_at, "snapshot_expired", "原快照已到期，可选择同来源的新批次。")
            asset["snapshot_id"] = snap.id
            asset["columns"] = {c["name"]: str(c.get("type", "")) for c in snap.schema_cache["tables"][src.table]["columns"]
                                if c["name"] in asset["columns"]}
        asset["column_order"] = list(asset["columns"])
        tables[code] = asset
    if batch := program.evidence.get("control", {}).get("batch"):
        source = learning.Source(source_id=batch["source_id"], table=batch["control_table"])
        control = program.evidence["control"]
        tables[control.get("batch_tag", control["tag"])] = (await learning.tables(s, [source], p))["T1"]
    prefix = (f"已发布的业务定义（版本 {rel.row.version}）：{m.name}，单位 {m.unit}。"
              f"{access.describe(rel.d)[0]}\n依据：")
    material = prefix + program.rule.quote
    feedback = lead = None
    if body.analysis:
        row = (await records.load(s, p, body.analysis))[body.analysis]
        require(row.kind in {"analysis", "analysis_v2"} and row.release_id == uid,
                "wrong_source", "请从同一发布的原件发起修订。")
        checked = await probing.latest(s, p, row.id)
        feedback = {"record": row.id, "probe": checked.id if checked else None}
        lead = checked.details["next"] if checked else None
    base = {"name": m.name, "unit": m.unit, "fact": program.fact.wire(), "roster": program.roster.wire() if program.roster else None,
            "types": {col: spec.kind for col, spec in program.domains.items()
                       if col not in (*program.fact.keys, program.fact.day)},
            "axes": {col: m.dimensions[k].label for k, col in program.roles.items()}, "rule": dict(program.rule.wire(), meaning=access.describe(d)[0][:180])}
    state = {"zone": d.binding.calendar.zone, "object": m.object_id, "tables": tables, "materials": material, "previous": uid, "base": base,
             "readers": d.binding.readers, "feedback": feedback, "lead": lead,
             "question": "请说明要纠正的业务决定，未涉及的规则沿用原版本。"}
    if body.refresh:
        # A repeated string in the displayed description is not the source quote.
        location = (len(prefix), len(material))
        require(program.rule.quote.strip(), "quotation", "未能还原批准的口径依据。")
        state.update(refresh=True, proposal={**{k: v for k, v in base.items() if k != "rule"},
                               "variants": [base["rule"]], "unresolved": [], "question": ""},
                     locations=[list(location)], probes=[], audit={"inherited": uid},
                     question="", source_log=[dict(kind="release", release=uid, digest=digest(material),
                                                   base=digest(base), fingerprint=rel.row.fingerprint,
                                                   start=0, end=len(material), revision=1, actor=identity(p))],
                     interview_open=False)
    return await learning.save(s, p, None, state)



async def restate(s, p, uid, body):
    graph = await records.load(s, p, uid)
    row = graph[uid]
    require(row.kind in {"analysis", "analysis_v2"} and row.actor_id == identity(p),
            "wrong_anchor", "请从本人获准的分析重述。")
    prior = await authorize(s, p, row.release_id, historical=True)
    rel = await authorize(s, p, body.release_id, purpose="restate")
    if body.as_of_before or body.as_of_after:
        from . import versions
        require(row.kind == "analysis_v2" and body.as_of_after, "wrong_anchor", "请使用带知识时点的统一图原件。")
        original = ExecutionRequestV2.model_validate(row.body["request"])
        require(original.as_of and (not body.as_of_before or original.as_of == body.as_of_before),
                "wrong_anchor", "重述须沿用原件的原报知识时点。")
        request = versions.BiTemporalRequest(
            original_release_id=prior.row.id, current_release_id=rel.row.id, period=original.period,
            as_of_before=original.as_of, as_of_after=body.as_of_after, mode=body.mode,
            groups=original.groups, scope_filters=original.scope_filters, key=body.key)
        return (await versions.restate_bitemporal(s, p, request, anchor_id=uid)).wire()
    require(isinstance(prior.d, (Scoped, DefinitionGraph)) and isinstance(rel.d, (Scoped, DefinitionGraph))
            and prior.row.family == rel.row.family and prior.row.id != rel.row.id and rel.head.release_id == rel.row.id,
            "wrong_lineage", "只能沿同一个已修订定义，按当前有效版本独立重述。")
    if row.kind == "analysis_v2":
        await service.verify_v2(s, p, uid)
        request = ExecutionRequestV2.model_validate(row.body["request"]).model_copy(
            update={"release_id": rel.row.id, "purpose": "restate"})
        if not body.plan_id:
            plan = await service.plan_v2(s, p, request, anchor_id=uid)
            return {"plan": plan, "origin": plan["origin"],
                    "before": access.describe(prior.d)[0], "after": access.describe(rel.d)[0]}
        require(body.key, "no_key", "重述需要唯一的操作编号。")
        return await service.execute_v2(s, p, request, plan_id=body.plan_id, key=body.key, anchor_id=uid)
    previous = Request.model_validate(row.body["request"])
    from ..tsm.identity import restatement
    old, new = prior.d.program, rel.d.program
    if previous.question:
        from .intent import check_reading
        check_reading((row.body.get("plan") or {}).get("context", {}).get("intent"), previous, prior, actor_id=row.actor_id)
    observed = row.body["analysis"]["options"]["groups"]
    changes = restatement(prior.d, rel.d, [*observed, *previous.groups, *(f.dimension for f in previous.filters)])
    q = previous.model_copy(update={"release_id": rel.row.id, "question": "", "groups": observed or previous.groups})
    planned = await service.prepare(s, p, q, purpose="restate")
    origin = {"kind": "restate", "original": uid, "version": prior.row.version,
              "original_hash": row.fingerprint, "prior_request": previous.wire(), "semantic_changes": changes,
              "fixed_groups": q.groups, "same_batch": old.sources == new.sources}
    if not body.plan_id:
        return {"plan": records.public_plan(planned.plan, builder=p.at_least("builder"), definition=rel.d),
                "origin": origin,
                "before": access.describe(prior.d)[0], "after": access.describe(rel.d)[0]}
    require(body.key, "no_key", "重述需要唯一的操作编号。")
    result = await service.execute(s, p, q, plan_id=body.plan_id, key=body.key, purpose="restate", origin=origin)
    return await records.present(s, p, result)


async def _fork_graph(s, p, rel, body):
    """Retain approved tags, full lifecycle and per-fact mappings on refresh."""
    graph = rel.d
    meta = graph.provenance
    proposal = meta["proposal"]
    require(not body.analysis, "wrong_source", "请直接从统一图发布发起修订。")
    tables = {}
    for tag, ref in meta["sources"].items():
        choice = learning.Source(source_id=ref["source_id"], table=ref["table"])
        table = (await learning.tables(s, [choice], p))["T1"]
        require(body.refresh or table["snapshot_id"] == ref["snapshot_id"], "snapshot_expired", "原快照已切换，请刷新批次。")
        tables[tag] = table
    quote = proposal["variants"][0]["quote"]
    prefix = f"已发布的业务定义（版本 {rel.row.version}）：{graph.name}。{access.describe(graph)[0]}\n依据："
    material = prefix + quote
    base = {k: v for k, v in proposal.items() if k not in ("variants", "question", "unresolved")}
    base["rule"] = proposal["variants"][0]
    state = dict(zone=graph.binding.calendar.zone, object=graph.object_id, space_id=graph.space_id,
                 tables=tables, materials=material, previous=rel.row.id, base=base, readers=graph.binding.readers,
                 question="请说明要纠正的业务决定，未涉及的规则沿用原版本。")
    if meta.get("published_metrics"):
        state["published_metrics"] = await learning.published_metrics(
            s, p, meta["published_metrics"], zone=state["zone"], object_id=state["object"], previous=rel.row.id)
    if body.refresh:
        state.update(refresh=True, proposal=proposal, locations=[[len(prefix), len(material)]], probes=[],
                     audit={"inherited": rel.row.id}, question="", interview_open=False,
                     source_log=[dict(kind="release", release=rel.row.id, digest=digest(material), base=digest(base),
                                      fingerprint=rel.row.fingerprint, start=0, end=len(material), revision=1, actor=identity(p))])
    return await learning.save(s, p, None, state)
