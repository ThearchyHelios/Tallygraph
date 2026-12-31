"""Short, bounded investigations from an actual contribution, not a configured dashboard."""
from __future__ import annotations

import json
import sqlite3
from copy import deepcopy
from typing import Literal

import sqlalchemy
from pydantic import Field
from sqlalchemy import select

from app.cluster.mutex import lock
from app.data.table_versions import pin_lock
from app.db.base import new_id, utcnow
from app.db.models import Provider
from app.db.models_tally import TallyEvent, TallyPin
from app.ledger.docdraft import verify_quote

from ..contracts import Contract, Label, Member, Refusal, digest, require
from .. import editions
from ..tsm import predicates
from ..tsm.identity import predicate
from ..tae.requirements import contribution
from ..tae import probes
from ..tsm.graph import Scoped
from . import access, agent, learning, probe_replay, records, service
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


PLAN = {"steps": 3, "tokens": 3400}
FOLLOWUP = {"steps": 1, "tokens": 1200}
UNAVAILABLE = "后续建议生成未完成。请核对尚未排除的解释和独立反证。"
LIMIT = "引文仅定位材料。未经确认的推测和关联只作为线索。方向判断仅在本轮确认的规则、对象、期间和覆盖范围内有效，不确立因果。"


def seal(row):
    # The separately readable manifest is referenced by fingerprint in dependencies.
    payload = {k: v for k, v in row.details.items() if k not in {"seal", "method_manifest"}}
    return digest([row.id, row.created_at.isoformat(), row.kind, row.subject_id, row.actor_id,
                   row.actor, row.verified, row.reason, payload])


def sealed(p, uid, kind, **data):
    row = event(p, uid, kind, **data)
    row.id, row.created_at = new_id(), utcnow()
    row.details["seal"] = seal(row)
    return row


def rounds(p, uid):
    return (select(TallyEvent).where(TallyEvent.subject_id == uid, TallyEvent.actor_id == identity(p),
                                     TallyEvent.kind == "probe_round")
            .order_by(TallyEvent.created_at.desc(), TallyEvent.id.desc()))


async def latest(s, p, uid):
    """A revision can reuse only a lead from a checked, current chain."""
    last = await s.scalar(rounds(p, uid).with_only_columns(TallyEvent.id).limit(1))
    if last is None:
        return None
    state, _, chain, _, _ = await open_chain(s, p, uid, writing=True)
    require(state["id"] == last, "stale_investigation", "调查已更新，请刷新。")
    return chain[-1]


async def open_chain(s, p, uid, *, writing=False, checking=False):
    try:
        return await _open_chain(s, p, uid, writing=writing, checking=checking)
    except (AttributeError, KeyError, IndexError, TypeError, ValueError) as exc:
        raise Refusal("probe_drift", "历史调查记录不完整或格式有误。") from exc


