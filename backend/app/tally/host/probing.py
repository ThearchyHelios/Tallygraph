"""Short, bounded investigations from an actual contribution, not a configured dashboard."""
from __future__ import annotations

from typing import Literal

from pydantic import Field
from sqlalchemy import select

from app.cluster.mutex import lock
from app.data.rls import has_rls_policies
from app.data.table_versions import pin_lock
from app.db.models import DataSource, SourceSnapshot
from app.db.models_tally import TallyEvent, TallyPin
from app.ledger.docdraft import verify_quote

from ..contracts import Contract, Label, Member, Refusal, digest, require
from .. import editions
from ..tsm import predicates
from ..tsm.identity import predicate
from ..tae.requirements import contribution
from ..tae import probes
from ..tsm.graph import Scoped
from . import agent, learning, records, service
from .access import authorize, current_sources, event, identity, manager


class ProbeRequest(Contract):
    materials: str = Field(min_length=5, max_length=6000)
    source: learning.Source
    lineage: Label
    exhaustive: bool = False
    previous: Member | None = None
    consent: agent.Consent
    preview: bool = False
    proposal: Member | None = None
    links: list[list[Literal["lead", "association", "necessary", "sufficient", "equivalent"]]] = Field(
        default_factory=list, max_length=10)
    continuity: list[Member | None] = Field(default_factory=list, max_length=4)
    basis: str = Field(default="", max_length=600)


PROMPT = """
根据本次变化线索、已批准规则和用户提供的证据说明，生成能被反驳的竞争性解释及预测。
只设计检查，不知道结果。不要把计入变化本身说成原因。必须保留其他可能。
返回 {"hypotheses":["候选解释",...],"tests":[...],"need":"仍需要哪项材料以及它如何排除不同解释"}。
hypotheses 只允许字符串数组，不允许对象。每项是简短的机制名称，不写成已成立的因果结论。
给出有证据说明支持的 2 至 5 个竞争机制。不要自行增加无法从这些材料推断预测的机制。已有时原样保留顺序和文字。
每项 tests 使用以下格式，表标识只能是 T1。
{"question":"检查的问题","quote":"证据说明中支持此预测的一段连续原文",
"relation":{"table":"T1","keys":["对应对象键列"],"day":"日期列"},
"condition":{"field":"列","op":"eq","values":["原值"]},"expect":预测数组}
expect 必须是 JSON 字符串数组，长度等于 hypotheses 长度且顺序对应。项目只能是英文小写 "yes"、"no"、"unknown"，不得附加编号或解释。
在同一对象、本期窗口内，是否存在满足 condition 的记录？每种解释依次预测 yes 存在、no 不存在、unknown 无法预测。
用不同的预测区分竞争解释，同时寻找能推翻当前解释的反证。条件可用 eq/ne/in/not_in/gt/ge/lt/le。判断有值用 present 且 values 为空数组，不编造常量。
每个检查只用一个原子，最多四项。预测仅用于探索，资料未明确规定的关系用 unknown，不要把缺少其他证据当作某种解释的必要条件。仅在有文字依据时提出检查，缺乏依据用空 tests 并说明需要的材料。
"""


async def latest(s, p, uid):
    return await s.scalar(select(TallyEvent).where(TallyEvent.subject_id == uid,
                          TallyEvent.actor_id == identity(p), TallyEvent.kind == "probe_round")
                          .order_by(TallyEvent.created_at.desc()))


