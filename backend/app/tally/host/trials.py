"""Compare proposed interpretations on a single managed read. A trial cannot publish."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta
from itertools import combinations
from types import SimpleNamespace

from pydantic import Field, StrictBool

from app.db.base import new_id, utcnow
from ..contracts import Contract, Label, Member, Period, Refusal, digest, display, number, require
from ..editions import active
from ..tse import assurance, calendar, composite, executor_v2, qualified, reader
from ..tsm.knowledge import Proposal, composite as has_formula, semantic_projection
from ..tsm.metrics import references
from ..v2_contracts import CompositeExecutionResultV3, ConsequenceContrast, ExecutionRequestV2, ExecutionResultV2
from ..tsm.binding import Calendar
from ..tsm.graph import compile_rule
from . import access, governance, learn_completeness, learn_eligibility, learn_omissions, learn_registration, learning
from .access import KnowledgeInstant, authorize, validate_actor
from .learning_checks import read_projection
from .learn_completeness import Observation


class Trial(Contract):
    revision: int
    additional_status: list[Member] | None = Field(default=None, max_length=256)
    reported: learn_omissions.Reference | None = None
    observation: Observation | None = None
    period: Period | None = None
    as_of: KnowledgeInstant | None = Field(default=None, exclude_if=lambda v: v is None)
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


async def project_study(s, p, view, task=None):
    """Expose the DAG-aware registration and keep replay materials in the journal."""
    from . import learn_signing
    if not has_formula(view.get("proposal")):
        return view
    trial = view.get("trial") or {}
    for entry in trial.get("feedback", {}).get("results", []):
        entry.pop("composite", None)
        entry.pop("execution", None)
        if entry.get("proof"):
            entry["proof"] = access.public_observation(entry["proof"])
    for key in ("receipts", "vector"):
        trial.pop(key, None)
    if view.get("historical"):
        return view
    task = task or await learning.study(s, p, view["id"])
    if not getattr(task, "learning_head", None) or task.revision != view["revision"]:
        return view
    current = learn_signing.projection(task)
    enabled = bool(not task.in_flight and task.registration_grant)
    reg = learn_registration.present(current["current"], current, enabled)
    if reg:
        progress = view["progress"]
        progress.update(registration=reg, issue_id=reg["issue_id"], observation_allowed=False)
        active = getattr(task, "registration", None)
        if active:
            reg.update(lifecycle=active.status, assurance_level=active.assurance_level,
                       sealed_trial_id=active.sealed_trial_id, re_review_required=active.re_review_required)
            view["trust_label"] = learn_completeness.label(active.assurance_level if progress["can_submit"] else "L1")
            if active.re_review_required:
                progress.update(trial_readonly=True, reason="试算出现了新的差异。", resume="请重新核对审核包并登记。")
        progress["verification"]["trial_basis"] = bool(
            enabled and active and not active.re_review_required and learn_registration.confirmed(task.state))
    return view


async def trial(s, p, uid, body):
    task = await learning.study(s, p, uid)
    if has_formula(task.state.get("proposal")):
        return await composite_turn(s, p, task, body)
    return await learning._advance(s, p, task, deepcopy(task.state), body, evaluate=evaluate)


async def composite_turn(s, p, task, body):
    """Composite decisions use the same fenced learning journal with a DAG trial, never L1 local exploration."""
    from . import learn_signing, learning_turn
    selection = getattr(body, "selection", None)
    state = deepcopy(task.state)
    learning._require_current(task)
    turn = learning_turn.Turn(s, p, state, task, body, "answer" if selection else "trial")
    async with learn_eligibility.reservation(task.id):
        prior = await turn.reserve()
    if prior:
        return prior if selection else learning._trial_response(prior)
    try:
        if selection:
            verified = (await learn_registration.verify_packet(s, p, task, selection.registration)
                        if selection.action == "register" else None)
            control = verified and verified["control"]
            pending = state
            if verified:
                selected, _ = learn_registration.selected(state["mandate"], {"index": control["variant"]}, control)
                pending = dict(state, proposal=selected)
            grant = await learn_signing.authority(s, p, pending, control)
            state.pop("inquiry", None)
            state["interview_open"] = False
            learn_registration.apply_selection(state, body.issue_id, selection, task_id=turn.uid,
                                                revision=turn.revision, action_id=turn.action_id,
                                                actor=access.identity(p), authority=grant, verified=verified)
        else:
            signed = learn_registration.confirmed(state)
            require(signed and not body.observation and body.additional_status is None
                    and not getattr(task.registration, "re_review_required", False),
                    "registration_missing", "组合试算须先确认同版审核包。")
            require(await learn_signing.authority(s, p, state) == signed["authority"],
                    "grant_changed", "登记授权已变化。", status=403)
            period = Period.model_validate(signed["agreement"]["period"])
            require(body.period in (None, period), "period_changed", "期间变更需要重新登记。")
            if body.reported is not None:
                state["reported"] = body.reported.wire()
            state["trial"] = await evaluate(s, p, state, turn, period)
            state["inquiry"] = dict(ask=False, decisions=[])
        state.pop("reconciliation", None)
        if state.get("reported") and state.get("trial"):
            state["reconciliation"] = learn_omissions.discrepancy(
                state["reported"], state["trial"], state["proposal"]["unit"])
        result = await learning.save(s, p, task, await turn.finish(state), turn=turn)
    except BaseException as exc:
        await turn.abort(exc)
        raise
    return result if selection else learning._trial_response(result)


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


def _key(state, period, method, *, as_of=None):
    # A clarification or reworded quote can reuse a computation. Bind the full
    # proposal and its exact evidence separately when attaching it to the study.
    prop = state["proposal"]
    ctl = state.get("control") or {}
    if Proposal.model_validate(prop).extended() or ctl.get("by_fact"):
        projection = semantic_projection(prop, fact_controls=ctl.get("fact_controls"))
        return dict(version=2, method=method, zone=state["zone"], period=period, as_of=as_of or ctl.get("as_of"),
                    previous=state.get("previous"), tables=digest(state["tables"]), control=digest(ctl),
                    semantic_projection=projection.wire(), coverage=learn_registration.coverage(state),
                    variants=[semantic_projection(dict(prop, variants=[v])).combined_digest for v in prop["variants"]],
                    observation=digest(state.get("observation")))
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
                   _key(state, trial["feedback"]["period"], trial["method"], as_of=trial["feedback"].get("as_of")),
                   trial["vector"], trial["rule"], trial["feedback"], trial["receipts"]])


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
    if Proposal.model_validate(state["proposal"]).extended() or (state.get("control") or {}).get("by_fact"):
        return await _graph_trial(s, p, task, turn, period)
    require(not getattr(getattr(turn, "body", None), "as_of", None), "unsupported_as_of", "指定知识时点需要事实知识时点列。")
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
    native = "by_fact" in signed["control"]
    if native:
        graph = learn_completeness.graph_for(state, overrides=signed["control"]["overrides"])
        _, vector_now = await _trial_inputs(s, p, graph)
        current = {"vector": vector_now}
        old = (await authorize(s, p, state["previous"])).d if state.get("previous") else None
    else:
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
                "location": state["locations"][body.index], "feedback": governance.review_feedback(trial["feedback"]),
                "receipts": digest(trial["receipts"]), "actor": p.username or "工作区"}
    inherited = {}
    owner = p.username or "工作区"
    if native:
        evidence.update(study=task.id, revision=task.revision, previous=state.get("previous"))
        owner = getattr(old, "owner", None) or getattr(getattr(old, "model", None), "owner", owner)
        d = learn_completeness.graph_for(state, owner=owner, review=evidence, readers=body.readers,
                                         overrides=signed["control"]["overrides"])
        if preview:
            return await governance.impact(s, d, p)
        return await governance.submit(s, d, p, expected=state.get("previous"), operation=operation)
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


async def _trial_inputs(s, p, graph):
    if not references(graph):
        return None, (await access.graph_metadata(s, p, graph))["vector"]
    bundle, children = await governance.resolve_metrics(s, p, governance.candidate_wrapper(graph))
    if any("C02" in r.head.disabled for r in children.values()):
        from ..tae.axes import discover_axes
        require(not discover_axes(graph, bundle=bundle).common_axes,
                "operation_disabled", "依赖指标的分组已暂停，请恢复后再试算。", status=409)
    _, vector = await governance.metric_metadata(s, p, bundle, children)
    return bundle, vector


def _trial_request(state, graph, period, as_of, bundle=None):
    from ..tsm.evaluation import dimensions
    # Exercise all common dimensions in the accounting proof. Role terms
    # available to only one branch are projected by graph_for(trial=True).
    common = sorted(k for k in dimensions(graph) if all(
        k in graph.binding.facts[f].term_columns or any(e.from_fact == f and k in e.exposed_terms
                                                       for e in graph.binding.relations.values()) for f in graph.facts))
    if bundle:
        from ..tae.axes import discover_axes
        common = [a.term_id for a in discover_axes(graph, bundle=bundle).common_axes]
    return ExecutionRequestV2(release_id=state["object"], period=period, as_of=as_of, groups=common[:8],
                              requested_assurance=(state.get("control") or {}).get("level", "L1"), query_budget=64)


def _graph_result(graph, result, request, composite_result=None):
    proof = result.assurance
    require(result.parent_total is not None, "no_value", "试算没有可核对的母体总值。")
    amount = number(result.parent_total)
    inputs = {k: dict(value=v) for k, v in result.parent_operands.items()}
    rows = sum(p.raw_row_count for p in proof.fact_proofs.values())
    # Aggregation proves totals, not a census of categories excluded by a rule.
    census = dict(complete=False, period=request.period.wire(), rows=rows, fields=[], groups=[])
    execution = result.wire()
    extra = {}
    if composite_result:
        # The learning inventory enumerates local proof inputs only. The full
        # independent execution is retained unchanged for composite replay.
        local = composite_result.hybrid_local_results.get(request.release_id)
        execution["replay_material"]["proof_inputs"] = local.wire()["replay_material"]["proof_inputs"] if local else {}
        extra["composite"] = composite_result.wire()
    return dict(**extra, value=result.parent_total, display=display(amount * (100 if graph.display_format == "percent" else 1), 4)
                + graph.unit, inputs=inputs, types={}, census=census, execution=execution,
                proof=dict(complete=proof.achieved_level != "L1", observed=rows, expected=rows if proof.control_digest else None,
                           membership=result.replay_material["partition_digest"], assurance=proof.wire()))


async def run_graph(s, p, state, period, as_of, *, turn=None, index=0, overrides=None):
    control = state.get("control") or {}
    graph = learn_completeness.graph_for(state, index, trial=True,
                                         overrides=control.get("overrides") if overrides is None else overrides)
    bundle, vector = await _trial_inputs(s, p, graph)
    request = _trial_request(state, graph, period, as_of, bundle)
    pins = {sid: v["snapshot"] or v["source"] for sid, v in vector.items()}
    meter = learning.TrialMeter(s, p, turn)
    full = None
    if bundle:
        full = await composite.execute_composite_request(s, p, bundle, request, side="trial", source_pins=pins, meter=meter)
        composite.verify_composite_replay(full, request, side="trial")
        result = full.parent_result
    else:
        result = await executor_v2.execute_request(s, p, graph, request, side="trial", source_pins=pins, meter=meter)
        assurance.verify_replay_proofs(graph, request, result, side="trial")
    statements = [q for event in meter.receipts for q in event["evidence"]["statements"]]
    require(statements and statements == result.replay_material["dependency_queries" if bundle else "queries"], "trial_receipt", "试算读取顺序与回执不符。")
    action = turn.action_id if turn else new_id()
    receipts = []
    for entry in meter.receipts:
        for i, stmt in enumerate(entry["evidence"]["statements"]):
            sid = stmt["source_id"]
            receipts.append(dict(execution_id=action, source_id=sid, snapshot=vector[sid]["snapshot"],
                                 domain=vector[sid]["domain"], query_id=entry["query_id"] + "/" + str(i),
                                 row_count=stmt["rows"], statement_hash=stmt["statement_digest"],
                                 truncated=False, content=digest(stmt), statement=stmt))
    return _graph_result(graph, result, request, full), vector, receipts


async def _metric_evidence(turn, key, read):
    """No raw-table grant or memo reuse. Meter a fresh execution of the signed metric closure only."""
    import asyncio
    from time import monotonic
    from .learn_guard_reads import ReadMeter

    turn.settled()
    await turn.check()
    require(turn.kind == "trial" and key.get("post_registration_action") == turn.action_id
            and turn.resources["remaining"]["reads"] > 0, "read_budget", "需要已登记试算和可用额度。")
    item = dict(kind="trial", key=digest([turn.vector, key]), status="reserved", at=utcnow().isoformat(),
                adopted=False, dispatched=False)
    turn.usage["reads"].append(item)
    await turn.persist()
    started = monotonic()
    try:
        await turn.check()
        async with asyncio.timeout(max(0, (turn.deadline - utcnow()).total_seconds())):
            value = await read()
        ReadMeter(turn, item).verify(value)
        await turn.check()
        item.update(digest=digest(value), status="received", adopted=True)
        turn.memo[item["key"]] = dict(source=turn.action_id, digest=item["digest"], value=deepcopy(value))
    except BaseException as exc:
        pending = any("evidence" not in q for q in item.get("trial_queries", ()))
        item.update(status="unknown" if pending else "refused", complete=False,
                    code=exc.code if isinstance(exc, Refusal) else "trial_failed")
        raise
    finally:
        item["ms"] = round((monotonic() - started) * 1000)
        await turn.persist()
    return value


async def _graph_trial(s, p, task, turn, period):
    state = task.state
    control = state.get("control") or {}
    require(period, "period_required", "请指定试算期间。")
    requested = getattr(getattr(turn, "body", None), "as_of", None)
    if (state.get("observation") or {}).get("decision", {}).get("batch"):
        raise Refusal("control_scope", "请在登记审核包中逐个指定事实的核对依据。")
    if control:
        require(not requested or (control.get("as_of") and requested == datetime.fromisoformat(control["as_of"])),
                "as_of_changed", "知识时点变更需要重新登记。")
    require(not requested or requested <= utcnow(), "future_cutoff", "不能使用未来的知识时点。")
    as_of = control.get("as_of") or (turn.body.wire()["as_of"] if requested else None)
    method = active("observation", True)["fingerprint"]
    key = _key(state, period.wire(), method, as_of=as_of)
    if key["coverage"]:
        key["post_registration_action"] = turn.action_id

    async def read():
        results, receipts, vector = [], [], {}
        for index in range(len(state["proposal"]["variants"])):
            result, sources, events = await run_graph(s, p, state, period, as_of, turn=turn, index=index)
            results.append(result)
            vector.update(sources)
            receipts.extend(events)
        feedback = dict(period=period.wire(), graph_trial=True, as_of=as_of, results=results, comparisons=[],
                        examples=[], prior=None, different=None, previous_fields={}, changed_batch_or_mapping=False)
        return dict(feedback=feedback, receipts=receipts, vector=vector)

    evidence = (await _metric_evidence(turn, key, read) if has_formula(state["proposal"])
                else await turn.evidence("trial", key, read))
    result = dict(**evidence, method=method, rule=digest(state["proposal"]))
    return dict(**result, binding=_binding(task, result))


def verify_trial_graph(state, signed):
    """Only independently replayed TSE statements can satisfy per-fact obligations."""
    trial, control = state["trial"], signed["control"]
    feedback = trial["feedback"]
    vector = trial["vector"]
    assets = [state["tables"][t] for t in learn_registration.bound_tags(state["proposal"], control)]
    graph = learn_completeness.graph_for(state, trial=True, overrides=control["overrides"])
    local = {a["source_id"] for a in assets}
    pins = (local <= vector.keys() if references(graph) else local == vector.keys()) and all(
        (v := vector[a["source_id"]])["snapshot"] == a["snapshot_id"] and (not v["snapshot"] or v["sha"])
        and (v["source"], v["domain"]) == (a["source"], a["domain"]) for a in assets)
    if not pins or not feedback.get("graph_trial") or len(feedback["results"]) != 1:
        return pins, False
    entry, = feedback["results"]
    full = CompositeExecutionResultV3.model_validate(entry["composite"]) if references(graph) else None
    request = _trial_request(state, graph, signed["agreement"]["period"], control["as_of"], full.dag if full else None)
    if full:
        require(full.dag.parent_release == governance.candidate_wrapper(graph),
                "trial_changed", "试算的父定义与登记不一致。")
        composite.verify_composite_replay(full, request, side="trial")
        result = full.parent_result
        proof = result.assurance
        queries = result.replay_material["dependency_queries"]
    else:
        result = ExecutionResultV2.model_validate(entry["execution"])
        proof = assurance.verify_replay_proofs(graph, request, result, side="trial")
        queries = result.replay_material["queries"]
    require(feedback["period"] == request.period.wire() and feedback["as_of"] == control["as_of"]
            and _graph_result(graph, result, request, full) == entry and learn_eligibility.receipts_match(trial)
            and result.replay_material["source_pins"] == {sid: v["snapshot"] or v["source"] for sid, v in vector.items()}
            and len(trial["receipts"]) == len(queries) and all(
                (r["statement"], r["source_id"], r["row_count"], r["content"], r["statement_hash"]) ==
                (q, q["source_id"], q["rows"], digest(q), q["statement_digest"])
                for r, q in zip(trial["receipts"], queries)), "trial_receipt", "试算与原始读取凭据不一致。")
    bindings = signed["agreement"].get("fact_controls", {})
    return pins, (proof.achieved_level == signed["agreement"]["assurance_level"]
                  and bindings.keys() == graph.facts.keys() and all(
                      b["row_count"] == fp.raw_row_count and b["mode"].startswith(fp.achieved_level)
                      and b["content_digest"] == (vector[b["source_id"]]["sha"] if fp.achieved_level == "L3"
                                                  else fp.control_digest)
                      for fid, fp in proof.fact_proofs.items() for b in [bindings[fid]]))


def graph_contrasts(graph, result):
    anchors = {"fact_day": "发生日", "period_end": "期末", "as_of_date": "知识时点业务日"}
    modes = {"static": "静态", "scd2_interval": "有效期间", "as_of": "知识时点"}
    lifecycles = {"rows": "原始行", "latest": "最新修订", "increments": "连续增量",
                  "unique": "唯一业务键", "effective_view": "上游生效视图"}
    rows = []
    if full := result.get("composite"):
        closure = full["watermark_closure"]
        rows.append(ConsequenceContrast(
            contrast_id=digest(closure), summary="固定发布与共同水位",
            variant_values={"总值": result["display"], "最低保障": closure["minimum_achieved_level"],
                            "共同水位": closure.get("common_watermark") or "尚未闭合"},
            affected_row_count=0))
    for fid, proof in result["proof"]["assurance"].get("fact_proofs", {}).items():
        for join in proof["join_proofs"]:
            rows.append(ConsequenceContrast(
                contrast_id=join["proof_digest"],
                summary=f"角色 {join['role']} · {modes[join['temporal_mode']]} · {anchors[join['temporal_anchor']]}",
                variant_values={"关联成功": str(join["joined_rows"] - join["unmatched_rows"]),
                                "未匹配": str(join["unmatched_rows"])}, affected_row_count=join["unmatched_rows"]))
        rows.append(ConsequenceContrast(contrast_id=digest([fid, proof]),
                    summary=f"事实 {fid} · {lifecycles[graph.facts[fid].revision_mode]}",
                    variant_values={"闭合后记录": str(proof["raw_row_count"]),
                                    "核实空日": str(len(proof["verified_empty_days"])),
                                    "规则作用域": str(len(proof["rule_schedule_digests"]))},
                    affected_row_count=proof["raw_row_count"]))
    return rows