async def _open_chain(s, p, uid, *, writing, checking):
    manager(p)
    graph = await records.load(s, p, uid)
    row = graph[uid]
    rel = await authorize(s, p, row.release_id, purpose="investigation", historical=not writing)
    require(isinstance(rel.d, Scoped) and row.kind in ("analysis", "analysis_v2"),
            "wrong_anchor", "请选择学习发布的正式分析。")
    unified = row.kind == "analysis_v2"
    if unified:
        # Includes the action seals and a complete offline TAE replay. The V2
        # anchor holds both execution receipts, not V1 endpoint record IDs.
        await service.verify_v2(s, p, uid)
        definition = service._wrapper(rel).definition
    op = contribution(definition if unified else rel.d.model)
    require(op and op in row.body["analysis"]["views"], "no_proof", "需要已核验的两期贡献分析。")
    if writing or unified:
        service.check_enabled(rel, {op, "C09"})
        await records.ensure_usable(s, graph, {op, "C09"})
    sides = {} if unified else row.body["endpoints"]
    endpoints = {k: graph[v].body["endpoint"] for k, v in sides.items()}
    material = {k: await records.materials(s, graph[v]) for k, v in sides.items()}
    chain = list(await s.scalars(rounds(p, uid).limit(probe_replay.MAX_ROUNDS + 1)
                                 .execution_options(populate_existing=True)))[::-1]
    require(len(chain) <= probe_replay.MAX_ROUNDS, "probe_limit", "调查轮数超出上限。")
    analysis = bool(rel.d.program.domains) and (unified or editions.available(row.body))
    if writing and analysis:
        for point in sides.values():
            editions.check(graph[point].body)
    anchor = analysis and all(editions.available(graph[k].body) for k in sides.values())
    try:
        method = editions.active("probe")
    except (KeyError, Refusal):
        method = None
    anchors = graph.keys() if unified else (uid, *sides.values())
    dependencies = {
        "release": rel.row.fingerprint, "analysis": uid,
        "records": {k: {"fingerprint": graph[k].fingerprint,
                        "method": (graph[k].body.get("method_manifest") or {}).get("fingerprint"),
                        "material": (digest(graph[k].body["results"]) if graph[k].kind == "analysis_v2"
                                     else graph[k].body.get("material_hash"))} for k in anchors},
        "probe": method and method["fingerprint"], "sqlite": sqlite3.sqlite_version, "sqlalchemy": sqlalchemy.__version__,
    }
    original = anchor and method is not None
    prior = None
    for number, current in enumerate(chain, 1):
        data = current.details
        if "dependencies" in data or "seal" in data:
            require(data.get("seal") == seal(current), "probe_drift", "轮次内容与原始登记不符。")
        previous = prior.details if prior else {}
        prefix = len(previous.get("history", []))
        sources, history = data["sources"], data["history"]
        require(len(sources) == number and data["previous"] == sources[-1]["previous"] == (prior.id if prior else None)
                and digest(sources[:-1]) == digest(previous.get("sources", []))
                and digest(history[:prefix]) == digest(previous.get("history", []))
                and all(h["round"] == number for h in history[prefix:])
                and (not prior or previous["hypotheses"] == data["hypotheses"] and previous["focus"] == data["focus"]),
                "sequence_drift", "续查与前轮的对象、解释、来源或历史不连续。")
        source = sources[-1]
        asset = source["asset"]
        await current_sources(s, p, source["vector"])
        if "domain" in asset or not source["vector"]:
            await current_sources(s, p, {asset["source_id"]: asset})
        if source["vector"] or "dependencies" in data:
            pin = await s.get(TallyPin, (row.action_id, asset["snapshot_id"]), populate_existing=True)
            require(pin and pin.expires_at >= row.expires_at and pin.expires_at > utcnow(),
                    "evidence_expired", "原始取证快照不再由该分析保留，不能展示、复核或续查。")
        if "dependencies" in data:
            require(all(data["dependencies"][k] == dependencies[k] for k in ("analysis", "release", "records")),
                    "scope_drift", "调查关联的分析、发布或原始材料发生变化。")
        installed = data.get("method_manifest") == method and data.get("dependencies") == dependencies
        original = original and installed
        if writing:
            require(installed, "historical_probe", "原调查方法、依赖或记录无法确认，仅可查阅。")
        if original and not checking:
            # Inspect and continue from the same commitments. Full verification
            # repeats these checks against the independently replayed evidence.
            require(source["proposal"], "approval_drift", "历史提案缺失。")
            authorized = prior.created_at if prior else None
            for key, kind in (("proposal", "probe_proposal"), ("approval", "probe_implications")):
                if source[key]:
                    saved = await s.get(TallyEvent, source[key], populate_existing=True)
                    require(owned(saved, kind, uid, p) and saved.details["seal"] == seal(saved) == source[key + "_seal"]
                            and (not authorized or authorized <= saved.created_at) and saved.created_at <= current.created_at,
                            "approval_drift", "历史提案或确认无法核对。")
                    if key == "proposal":
                        require(saved.details["dependencies"] == dependencies
                                and saved.details["plan"] == source["plan"]
                                and saved.details["binding"] == source["binding"] == bound(source, data["focus"], rel),
                                "approval_drift", "补查所依据的提案或范围已改变。")
                    authorized = saved.created_at
            probe_replay.verify_reads(history[:prefix], history[prefix:], authorized, current.created_at)
            vector = await probe_replay.fixed(s, p, rel, asset)
            require(probe_replay.same_snapshot(source["vector"], vector),
                    "source_drift", "续查所依赖的取证快照发生变化。")
            _check_followup(data, source, history, data["verdict"], source["plan"]["need"],
                            observed=len(history) > prefix)
        prior = current
    require(not writing or original, "historical_probe", "旧版调查仅可查阅。请按已核对的语义版本重新计算。")
    state = prior.details if prior else {}
    if original:
        subject = (probes.focus_v2(definition, row.body["request"], row.body["analysis"]["views"][op])
                   if unified else probes.focus(rel.d, endpoints, material))
        require(not prior or state.get("focus") == subject, "focus_drift", "调查对象或贡献依据已变化，请重新核对。")
        state = {**state, "id": prior.id if prior else None, "focus": subject}
    else:
        # Legacy observations remain readable, but their recommendations
        # cannot be authenticated against the installed method.
        state = {k: v for k, v in state.items() if k != "next"}
        limit = "原调查方法或依赖缺失、版本不符。仅展示当时记录，可按固定快照核对已有观察，不能续查或沿用裁决。"
        if prior and anchor:
            state = {**state, "id": prior.id, "read_only": True, "replay_limit": limit}
        else:
            state = {"id": None, "read_only": True, "archive": state or None, "archive_id": prior.id if prior else None,
                     "focus": {"level": "historical", "keys": [], "subject": None, "limit": limit}}
    return state, rel, chain, dependencies, method if original else None


