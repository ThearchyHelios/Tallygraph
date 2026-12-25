"""Try alternatives on one source vector. Preserve membership witnesses, never auto-approve."""
from __future__ import annotations

from datetime import timedelta

from pydantic import Field

from ..contracts import Contract, Label, Member, Period, Refusal, digest, display, number, require
from ..tse import calendar, qualified
from ..tsm.graph import compile_rule
from ..tsm.binding import Calendar
from . import governance, learning
from .access import authorize


class Trial(Contract):
    revision: int
    period: Period | None = None


class Decision(Contract):
    revision: int
    index: int = Field(ge=0)
    basis: Label
    independent: bool
    continuity: dict[str, str | None] | None = None
    readers: list[Member] = Field(default_factory=list, max_length=500)


async def trial(s, p, uid, body):
    task = await learning.study(s, p, uid, body.revision)
    state = task.state
    require(state.get("proposal"), "no_proposal", "请先补充业务材料。")
    defs = [compile_rule(task, i, p.username or "工作区") for i in range(len(state["proposal"]["variants"]))]
    if state.get("zone"):
        for d in defs:
            d.binding.calendar = Calendar(zone=state["zone"])
    old = None
    if state.get("previous"):
        old = (await authorize(s, p, state["previous"])).d
        if (old.program.domains and old.program.sources == defs[0].program.sources and old.program.fact == defs[0].program.fact
                and old.program.roster == defs[0].program.roster):
            defs.append(old)
    links = {}
    for d in defs:
        for name, link in d.program.links().items():
            fields = sorted(set(link.fields.values()) | (set(links[name].fields.values()) if name in links else set()))
            links[name] = link.model_copy(update={"fields": {f"v{i}": col for i, col in enumerate(fields)}})
    raw, receipts, vector = await learning.read_trial(s, p, links)
    period = body.period
    if not period:
        key = "expected" if "expected" in links else "base"
        days = [calendar.locate(r["row"][links[key].date_column], "business_date", defs[0].binding.calendar)[0]
                for r in raw[key]]
        require(days, "missing_period", "未读到有效日期，请核对应报材料。")
        period = Period(start=max(min(days), max(days) - timedelta(days=365)), end=max(days) + timedelta(days=1))
    results, witnesses = [], []
    for d in defs:
        try:
            clock = calendar.resolve(period, d.binding.calendar)
            rows, proof, members = qualified.qualify(d, raw, clock)
            point = qualified.reduce(d, clock, rows, proof, [])
            amount = point["parent"]["value"]
            results.append({"value": amount, "inputs": point["parent"]["states"], "proof": proof,
                            "types": {k: v.wire() for k, v in d.program.domains.items()},
                            "display": display(number(amount) * (100 if d.model.format == "percent" else 1), 4)
                            + d.model.unit})
            witnesses.append(members)
        except Refusal as exc:
            results.append({"issue": exc.wire()})
            witnesses.append({})
    differences = []
    for key in sorted(set().union(*witnesses)):
        by_variant = [member.get(key) for member in witnesses]
        if len({digest(v) for v in by_variant if v}) > 1:
            differences.append({"key": list(key), "inclusion": by_variant})
    prior = results.pop() if old is not None and defs[-1] is old else None
    feedback = {"period": period.wire(), "results": results, "different": len(differences),
                "prior": prior, "previous_fields": {k: v.kind for k, v in old.program.domains.items()} if old else {}, "changed_batch_or_mapping": bool(old and not prior),
                "examples": differences[:8]}
    from ..editions import active
    trial = {"method": active("observation", True)["fingerprint"], "feedback": feedback, "receipts": receipts, "vector": vector, "rule": digest(state["proposal"])}
    return await learning.save(s, p, task, {**state, "trial": trial})


async def decide(s, p, uid, body, *, preview=False):
    task = await learning.study(s, p, uid, body.revision)
    state = task.state
    trial = state.get("trial")
    require(trial and trial["rule"] == digest(state["proposal"]), "trial_missing", "请先试算当前候选。")
    from ..editions import active
    require(trial.get("method") == active("observation", True)["fingerprint"], "trial_method", "求值方法已更新，请重新试算。")
    require(not state["proposal"]["unresolved"], "pending_knowledge", "请先在访谈中解决仍待确认的关键条件。")
    results = trial["feedback"]["results"]
    require(body.index < len(results) and "value" in results[body.index],
            "trial_failed", "该候选尚无通过完整性核验的试算。")
    vector = trial["vector"]
    require(body.independent and all(x["snapshot"] for x in vector.values()), "no_control",
            "请确认独立应报依据与同批次快照，正式发布要求可固定版本。")
    evidence = {"method": trial["method"], "choice": body.index, "basis": body.basis, "material": digest(state["materials"]),
                "pins": {k: digest([v["snapshot"], v["sha"], v["source"]]) for k, v in vector.items()},
                "location": state["locations"][body.index], "feedback": trial["feedback"],
                "receipts": digest(trial["receipts"]), "actor": p.username or "工作区"}
    inherited = {}
    owner = p.username or "工作区"
    if state.get("previous"):
        old = (await authorize(s, p, state["previous"])).d
        from ..tsm.identity import inherit
        inherited = inherit(old.program, results[body.index]["types"], body.continuity)
        evidence["continuity"] = body.continuity
        owner = old.model.owner
        evidence["investigation"] = state.get("feedback")
        evidence["previous"] = state["previous"]
    d = compile_rule(task, body.index, owner, review=evidence, readers=body.readers, inherited=inherited)
    if state.get("zone"):
        d.binding.calendar = Calendar(zone=state["zone"])
    if preview:
        return await governance.impact(s, d, p)
    return await governance.submit(s, d, p, expected=state.get("previous"))
