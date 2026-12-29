"""Compare proposed interpretations on a single managed read. A trial cannot publish."""
from __future__ import annotations

from datetime import timedelta
from itertools import combinations
from types import SimpleNamespace

from pydantic import Field, StrictBool

from ..contracts import Contract, Label, Member, Period, Refusal, digest, display, number, require
from ..editions import active
from ..tse import calendar, qualified, reader
from ..tsm.binding import Calendar
from ..tsm.graph import compile_rule
from . import governance, learn_completeness, learn_eligibility, learn_omissions, learn_registration, learning
from .access import authorize, validate_actor
from .learning_checks import read_projection
from .learn_completeness import Observation


class Trial(Contract):
    revision: int
    additional_status: list[Member] | None = Field(default=None, max_length=256)
    reported: learn_omissions.Reference | None = None
    observation: Observation | None = None
    period: Period | None = None
    request_id: str = Field(default="", max_length=128)
    acknowledge_action: str = Field(default="", max_length=32)


class Decision(Contract):
    request_id: Member | None = None
    revision: int
    index: int = Field(ge=0)
    basis: Label
    independent: StrictBool
    continuity: dict[str, str | None] | None = None
    readers: list[Member] = Field(default_factory=list, max_length=500)


async def trial(s, p, uid, body):
    return await learning.manual_trial(s, p, uid, body, evaluate)


async def _plan(s, p, task):
    state = task.state
    require(state.get("proposal"), "no_proposal", "请先补充业务材料。")
    defs = [learn_completeness.controlled(compile_rule(task, i, p.username or "工作区"), state.get("control"))
            for i in range(len(state["proposal"]["variants"]))]
    if state.get("zone"):
        for d in defs:
            d.binding.calendar = Calendar(zone=state["zone"])
    old = None
    if state.get("previous"):
        old = (await authorize(s, p, state["previous"])).d
        before, after = old.program, defs[0].program
        if (not state.get("control") and before.domains and before.control and before.sources == after.sources
                and before.fact == after.fact and before.roster == after.roster
                and old.binding.calendar == defs[0].binding.calendar
                and (before.rule.columns() | set(before.roles.values()))
                <= state["tables"][after.fact.table]["columns"].keys()):
            defs.append(old)
    links = {}
    for d in defs:
        for name, link in d.program.links().items():
            fields = sorted(set(link.fields.values()) | (set(links[name].fields.values()) if name in links else set()))
            links[name] = link.model_copy(update={"fields": {f"v{i}": col for i, col in enumerate(fields)}})
    extra = learn_omissions.fields(state)
    if extra:
        base = links["base"]
        names = sorted(set(base.fields.values()).union(extra))
        base = base.model_copy(update={"fields": {f"v{i}": name for i, name in enumerate(names)}})
        schema = state["tables"][state["proposal"]["fact"]["table"]]["columns"]
        base._physical = {**{name: schema[name] for name in extra}, **base._physical}
        links["base"] = base
    from .learn_completeness import batch_link
    if batch := batch_link(state):
        links["batch"] = batch
    return defs, links, old


def _key(state, period, method):
    # A clarification or reworded quote can reuse a computation. Bind the full
    # proposal and its exact evidence separately when attaching it to the study.
    prop = state["proposal"]
    rules = [{k: v[k] for k in ("population", "left", "right")} for v in prop["variants"]]
    basis = learn_registration.coverage(state)
    return {**({"coverage": digest(basis)} if basis else {}),
            "status_fields": learn_omissions.fields(state),
            **({"observation": digest(state["observation"])} if state.get("observation") else {}),
            "version": 1, "method": method, "zone": state.get("zone"), "previous": state.get("previous"),
            "period": period, "tables": digest(state["tables"]),
            "rule": digest([prop["unit"], prop["fact"], prop.get("roster"), prop["axes"], prop.get("types"), rules])}


def _binding(task, trial):
    state = task.state
    return digest([task.id, task.revision, state["object"], state["materials"], state["locations"],
                   _key(state, trial["feedback"]["period"], trial["method"]), trial["vector"], trial["rule"],
                   trial["feedback"], trial["receipts"]])


def _period(definition, links, raw):
    key = "expected" if "expected" in links else "base"
    try:
        days = [calendar.locate(r["row"][links[key].date_column], links[key].date_kind, definition.binding.calendar)[0]
                for r in raw[key]]
        require(days, "missing_period", "未读到有效日期，请核对应报材料。")
        # Without an explicit window neither the latest year nor the roster's
        # own endpoints prove which actual rows can be silently excluded.
        if key == "expected":
            days.extend(calendar.locate(r["row"][links["base"].date_column], links["base"].date_kind,
                                        definition.binding.calendar)[0] for r in raw["base"])
        require((max(days) - min(days)).days < 3660, "period_required",
                "资料超过单次核对跨度，请明确选择有依据的试算期间。")
        return Period(start=min(days), end=max(days) + timedelta(days=1))
    except (OverflowError, ValueError):
        raise Refusal("bad_business_date", "日期超出可试算范围，请核对归期。") from None