async def inspect(s, p, uid, *, writing=False):
    return (await open_chain(s, p, uid, writing=writing))[:2]


def context(state, rel, asset, notes, *, legacy=False, archived=False):
    render = access.archived_description if archived else access.describe
    focus = state["focus"]
    previous = state.get("hypotheses")
    aliases = {f"H{i+1}": text for i, text in enumerate(previous or [])}
    confirmed = probes.confirmed(state.get("propositions", {}), state.get("history", []))
    partition = focus.get("level") == "partition" and "net" in focus and "local" not in focus
    fields = ("axis", "member", "keys", "subject")
    fields += ("net", "unit", "level", "limit") if partition else ("local", "unit")
    goal = {"线索": {k: focus[k] for k in fields},
            "本期": [focus["window"][k] for k in ("start", "end")],
            "正式定义": rel.d.model.description if legacy else render(rel.d)[0], "证据说明": notes,
            "T1": {"name": asset["table"], "columns": asset["columns"]},
            "既有命题": list(confirmed.values()), "此前解释": aliases,
            "此前核查": [[v["text"], v["status"], v["pending"]] for v in state.get("verdict", [])]}
    prompt = PROMPT + ("\n已固定解释。hypotheses 只填写编号数组 " + str(list(aliases))
                           + "，不重复输出文字。按该编号顺序给出预测。" if aliases else "")
    if partition:
        prompt += "\n调查对象仅为当前展示分区，keys 按顺序对应分组字段。分区净贡献不能作为单条记录或个人的变化。"
    return prompt, goal


def agenda(raw, previous, focus, asset, notes):
    obj = deepcopy(raw)
    aliases = {f"H{i+1}": text for i, text in enumerate(previous or [])}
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
    if len(plan.tests) > probe_replay.MAX_STEPS:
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


def call(prompt, goal, consent, budget, audit, answer):
    return {"prompt_hash": digest(prompt), "context": goal, "consent": consent.wire(), "budget": budget,
            "response_hash": digest([audit, answer])}


def matches_call(saved, audit, answer, prompt, goal, budget):
    consent = agent.Consent.model_validate(saved["consent"])
    if (not consent.approved or audit["provider"] != consent.provider or audit["destination"] != consent.destination
            or digest(saved) != digest(call(prompt, goal, consent, budget, audit, answer))):
        return False
    if "unavailable" in audit:
        return budget == FOLLOWUP and audit["unavailable"] in {"agent_incomplete", "model_timeout", "model_error"}
    steps = audit["steps"]
    return (audit["model"] and 1 <= len(steps) <= budget["steps"]
            and all(step["step"] == i+1 and step["action"] == ("submit" if i+1 == len(steps) else "repair")
                    for i, step in enumerate(steps)))


def owned(row, kind, uid, p):
    return row and row.kind == kind and row.subject_id == uid and row.actor_id == identity(p)


def bound(source, focus, rel):
    return digest([source["previous"], focus, source["asset"], source["materials"],
                   source["lineage"], source["exhaustive"], rel.row.fingerprint])