async def inspect(s, p, uid, *, writing=False):
    manager(p)
    graph = await records.load(s, p, uid)
    row = graph[uid]
    rel = await authorize(s, p, row.release_id, purpose="investigation", historical=not writing)
    require(isinstance(rel.d, Scoped) and row.kind == "analysis", "wrong_anchor", "请选择学习发布的正式分析。")
    op = contribution(rel.d.model)
    if writing:
        service.check_enabled(rel, {op, "C09"})
        await records.ensure_usable(s, graph, {op, "C09"})
    require(op in row.body["analysis"]["views"], "no_proof", "需要已核验的两期贡献分析。")
    sides = row.body["endpoints"]
    endpoints = {k: graph[v].body["endpoint"] for k, v in sides.items()}
    material = {k: await records.materials(s, graph[v]) for k, v in sides.items()}
    if not rel.d.program.domains or not editions.available(row.body):
        require(not writing, "historical_probe", "旧版调查仅可查阅。请按已核对的语义版本重新计算。")
        prior = await latest(s, p, uid)
        for source in prior.details["sources"] if prior else []:
            await current_sources(s, p, source["vector"])
        return {"id": None, "focus": {"level": "historical", "keys": [], "subject": None,
                "limit": "旧调查缺少当前可核验的计算或命题依据。仅展示当时原件，不沿用其判断。"},
                "archive": prior.details if prior else None}, rel
    editions.check(row.body)
    for point in sides.values():
        editions.check(graph[point].body)
    subject = probes.focus(rel.d, endpoints, material)
    prior = await latest(s, p, uid)
    state = prior.details if prior else {}
    require(not prior or state.get("focus") == subject, "focus_drift", "调查对象或贡献依据已变化，请重新核对。")
    for source in state.get("sources", []):
        await current_sources(s, p, source["vector"])
    return {"id": prior.id if prior else None, "focus": subject, **state}, rel


def evidence(scope, asset, check, lineage, vector):
    """Physical observation and source lineage, independent of approved implication."""
    col = check.condition.field
    spec = predicates.domain(asset["columns"][col])
    source = asset["source_id"]
    projection = [source, asset["table"], check.relation.keys, check.relation.day,
                  predicate(check.condition, spec, col)]
    return {"observation": digest([scope, asset["snapshot_id"], projection]),
            "origin": digest(["lineage", lineage]),
            "lineage": [digest(["source", source]), digest(["snapshot", asset["snapshot_id"]]),
                        digest(["content", vector[source]["sha"]])]}