def _short(key):
    return all(len(part) <= 128 for part in (key if isinstance(key, (tuple, list)) else [key]))


def _result(d, raw, period, *, observed=False, batch=None):
    try:
        clock = calendar.resolve(period, d.binding.calendar)
        if d.program.evidence.get("control"):
            rows, proof, members = learn_completeness.prove_window(d, raw, clock)
            parent = qualified.reduce(d, clock, rows, proof, [])["parent"]
        elif observed:
            parent, proof, members = qualified.observe(d, raw, clock, batch=batch)
        else:
            rows, proof, members = qualified.qualify(d, raw, clock)
            parent = qualified.reduce(d, clock, rows, proof, [])["parent"]
        amount = parent["value"]
        return {"value": amount, "inputs": parent["states"], "proof": proof,
                "types": {k: v.wire() for k, v in d.program.domains.items()},
                "display": display(number(amount) * (100 if d.model.format == "percent" else 1), 4)
                + d.model.unit}, members
    except Refusal as exc:
        issue = exc.wire()
        if exc.code == "population_gap" and "examples" in issue:
            # TSE indexes a composite identity as a tuple. Preserve its ordered parts
            # as a JSON array before hashing, metering, caching or sealing the event.
            issue["examples"] = {
                k: [list(key) if isinstance(key, tuple) else key for key in keys if _short(key)]
                for k, keys in issue["examples"].items()
            }
        return {"issue": issue}, None


def _changes(first, second):
    """Surface differences in the written rule independently of what this batch can show."""
    a, b = first.program.rule, second.program.rule
    changes = ["总体条件"] if a.population != b.population else []
    left, right = first.program.domains, second.program.domains
    if any(left[k] != right[k] for k in left.keys() & right.keys()):
        changes.append("字段类型")
    for name, term in a.inputs().items():
        other = b.inputs()[name]
        label = ("分子" if name == "left" else "分母") if a.right else "计算项"
        if (term.op, term.field) != (other.op, other.field):
            changes.append(label + "的输入列或算法")
        if term.where != other.where:
            changes.append(label + "的资格条件")
    return changes


def _compare(a, b, defs, results, witnesses, changed, samples):
    """Only compare complete pairs. An absent witness cannot refute membership."""
    before, after = results[a], results[b]
    left, right = witnesses[a], witnesses[b]
    if left is None or right is None:
        return {"status": "missing_evidence", "impact": "至少一侧未完成核验，无法判断差异。"}
    if (defs[a].model.unit != defs[b].model.unit or defs[a].model.format != defs[b].model.format
            or before["inputs"].keys() != after["inputs"].keys() or left.keys() != right.keys()):
        return {"status": "incomparable", "impact": "单位、计算结构或核对身份不一致，不能直接比较。"}

    # qualified.qualify returns one state for every verified day/key, even
    # outside the population. Count an eligible zero as a participating row.
    added = removed = population = eligibility = values = count = 0
    sampled = False
    for key, x in left.items():
        y = right[key]
        if x == y:
            continue
        count += 1
        changed.add(key)
        if not sampled and len(samples) < 8 and _short(key):
            sampled = True
            samples.add(key)
        xv, yv = x.get("values", {}), y.get("values", {})
        added += int(bool(yv) and not xv)
        removed += int(bool(xv) and not yv)
        population += int(x["population"] != y["population"])
        eligibility += int(xv.keys() != yv.keys())
        values += int(any(xv[k] != yv[k] for k in xv.keys() & yv.keys()))

    totals = {k: [v["value"], after["inputs"][k]["value"]] for k, v in before["inputs"].items()}
    same = before["value"] == after["value"]
    differs = count or not same or any(x != y for x, y in totals.values())
    if differs:
        impact = (f"总值{'相同' if same else '不同'}。后者新增计入 {added} 个对象日，移出 {removed} 个。"
                  f"总体归属改变 {population} 个，输入资格改变 {eligibility} 个，仍计入但输入值改变 {values} 个。")
    else:
        impact = "本期成员、资格、输入值和总值均相同。尚不能判定逻辑等价，仍需核对业务依据。"
    return {"status": "different" if differs else "same_observed", "value": "same" if same else "different",
            "rule_changes": _changes(defs[a], defs[b]), "totals": [before["display"], after["display"]],
            "different": count, "added": added, "removed": removed, "population_changed": population,
            "eligibility_changed": eligibility, "values_changed": values, "inputs": totals, "impact": impact}