def proposed(proposal, state, rel, source, dependencies, fixed):
    data = proposal.details
    try:
        require(data["seal"] == seal(proposal) and data["dependencies"] == dependencies
                and data["vector"] == fixed and data["binding"] == source["binding"],
                "proposal_changed", "原提案、方法或取证范围已变化，请重新提议。")
        plan = agenda(data["raw"], state.get("hypotheses"), state["focus"], source["asset"], source["materials"])
        versions = {k: data[k] for k in ("glossary_version", "execution_view") if k in data}
        require(versions in ({}, {"glossary_version": access.GLOSSARY_VERSION},
                             {"execution_view": access.ARCHIVED_VIEW}),
                "proposal_changed", "无法核对原提议的执行条件展示版本。")
        prompt, goal = context(state, rel, source["asset"], source["materials"], legacy=not versions,
                               archived="execution_view" in versions)
        require(digest(plan.wire()) == digest(data["plan"])
                and matches_call(data["call"], data["audit"], data["raw"], prompt, goal, PLAN),
                "proposal_changed", "预测、材料或调查范围已变，请重新核对。")
        return plan
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise Refusal("proposal_changed", "原预测依据或方法版本无法核对，请重新提议。") from exc


def register(plan, source, scope, archive, history, links, continuity):
    if not links:
        return [digest([scope, source["binding"], j]) for j in range(len(plan.tests))]
    ids = probes.propositions(scope, source["proposal"], plan, continuity, probes.confirmed(archive, history))
    probes.obligations(plan, links, source["proposal"], ids)
    for key, check in zip(ids, plan.tests):
        archive.setdefault(key, check.question)
    return ids


def followup(verdict, history):
    schema = json.dumps({"next": "一个可区分剩余解释的下一步取证问题"}, ensure_ascii=False, separators=(",", ":"))
    return (f"根据已核查的预测和分歧，仅返回 {schema}。"
            "优先核查反证和来源矛盾，避免索取已有材料，不给出原因断言。",
            {"判断": verdict, "已核查": [[i["probe"]["question"], i["finding"]] for i in history]})


def _check_followup(data, source, history, verdict, need, *, observed):
    if observed:
        review = source["audit"]["followup"]
        require(matches_call(source["followup"], review, data["next"], *followup(verdict, history), FOLLOWUP)
                and (data["next"] == UNAVAILABLE if "unavailable" in review else 1 <= len(data["next"].strip()) <= 500),
                "probe_drift", "补查调用的依据或结果不一致。")
    else:
        require("followup" not in source and "followup" not in source["audit"] and data["next"] == need,
                "probe_drift", "未执行检查时的补查方向与提案不同。")