async def run(s, p, uid, body):
    state, rel = await inspect(s, p, uid, writing=True)
    require(state["id"] == body.previous, "stale_investigation", "调查已更新，请刷新。")
    sources = state.get("sources", [])
    require(len(sources) < 8, "probe_limit", "本次调查已到八轮，保留未决解释。")
    asset = (await learning.tables(s, [body.source], p))["T1"]
    src = await s.get(DataSource, body.source.source_id)
    require(asset["snapshot_id"] and not has_rls_policies(src), "evidence_scope", "请使用范围可核实的固定版本资料。")
    require(not any(asset["source_id"] == t.source_id and asset["table"] == t.table
                    for t in rel.d.program.sources.values()), "circular_evidence", "不能用计算原表作为独立取证来源。")
    focus = state["focus"]
    require(focus.get("subject"), "no_subject", focus["limit"])
    previous = state.get("hypotheses")
    scope = digest([uid, rel.row.fingerprint, focus])
    archive = dict(state.get("propositions", {}))
    confirmed = probes.confirmed(archive, state.get("history", []))
    notes = body.materials

    aliases = {f"H{i+1}": text for i, text in enumerate(previous or [])}

    async def accept(obj):
        if aliases and obj.get("hypotheses") == list(aliases):
            obj = {**obj, "hypotheses": previous}
        checks = obj.get("tests")
        if isinstance(checks, list):
            for item in checks:
                if isinstance(item, dict) and "table" in item and isinstance(item.get("relation"), dict):
                    if item.pop("table") != item["relation"].get("table"):
                        raise agent.Repair("同一项检查只能有一个取证表。")
        plan = probes.Agenda.model_validate(obj)
        if (previous and previous != plan.hypotheses) or len(set(plan.hypotheses)) != len(plan.hypotheses):
            raise agent.Repair(f"已有解释只能按顺序返回编号 {list(aliases)}。" if aliases else "解释不可重复。")
        signatures = set()
        if len(plan.tests) > 4:
            raise agent.Repair("本轮只提交最有区分力的至多四项检查。")
        for check in plan.tests:
            link = check.relation
            names = {link.day, check.condition.field, *link.keys}
            if not (link.table in {"T1", asset["table"]} and len(link.keys) == len(focus["subject"]) and
                    len(set(link.keys)) == len(link.keys) and link.day not in link.keys and
                    names <= asset["columns"].keys()):
                raise agent.Repair(f"取证映射 {link.wire()} 无效。只用 T1，keys 填与 {focus['keys']} 对应的列名，不含日期。")
            try:
                spec = predicates.domain(asset["columns"][check.condition.field])
                signature = digest([link.keys, link.day, predicate(check.condition, spec, check.condition.field)])
            except Refusal as exc:
                raise agent.Repair(exc.message) from None
            if signature in signatures:
                raise agent.Repair("同一观察只能有一组预测。")
            signatures.add(signature)
            if any(not str(v).strip() or str(v) not in notes for v in check.condition.values):
                raise agent.Repair("取证判断值必须出现在本次授权的证据说明里。")
            if len(check.expect) != len(plan.hypotheses) or not verify_quote(notes, check.quote):
                raise agent.Repair(f"每一项 expect 数组必须正好有 {len(plan.hypotheses)} 个 yes/no/unknown 预测，quote 须逐字引用一段连续原文。")
        return plan

    goal = {"线索": {k: focus[k] for k in ("axis", "member", "keys", "subject", "local", "unit")},
            "本期": [focus["window"][k] for k in ("start", "end")],
            "正式定义": rel.d.model.description, "证据说明": notes,
            "T1": {"name": asset["table"], "columns": asset["columns"]},
            "既有命题": list(confirmed.values()), "此前解释": aliases,
            "此前核查": [[v["text"], v["status"], v["pending"]] for v in state.get("verdict", [])]}
    binding = digest([state["id"], focus, asset, notes, body.lineage, body.exhaustive, rel.row.fingerprint])
    require(not body.links or body.proposal and body.basis.strip(), "approval_required",
            "正式推论须先查看预测，逐项确认逻辑方向并说明依据。")
    if body.proposal:
        proposal = await s.get(TallyEvent, body.proposal)
        require(not body.preview and proposal and proposal.kind == "probe_proposal" and proposal.subject_id == uid
                and proposal.actor_id == identity(p) and proposal.details["binding"] == binding,
                "proposal_changed", "预测、材料或调查范围已变，请重新核对。")
        plan = probes.Agenda.model_validate(proposal.details["plan"])
        audit = proposal.details["audit"]
    else:
        prompt = PROMPT + ("\n已固定解释。hypotheses 只填写编号数组 " + str(list(aliases))
                           + "，不重复输出文字。按该编号顺序给出预测。" if aliases else "")
        plan, audit = await agent.ask(s, p, body.consent, prompt, goal, accept, steps=3, tokens=3400)
    if body.preview:
        proposal = event(p, uid, "probe_proposal", binding=binding, plan=plan.wire(), audit=audit)
        s.add(proposal)
        await s.commit()
        return {"proposal": proposal.id, **plan.wire(), "focus": focus, "propositions": confirmed}
    approval = None
    require(not body.continuity or body.links, "approval_required", "合并命题需事前确认。")
    ids = [digest([scope, binding, j]) for j in range(len(plan.tests))]
    if body.links:
        ids = probes.propositions(scope, body.proposal, plan, body.continuity, confirmed)
        probes.obligations(plan, body.links, body.proposal, ids)
        for key, check in zip(ids, plan.tests):
            archive.setdefault(key, check.question)
        auth = event(p, uid, "probe_implications", reason=body.basis,
                     proposal=body.proposal, links=body.links, binding=binding,
                     continuity=body.continuity, propositions=ids)
        s.add(auth)
        await s.commit()
        approval = auth.id
    links, required = probes.obligations(plan, body.links, approval, ids)
    committed = [t for j,t in enumerate(plan.tests) if any(link not in ("lead", "association") for link in links[j])]
    history = list(state.get("history", []))
    queue, seen = list(plan.tests), set()
    vector = {}
    cached = {}
    source_no = len(sources)
    while queue and len(seen) < 4:
        verdict = probes.assess(plan.hypotheses, history)
        # Newly authorized sources can challenge the entire earlier assessment.
        if not seen and not any(v["status"] != "contradicted" for v in verdict):
            verdict = probes.assess(plan.hypotheses, [])
        action = probes.next_probe(queue, verdict, [t for t in committed if t in queue],
                                   lambda check: ids[plan.tests.index(check)])
        if not action:
            break
        check, live, contrasts = action
        queue.remove(check)
        link = check.relation
        index = plan.tests.index(check)
        signature = digest([link.wire(), check.condition.wire()])
        if signature in seen:
            continue
        seen.add(signature)
        fields = [link.day, *link.keys, check.condition.field]
        if tuple(fields) not in cached:
            projection = learning.projection(asset, fields)
            cached[tuple(fields)] = await learning.read_trial(s, p, {"probe": projection})
        raw, receipts, vector = cached[tuple(fields)]
        spec = predicates.domain(asset["columns"][check.condition.field])
        result = probes.check(check, focus, raw["probe"], exhaustive=body.exhaustive, spec=spec)
        step = {**result, **evidence(scope, asset, check, body.lineage, vector), "approval": approval, "links": links[index], "required": required,
                "test_id": ids[index], "index": index, "domain": spec.wire(), "probe": check.wire(), "round": source_no+1,
                "snapshot": asset["snapshot_id"], "receipts": receipts, "live_before": live,
                "contrasts": contrasts}
        history.append(step)
        step["after"] = [v["status"] for v in probes.assess(plan.hypotheses, history)]
    verdict = probes.assess(plan.hypotheses, history)
    next_step = plan.need
    if seen:
        async def suggestion(obj):
            if isinstance(obj.get("next"), str) and 1 <= len(obj["next"].strip()) <= 500:
                return obj["next"]
            raise agent.Repair("仅给出简短的下一步取证问题。")

        try:
            next_step, review = await agent.ask(
                s, p, body.consent,
                '根据已核查的预测和分歧，仅返回 {"next":"一个可区分剩余解释的下一步取证问题"}。'
                '优先核查反证和来源矛盾，避免索取已有材料，不给出原因断言。',
                {"判断": verdict, "已核查": [[i["probe"]["question"], i["finding"]] for i in history]},
                suggestion, steps=1, tokens=1200)
            audit["followup"] = review
        except Refusal as exc:
            if exc.code not in {"agent_incomplete", "model_timeout", "model_error"}:
                raise
            audit["followup"] = {"unavailable": exc.code}
            next_step = "后续建议生成未完成。请核对尚未排除的解释和独立反证。"
    source = {"previous": state["id"], "asset": asset, "vector": vector, "approval": approval, "basis": body.basis if approval else "",
              "proposal": body.proposal, "binding": binding, "plan": plan.wire(), "lineage": body.lineage, "exhaustive": body.exhaustive,
              "materials": notes, "audit": audit, "snapshot": asset["snapshot_id"], "table": asset["table"]}
    outcome = {"focus": focus, "propositions": archive, "scope": scope, "hypotheses": plan.hypotheses, "history": history, "sources": [*sources, source],
               "verdict": verdict, "previous": state["id"], "next": next_step,
               "limit": "引文仅定位材料。未经确认的推测和关联只作为线索。方向判断仅在本轮确认的规则、对象、期间和覆盖范围内有效，不确立因果。"}
    async with lock("tally-probe:" + uid), pin_lock():
        await current_sources(s, p, vector)
        current, _ = await inspect(s, p, uid, writing=True)
        require(current["id"] == state["id"], "stale_investigation", "调查已被更新，请重新规划。")
        if vector:
            original = await records.original(s, uid)
            snap = await s.get(SourceSnapshot, asset["snapshot_id"], populate_existing=True)
            require(snap and not snap.retired_at and snap.source_id == src.id
                    and snap.db_sha256 == vector[src.id]["sha"], "evidence_expired", "补充材料已变更，请重新取证。")
            await s.merge(TallyPin(action_id=original.action_id, snapshot_id=snap.id,
                                   expires_at=original.expires_at))
        row = event(p, uid, "probe_round", **outcome)
        s.add(row)
        await s.commit()
        return {"id": row.id, "focus": focus, **outcome}