def _feedback(defs, old, results, witnesses, period):
    from .learn_consequences import effects
    has_prior = defs[-1] is old
    n = len(defs) - int(has_prior)
    changed, samples, pairs = set(), set(), []
    for a, b in combinations(range(len(defs)), 2):
        pair = _compare(a, b, defs, results, witnesses, changed, samples)
        pairs.append({"a": a, "b": b if b < n else "prior", "logic": "unknown", **pair})
    if old and not has_prior:
        for i in range(n):
            pairs.append({"a": i, "b": "prior", "logic": "unknown", "status": "incomparable",
                          "impact": "原发布与候选的批次、日期、权限或身份映射无法对齐，不能把变化归于规则。"})
    for key in sorted(changed):
        if len(samples) == 8:
            break
        if _short(key):
            samples.add(key)
    examples = [{"key": list(key), "inclusion": [w.get(key) if w is not None else None for w in witnesses]}
                for key in sorted(samples)]
    comparable = any(pair["status"] in ("different", "same_observed") for pair in pairs)
    return {"period": period.wire() if period else None, "results": results[:n],
            "effects": effects(results[:n], witnesses[:n], period),
            "different": len(changed) if comparable else None,
            "prior": results[-1] if has_prior else None, "comparisons": pairs, "examples": examples,
            "previous_fields": {k: v.kind for k, v in old.program.domains.items()} if old else {},
            "changed_batch_or_mapping": bool(old and not has_prior)}


def _trial_key(state, period, method, links):
    key = _key(state, period, method)
    key["projection"] = digest({k: link.wire() for k, link in links.items()})
    return key


async def evaluate(s, p, state, turn, period=None):
    """Evaluate even an unsettled proposal. Only the host persists a study revision."""
    task = SimpleNamespace(id=turn.uid, revision=turn.revision, state=state)
    defs, links, old = await _plan(s, p, task)
    method = active("observation", True)["fingerprint"]
    basis = learn_registration.coverage(state)
    key = _trial_key(state, period.wire() if period else None, method, links)

    if basis:
        key["post_registration_action"] = turn.action_id

    async def read():
        if basis:
            raw, receipts, vector = await learning.read_trial(s, p, links, turn=turn, period=period)
        else:
            raw, receipts, vector = await read_projection(s, p, links, meter=turn.read_meter)
        try:
            window = period or _period(defs[0], links, raw)
        except Refusal as exc:
            feedback = _feedback(defs, old, [{"issue": exc.wire()} for _ in defs], [None] * len(defs), None)
        else:
            # The two projections can agree yet both omit a required member.
            # These independent obligations apply only to the current proposals.
            current = len(state["proposal"]["variants"])
            runs = [_result(d, raw, window, observed=bool(state.get("observation")),
                            batch=links.get("batch")) for d in defs]
            for definition, (result, members) in zip(defs[:current], runs[:current], strict=True):
                if members is not None:
                    result["census"] = learn_omissions.census(
                        definition, raw["base"], window, members, learn_omissions.fields(state))
            if basis:
                for i in range(current):
                    runs[i] = learn_registration.compare_external(basis, window.wire(), *runs[i])
            results, witnesses = zip(*runs)
            feedback = _feedback(defs, old, list(results), witnesses, window)
        return {"feedback": feedback, "receipts": receipts, "vector": vector}

    try:
        evidence = await turn.evidence("trial", key, read)
    except Refusal as exc:
        # A diagnostic performed before the user chose a period may exceed its
        # read limit. Keep the proposal available for a period-bound review.
        if basis or turn.kind == "trial" or exc.code not in ("row_budget", "truncated"):
            raise
        feedback = _feedback(defs, old, [{"issue": exc.wire()} for _ in defs], [None] * len(defs), None)
        evidence = dict(feedback=feedback, vector={}, receipts=[])
    result = {**evidence, "method": method, "rule": digest(state["proposal"])}
    return {**result, "binding": _binding(task, result)}


_HINTS = {
    "population_gap": "核对应报与实收的键和日期，缺报不能补零。",
    "no_control": "需要独立应报依据。",
    "null_identity": "核对复合身份，不能自行填补空键。",
    "bad_business_date": "核对业务日期列。",
    "invalid_date": "核对日期格式和日期角色。",
    "missing_period": "缺少可核对的业务日期。",
    "physical_type": "核对物理类型。",
    "not_numeric": "核对数值列及精度。",
    "invalid_code": "核对身份或编码列。",
    "boolean_type": "核对布尔类型与编码。",
    "unknown_membership": "条件依赖空值，需确认空值语义。",
    "null_value": "符合资格的记录缺少输入值。",
    "empty_population": "总体为空，核对限定和编码依据。",
    "denominator_domain": "分母不在允许范围，核对分母资格与输入。",
}