async def run(s, p, uid, body):
    state, rel, _, dependencies, method = await open_chain(s, p, uid, writing=True)
    require(state["id"] == body.previous, "stale_investigation", "调查已更新，请刷新。")
    sources = state.get("sources", [])
    require(len(sources) < probe_replay.MAX_ROUNDS, "probe_limit", "本次调查已到八轮，保留未决解释。")
    focus = state["focus"]
    require(focus.get("subject"), "no_subject", focus["limit"])
    require(not body.links or body.proposal and body.basis.strip(), "approval_required",
            "正式推论须先查看预测，逐项确认逻辑方向并说明依据。")
    require(not body.continuity or body.links, "approval_required", "合并命题需事前确认。")
    asset = (await learning.tables(s, [body.source], p))["T1"]
    fixed = await probe_replay.fixed(s, p, rel, asset)
    scope = digest([uid, rel.row.fingerprint, focus])
    archive = dict(state.get("propositions", {}))
    history = list(state.get("history", []))
    source = {"previous": state["id"], "asset": asset, "materials": body.materials, "lineage": body.lineage,
              "exhaustive": body.exhaustive, "snapshot": asset["snapshot_id"], "table": asset["table"],
              "basis": body.basis if body.links else "", "approval": None, "continuity": body.continuity}
    source["binding"] = bound(source, focus, rel)
    if body.proposal:
        proposal = await s.get(TallyEvent, body.proposal)
        require(not body.preview and owned(proposal, "probe_proposal", uid, p)
                and proposal.details.get("glossary_version") == access.GLOSSARY_VERSION,
                "proposal_changed", "预测、材料或调查范围已变，请重新核对。")
        plan = proposed(proposal, state, rel, source, dependencies, fixed)
    else:
        async def accept(obj):
            return agenda(obj, state.get("hypotheses"), focus, asset, body.materials), obj

        prompt, goal = context(state, rel, asset, body.materials)
        (plan, raw), audit = await agent.ask(s, p, body.consent, prompt, goal, accept, **PLAN)
        proposal = sealed(p, uid, "probe_proposal", binding=source["binding"], plan=plan.wire(), raw=raw,
                          audit=audit, call=call(prompt, goal, body.consent, PLAN, audit, raw),
                          dependencies=dependencies, vector=fixed, glossary_version=access.GLOSSARY_VERSION)
        s.add(proposal)
        await s.commit()
    if body.preview:
        return {"proposal": proposal.id, **plan.wire(), "focus": focus, "propositions": probes.confirmed(archive, history)}
    source.update(proposal=proposal.id, proposal_seal=proposal.details["seal"], plan=plan.wire(),
                  audit=dict(proposal.details["audit"]), call=proposal.details["call"], raw=proposal.details["raw"])
    ids = register(plan, source, scope, archive, history, body.links, body.continuity)
    if body.links:
        auth = sealed(p, uid, "probe_implications", reason=body.basis,
                      proposal=proposal.id, proposal_seal=source["proposal_seal"], links=body.links,
                      binding=source["binding"], continuity=body.continuity, propositions=ids)
        s.add(auth)
        await s.commit()
        source.update(approval=auth.id, approval_seal=auth.details["seal"])
    verdict = await probe_replay.execute(s, p, source, scope, focus, len(sources)+1, plan, ids,
                                         body.links, history, fixed)
    next_step = plan.need
    if source["trace"]["order"]:
        async def suggestion(obj):
            if isinstance(obj.get("next"), str) and 1 <= len(obj["next"].strip()) <= 500:
                return obj["next"]
            raise agent.Repair("仅给出简短的下一步取证问题。")

        prompt, goal = followup(verdict, history)
        try:
            next_step, review = await agent.ask(s, p, body.consent, prompt, goal, suggestion, **FOLLOWUP)
        except Refusal as exc:
            if exc.code not in {"agent_incomplete", "model_timeout", "model_error"}:
                raise
            # Failed requests have no normal audit. Retain only the authorized
            # destination and known diagnostics. Never infer a completed turn.
            target = await s.get(Provider, body.consent.provider)
            model = (target.default_model if target and agent.destination(target) == body.consent.destination else None)
            review = {"unavailable": exc.code, "provider": body.consent.provider,
                      "destination": body.consent.destination, "model": model, **exc.details}
            next_step = UNAVAILABLE
        source["followup"] = call(prompt, goal, body.consent, FOLLOWUP, review, next_step)
        source["audit"]["followup"] = review
    outcome = {"focus": focus, "propositions": archive, "scope": scope, "hypotheses": plan.hypotheses,
               "history": history, "sources": [*sources, source], "verdict": verdict, "previous": state["id"],
               "next": next_step, "limit": LIMIT, "method_manifest": deepcopy(method), "dependencies": dependencies}
    async with lock("tally-probe:" + uid), pin_lock():
        current, _ = await inspect(s, p, uid, writing=True)
        require(current["id"] == state["id"] and current.get("seal") == state.get("seal"),
                "stale_investigation", "调查已被更新，请重新规划。")
        require(await probe_replay.fixed(s, p, rel, asset) == fixed, "evidence_expired", "补充材料已变更，请重新取证。")
        original = await records.original(s, uid)
        await s.merge(TallyPin(action_id=original.action_id, snapshot_id=asset["snapshot_id"],
                               expires_at=original.expires_at))
        row = sealed(p, uid, "probe_round", **outcome)
        prior = state.get("history", [])
        probe_replay.verify_reads(prior, history[len(prior):], (auth if body.links else proposal).created_at, row.created_at)
        s.add(row)
        from .learn_registration import edge
        edge(s, "release", rel.row.id, "investigation", row.id)
        edge(s, "source", asset["source_id"], "investigation", row.id, "reads")
        if asset.get("snapshot_id"):
            edge(s, "snapshot", asset["snapshot_id"], "investigation", row.id, "reads")
        await s.commit()
        return {"id": row.id, **row.details}