async def verify(s, p, uid):
    state, rel = await inspect(s, p, uid)
    require(state.get("history"), "no_history", "还没有可复核的取证。")
    cache, archive = {}, {}
    scope = digest([uid, rel.row.fingerprint, state["focus"]])
    require(scope == state.get("scope"), "scope_drift", "调查范围无法还原。")
    for i, step in enumerate(state["history"]):
        source = state["sources"][step["round"]-1]
        check = probes.Probe.model_validate(step["probe"])
        relation = check.relation
        sid = next(iter(source["vector"]))
        asset = {"source_id": sid, "snapshot_id": source["snapshot"], "table": source["table"]}
        fields = [relation.day, *relation.keys, check.condition.field]
        key = digest([asset, fields])
        if key not in cache:
            raw, _, _ = await learning.read_trial(s, p, {"probe": learning.projection(asset, fields)})
            cache[key] = raw["probe"]
        recorded = source["asset"]
        require(recorded["source_id"] == sid and recorded["table"] == asset["table"]
                and recorded["snapshot_id"] == asset["snapshot_id"] == step["snapshot"]
                and step["domain"] == predicates.domain(recorded["columns"][check.condition.field]).wire()
                and source["binding"] == digest([source["previous"], state["focus"], recorded, source["materials"],
                                                 source["lineage"], source["exhaustive"], rel.row.fingerprint]),
                "source_drift", "取证快照、业务范围或字段类型与确认记录不同。")
        approval = source.get("approval")
        plan = probes.Agenda.model_validate(source["plan"])
        review = []
        ids = [digest([scope, source["binding"], j]) for j in range(len(plan.tests))]
        if approval:
            auth = await s.get(TallyEvent, approval)
            proposal = await s.get(TallyEvent, source["proposal"])
            require(auth and proposal and auth.kind == "probe_implications" and proposal.kind == "probe_proposal"
                    and auth.subject_id == proposal.subject_id == uid
                    and auth.actor_id == proposal.actor_id == identity(p)
                    and auth.reason == source["basis"] and auth.details["proposal"] == proposal.id
                    and auth.details["binding"] == proposal.details["binding"] == source["binding"]
                    and proposal.details["plan"] == plan.wire(), "approval_drift", "取证确认与原提议不一致。")
            review = auth.details["links"]
            earlier = [h for h in state["history"][:i] if h["round"] < step["round"]]
            ids = probes.propositions(scope, proposal.id, plan, auth.details["continuity"],
                                      probes.confirmed(archive, earlier))
            require(ids == auth.details["propositions"], "identity_drift", "业务命题不符合事前确认。")
            for identity_key, test in zip(ids, plan.tests):
                archive.setdefault(identity_key, test.question)
        witness = evidence(scope, recorded, check, source["lineage"], source["vector"])
        require(all(step[k] == v for k, v in witness.items()), "observation_drift", "命题观察和来源不一致。")
        links, required = probes.obligations(plan, review, approval, ids)
        j = step["index"]
        require(step["approval"] == approval and plan.tests[j] == check and plan.hypotheses == state["hypotheses"]
                and step["test_id"] == ids[j] and step["links"] == links[j]
                and step["required"] == required, "link_drift", "预测、依赖或推论方向发生变化。")
        rebuilt = probes.check(check, state["focus"], cache[key], exhaustive=source["exhaustive"],
                               spec=predicates.Domain.model_validate(step["domain"]))
        require(all(rebuilt[k] == step[k] for k in ("finding", "matched", "checked", "material"))
                and verify_quote(source["materials"], check.quote)
                and step["after"] == [v["status"] for v in probes.assess(state["hypotheses"], state["history"][:i+1])],
                "probe_drift", "取证记录与复查结果不同。")
    require(archive == state.get("propositions"), "identity_drift", "业务命题登记不符。")
    require(state["verdict"] == probes.assess(state["hypotheses"], state["history"]),
            "verdict_drift", "结论不能从记录中的预测复现。")
    return {"verified": True, "count": len(state["history"]), "id": state["id"]}