def model_feedback(trial, *, share: bool) -> dict:
    """Closed summary. Never forward receipts, keys, example rows or free-text diagnostics."""
    if share is not True:
        return {"status": "local_only"}
    feedback = trial["feedback"]
    results = []
    for entry in feedback["results"]:
        if "issue" in entry:
            issue = entry["issue"]
            code = issue.get("code")
            item = {"issue": code if code in _HINTS else "trial_failed", "hint": _HINTS.get(code, "需本地核对。")}
            gaps = issue.get("proof", {}).get("differences", {})
            if code == "population_gap":
                item["gaps"] = {k: gaps[k] for k in ("uncovered_days", "missing", "extra", "duplicates",
                                                    "duplicate_obligations") if type(gaps.get(k)) is int and gaps[k]}
            results.append(item)
        else:
            results.append({"status": "computed"})
    pairs, counts = [], []
    allowed = ("different", "added", "removed", "population_changed", "eligibility_changed", "values_changed")
    for pair in feedback.get("comparisons", []):
        if (type(pair.get("a")) is int and (type(pair.get("b")) is int or pair.get("b") == "prior")
                and pair.get("status") in ("same_observed", "different", "missing_evidence", "incomparable")
                and pair.get("value") in ("same", "different", None)):
            pairs.append([pair["a"], pair["b"], pair["status"], pair.get("value")])
            counts.append({k: pair[k] for k in allowed if type(pair.get(k)) is int and pair[k] >= 0})
    return {"results": results, "comparisons": pairs, "counts": counts, "logic": "unknown"}


async def decide(s, p, uid, body, *, preview=False):
    operation = None if preview else governance.submission(p, ["study", uid], body)
    if existing := await governance.prior_submission(s, p, operation):
        await learning.study(s, p, uid)
        return existing
    task = await learning.study(s, p, uid, body.revision)
    state = task.state
    trial = state.get("trial")
    require(learn_eligibility.current(task), "pending_knowledge",
            "本版缺少有效的登记、原件、完整性依据或同版试算，不能送审。", status=409)
    results = trial["feedback"]["results"]
    require(body.index == 0, "trial_failed", "须先解决当前候选选择。")
    vector = trial["vector"]
    signed = learn_registration.confirmed(state)
    level = signed["agreement"]["assurance_level"]
    require(vector and (level == "L2" or body.independent), "no_control", "请确认独立应报依据与同批次快照。")
    # Re-resolve exactly the union projection used in the trial, including the
    # prior if compared. Never run another customer query at decision time.
    _, links, old = await _plan(s, p, task)
    current = await reader.describe_sources(s, links, p, windowed=True)
    await validate_actor(s, p)
    require(current["vector"] == vector, "trial_changed", "来源、快照或可见范围已变化，请重新核对。", status=409)
    task = await learning.study(s, p, uid, body.revision)
    require(learn_eligibility.current(task) and task.state["review_basis"] == state["review_basis"],
            "pending_knowledge", "本版依据失效或历史记录不完整，请重新核对。")
    evidence = {"review_basis": state["review_basis"], "method": trial["method"], "choice": body.index,
                "basis": body.basis, "material": digest(state["materials"]), "control": signed["control"],
                "glossary": signed["glossary"], "trust_label": learn_completeness.label(level),
                "registration": learn_registration.review_receipt(state),
                "pins": {k: digest([v["snapshot"], v["sha"], v["source"]]) for k, v in vector.items()},
                "location": state["locations"][body.index], "feedback": trial["feedback"],
                "receipts": digest(trial["receipts"]), "actor": p.username or "工作区"}
    inherited = {}
    owner = p.username or "工作区"
    if old:
        from ..tsm.identity import inherit
        inherited = inherit(old.program, results[body.index]["types"], body.continuity)
        evidence["continuity"] = body.continuity
        owner = old.model.owner
        evidence["investigation"] = state.get("feedback")
        evidence["previous"] = state["previous"]
    d = compile_rule(task, body.index, owner, review=evidence, readers=body.readers, inherited=inherited)
    learn_completeness.controlled(d, signed["control"])
    if state.get("zone"):
        d.binding.calendar = Calendar(zone=state["zone"])
    if preview:
        return await governance.impact(s, d, p)
    return await governance.submit(s, d, p, expected=state.get("previous"), operation=operation)