async def replay(s, p, uid, rel, chain, *, original):
    history, archive = [], {}
    prior = None
    for number, row in enumerate(chain, 1):
        data = row.details
        source, focus = data["sources"][-1], data["focus"]
        asset = source["asset"]
        scope = digest([uid, rel.row.fingerprint, focus])
        require(scope == data["scope"], "scope_drift", "调查范围无法还原。")
        require(source["table"] == asset["table"] and source["snapshot"] == asset["snapshot_id"]
                and type(source["exhaustive"]) is bool and source["binding"] == bound(source, focus, rel),
                "source_drift", "取证快照、业务范围或字段类型与确认记录不同。")
        fixed = await probe_replay.fixed(s, p, rel, asset)
        proposal_id, approval = source["proposal"], source["approval"]
        plan = probes.Agenda.model_validate(source["plan"])
        require(plan.hypotheses == data["hypotheses"] and digest(plan.wire()) == digest(source["plan"])
                and all(verify_quote(source["materials"], t.quote) for t in plan.tests),
                "link_drift", "解释、预测或原文依据不符。")
        if proposal_id:
            proposal = await s.get(TallyEvent, proposal_id)
            require(owned(proposal, "probe_proposal", uid, p) and proposal.created_at <= row.created_at
                    and (not prior or prior.created_at <= proposal.created_at)
                    and proposal.details["binding"] == source["binding"]
                    and digest(proposal.details["plan"]) == digest(source["plan"])
                    and all(source["audit"].get(k) == v for k, v in proposal.details["audit"].items()),
                    "approval_drift", "取证确认与原提议不一致。")
            if "seal" in proposal.details or original:
                require(source["proposal_seal"] == proposal.details["seal"] == seal(proposal)
                        and all(source[k] == proposal.details[k] for k in ("call", "raw")),
                        "approval_drift", "原提案或模型调用记录不一致。")
            if original:
                plan = proposed(proposal, prior.details if prior else {"focus": focus},
                                rel, source, data["dependencies"], fixed)
        else:
            require(not original and not approval and "seal" not in data, "approval_drift", "缺少原提议。")
        links, continuity = [], []
        if approval:
            auth = await s.get(TallyEvent, approval)
            require(owned(auth, "probe_implications", uid, p) and proposal_id
                    and proposal.created_at <= auth.created_at <= row.created_at
                    and auth.reason == source["basis"] and auth.reason.strip()
                    and auth.details["proposal"] == proposal_id and auth.details["binding"] == source["binding"]
                    and auth.details["links"], "approval_drift", "取证确认与原提议不一致。")
            if "seal" in auth.details or original:
                require(source["approval_seal"] == auth.details["seal"] == seal(auth)
                        and source["proposal_seal"] == auth.details["proposal_seal"],
                        "approval_drift", "确认记录或原预测不一致。")
            links, continuity = auth.details["links"], auth.details["continuity"]
        else:
            require(not source["basis"] and "approval_seal" not in source,
                    "approval_drift", "未确认的预测只能作为线索。")
        ids = register(plan, source, scope, archive, history, links, continuity)
        require((not approval or ids == auth.details["propositions"]) and archive == data["propositions"]
                and (not original or continuity == source["continuity"]),
                "identity_drift", "业务命题或沿用关系不符合事前确认。")
        recorded = data["history"][len(history):]
        if original:
            authorized = (auth if approval else proposal).created_at
            probe_replay.verify_reads(history, recorded, authorized, row.created_at)
        verdict = await probe_replay.execute(s, p, source, scope, focus, number, plan, ids, links, history, fixed,
                                             recorded=recorded, original=original)
        if original:
            require(digest(verdict) == digest(data["verdict"]), "verdict_drift", "结论不能从记录中的预测复现。")
            require(data["limit"] == LIMIT, "probe_drift", "裁决适用范围与原方法不符。")
            _check_followup(data, source, history, verdict, plan.need, observed=bool(recorded))
        prior = row
    return len(history)


async def verify(s, p, uid):
    try:
        _, rel, chain, _, method = await open_chain(s, p, uid, checking=True)
        require(chain, "no_history", "还没有可复核的取证。")
        original = method is not None
        count = await replay(s, p, uid, rel, chain, original=original)
    except (AttributeError, KeyError, IndexError, TypeError, ValueError) as exc:
        raise Refusal("probe_drift", "调查记录不完整或与取证条件不符。") from exc
    missing = "原调查方法或依赖未登记、不可用或版本不符，不能用现行方法推断原过程。"
    levels = {
        "observation": {"status": "verified" if count else "not_applicable",
                        "reason": ("正式轮次未执行观察。" if not count else
                                   "已重读固定快照，核对原引文、投影回执、匹配位置与观察结果。" if original else
                                   "固定快照与留存引文、回执和观察相符。仅用现有规则核对所记观察，不证明原调查算法。")},
        "decision": {"status": "verified" if original else "unavailable",
                     "reason": "已按原方法重建调查对象、预测依赖、每步前后及最终裁决。" if original else missing},
        "sequence": {"status": "verified" if original else "unavailable",
                     "reason": "已从原候选逐步重选，核对续查、顺序、预算、未执行项和停止依据。" if original else missing},
    }
    return {"id": chain[-1].id, "count": count, "verified": all(v["status"] == "verified" for v in levels.values()),
            "levels": levels}
