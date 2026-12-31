"""Coverage grades describe evidence. They cannot grant submission or publication."""
from __future__ import annotations

from collections import Counter
from datetime import timedelta

from pydantic import Field

from ..tsm.graph import Program
from ..tse import calendar, qualified
from ..tse.assurance import classify_days, trust_label as label
from ..tse.request import tree
from ..v2_contracts.tse_plan import AssuranceReceipt
from ..tsm.binding import DayBinding, TableRef
from ..tsm import predicates

from ..contracts import Contract, Member, Period, Refusal, digest, require
from . import learn_registration


class Batch(Contract):
    # The operator selects columns in another approved snapshot, never a supplied count.
    table: Member
    day: Member
    count: Member


class Observation(Contract):
    version: Member
    option_id: Member
    item_ids: list[Member] = Field(min_length=1, max_length=4096)
    batch: Batch | None = None
    retained: list[Member] = Field(default_factory=list, max_length=12)


def observation_scope(state):
    """Conditional exploration never discharges a question or a missing proof."""
    m = state.get("mandate")
    if not m or m["status"] != "open":
        return None
    original = m["original"]
    if (original["roster"] or original["question"] or state.get("question") or state.get("notices")
            or len(original["variants"]) != 1 or state["proposal"] != original):
        return None
    if original["unresolved"] and state.get("observed_only") is not True:
        return None
    # Index the occurrence, including identical comments, against this exact offer.
    return [dict(id=digest([m["version"], "unresolved", index, value]), text=value)
            for index, value in enumerate(original["unresolved"])]


def record(state, turn, request, grant):
    """An authenticated operator confirms one interpretation and period, before any read."""
    choice = request.observation
    m = state.get("mandate")
    require(grant and m and request.period and request.request_id and choice.version == m["version"]
            and m["actor"] == turn.actor and m["task_id"] == turn.uid and m["status"] == "open"
            and m["scope"] == learn_registration.scope_of(state) and m["material"] == digest(state["materials"])
            and m["answers"] == digest(state.get("answers", [])) and state["proposal"] == m["original"]
            and (pending := observation_scope(state)) is not None,
            "observation_scope", "探索必须绑定授权、原提议、明确期间和已核对的单表范围。")
    require(choice.retained == [u["id"] for u in pending]
            and (not pending or choice.batch is None),
            "observation_unresolved", "逐项保留未决前提。存在未决前提时只可做最低等级的条件试算。")
    opt, *others = list(learn_registration.options(m))
    require(not others and choice.option_id == opt["id"]
            and choice.item_ids == [i["id"] for i in opt["items"]],
            "observation_items", "请核对本版唯一解释的全部登记项。")
    entry = dict(kind="observation", revision=turn.revision, action=turn.action_id,
                 actor=turn.actor, period=request.period.wire(), scope=m["scope"], authority=grant,
                 decision=choice.wire())
    state["observation"] = entry
    turn.usage["observation"] = digest(entry)


def batch_link(state):
    decision = (state.get("observation") or {}).get("decision", {})
    fields = decision.get("batch")
    if not fields:
        return None
    table, day, count = fields["table"], fields["day"], fields["count"]
    control = state["tables"].get(table)
    data = state["tables"][state["proposal"]["fact"]["table"]]
    require(control and control["source_id"] != data["source_id"] and control["snapshot_id"]
            and control["snapshot_id"] != data["snapshot_id"] and day != count
            and {day, count} <= control["columns"].keys(),
            "batch_scope", "批次核对需要另一份可访问的控制表，每日一条控制数。")
    types = control["columns"]
    for name, kind in ((day, "date"), (count, "number")):
        predicates.domain(types[name], kind)
    link = DayBinding(**{k: control[k] for k in TableRef.model_fields},
                      date_column=day, fields={"total": count})
    link._physical = {name: types[name] for name in (day, count)}
    return link


def _matched_control(state, observation, feedback, proof):
    """A true flag alone cannot identify the daily control that was compared."""
    try:
        batch = batch_link(state)
        if not batch:
            return False
        period = Period.model_validate(observation["period"])
        control = proof["batch"]
        return (feedback["period"] == observation["period"] and proof["complete"] is False
                and bool(proof["observed_keys"]) and control["matched"] is True
                and control["snapshot"] == batch.snapshot_id and control["table"] == batch.table
                and control["day"] == batch.date_column and control["count"] == batch.fields["total"]
                and type(control["days"]) is int and type(control["received"]) is int
                and control["received"] == control["days"] == period.days and bool(control["control"]))
    except (KeyError, TypeError, ValueError, AttributeError, Refusal):
        return False


def levels(task, report):
    """Ignore display flags. A superseded or partial receipt cannot be a control total."""
    state = task.state
    trial = state.get("trial") or {}
    feedback = trial.get("feedback", {})
    results = feedback.get("results", [])
    if not getattr(task, "learning_head", None) or getattr(task, "in_flight", False):
        return []
    if report["ready"]:
        return [state["control"]["level"]]
    output = ["L1" if value.get("value") is not None and not value.get("issue") else None for value in results]
    observation = state.get("observation")
    if not observation or output != ["L1"] or not getattr(task, "observation_verified", False):
        return output
    if _matched_control(state, observation, feedback, results[0].get("proof")):
        return ["L2"]
    return output


class ControlledProgram(Program):
    """Include the approved daily controls in study and scoped replay projections."""
    def links(self, axes=None):
        links = super().links(axes)
        control = self.evidence.get("control") or {}
        if control.get("batch"):
            batch = control["batch"]
            day, total = batch["control_day_column"], batch["control_count_column"]
            link = DayBinding(source_id=batch["source_id"], table=batch["control_table"],
                              snapshot_id=control.get("batch_snapshot", control["snapshot_id"]),
                              date_column=day, fields={"total": total})
            link._physical = control.get("batch_physical", control["physical"])
            links["batch"] = link
        # The reader checks every pair of DayBindings on the consumption
        # transactions. An omitted proof or a generic projection must not
        # bypass that check when a packet or a fresh trial is compiled.
        if control:
            required = {"base"}
            if control["level"] == "L3":
                required.add("expected")
            if control["level"] == "L2" or control.get("batch"):
                required.add("batch")
            require(set(links) == required and all(isinstance(link, DayBinding) for link in links.values()),
                    "control_scope", "实收、逐键清单与按日控制数须作为同一组完整的按日绑定核验。")
        return links


def controlled(d, control):
    if control:
        p = d.program
        d.program = ControlledProgram.model_validate({**p.wire(), "evidence": {**p.evidence, "control": control}})
    return d


def query_obligations(d, request):
    from ..tse.request import obligations
    result = obligations(d, request)
    if control := d.program.evidence.get("control"):
        result["trust_label"] = label(control["level"])
        if control["level"] == "L2":
            result["roster"] = "dated_control_totals"
    return result


def prove_window(d, raw, window, filters=(), logic=None):
    """Compare the unfiltered day/identity projection first. Only then evaluate P and U/Q."""
    pg = d.program
    ctl = pg.evidence["control"]
    level = ctl["level"]
    period = Period(start=window["start"], end=window["end"])
    require(calendar.resolve(period, d.binding.calendar) == window, "window_drift", "业务期间与日历不符。")
    days = {(period.start + timedelta(days=i)).isoformat() for i in range(period.days)}
    actual, duplicates = qualified.index_rows(raw["base"], pg.fact, window, d.binding.calendar, pg.domains)
    require(not duplicates, "duplicate_fact", "未筛选的事实中存在重复业务日键。")
    counts = Counter(k[0] for k in actual)
    totals = {}
    obligated = set()
    if level == "L3":
        expected, conflicts = qualified.index_rows(raw["expected"], pg.roster, window, d.binding.calendar, pg.control)
        require(not conflicts and actual.keys() == expected.keys(), "population_gap",
                "过滤前实收与独立应报清单不一致。", missing=len(expected.keys() - actual.keys()),
                extra=len(actual.keys() - expected.keys()), duplicates=len(conflicts))
        proof_digest = digest(sorted(expected))
        expected_count = len(expected)
        obligated = {key[0] for key in expected}
    if ctl.get("batch"):
        batch = pg.links()["batch"]
        day, count = batch.date_column, batch.fields["total"]
        date_value = predicates.domain(batch._physical[day], "date").read
        amount = predicates.domain(batch._physical[count], "number").read
        for item in raw["batch"]:
            row = item["row"]
            date = date_value(row[day])
            require(date is not None, "invalid_control", "控制记录必须注明日期。")
            key = date.isoformat()
            if key not in days:
                continue
            value = amount(row[count])
            require(value is not None and value >= 0 and value == int(value) and key not in totals,
                    "invalid_control", "每日须有唯一非负整数控制总数。")
            totals[key] = int(value)
        require(totals.keys() == days and all(counts[k] == totals[k] for k in days),
                "batch_mismatch", "缺少日期控制或实收行数不符。零业务日也需提供零控制数。",
                missing_days=sorted(days - totals.keys()))
        proof_digest = digest([proof_digest, totals]) if level == "L3" else digest(totals)
        expected_count = sum(totals.values())
    empty, missing = classify_days(days, counts, totals, allow_empty_days=ctl["allow_empty_days"],
                                   obligated=obligated)
    require(not missing, "population_gap", "缺少已获准的逐日零控制数，不能把缺报算作空日。",
            missing_days=sorted(missing), verified_empty_days=sorted(empty))
    assurance = AssuranceReceipt(achieved_level=level, requested_level=level, trust_label=label(level),
                                 control_digest=proof_digest, verified_empty_days=sorted(empty),
                                 allow_empty_days=ctl["allow_empty_days"])
    proof = dict(expected=expected_count, observed=len(actual), complete=True, differences={},
                 keys=digest(sorted(actual)), assurance=assurance.wire())
    if not actual and not filters:
        names = dict.fromkeys(pg.rule.inputs(), 0)
        proof.update(population=0, in_scope=0, participants=0, ineligible=0, qualified=names,
                     zeros=names, membership=digest([]), contexts={"empty": digest(window)})
        return [], proof, {}
    return qualified._members(d, actual, window, proof, filters, logic)


def endpoint(d, raw, clock, request, groups):
    rows, proof, states = prove_window(d, raw, clock, request.filters, tree(request))
    point = qualified.reduce(d, clock, rows, proof, groups)
    if d.program.evidence["control"]["level"] == "L2":
        point["coverage"]["base"]["rule"] = "dated_control_totals"
    point.update(assurance=proof["assurance"], trust_label=proof["assurance"]["trust_label"])
    materials = dict(raw=raw, raw_hash=digest(raw), eligibility=[[list(k), v] for k, v in states.items()],
                     facts={"base": rows}, clock=clock, groups=groups)
    return point, materials


def compute(bound, groups, raw):
    d = bound.definition
    if not d.program.evidence.get("control"):
        return qualified.compute(bound, groups, raw)
    points, materials, issue = {}, {}, None
    for side, clock in bound.windows.items():
        try:
            selected = {}
            for name, link in d.program.links().items():
                selected[name] = [item for item in raw[name] if clock["start"] <= calendar.locate(
                    item["row"][link.date_column], link.date_kind, d.binding.calendar)[0].isoformat() < clock["end"]]
            points[side], materials[side] = endpoint(d, selected, clock, bound.request, groups)
        except Refusal as exc:
            if side != "reference":
                raise
            issue = exc.wire()
    return points, materials, issue


def replay(d, q, original, clock, receipts):
    if not d.program.evidence.get("control"):
        return qualified.replay(d, q, original, clock, receipts)
    raw, links = original["raw"], d.program.links()
    require(raw.keys() == links.keys() and clock == original["clock"], "window_drift", "原始范围不一致。")
    for name, link in links.items():
        found = [r for r in receipts.values() if r["source_id"] == link.source_id]
        key = digest([clock["start"], clock["end"]])
        require(len(found) == 1 and found[0]["snapshot"] == link.snapshot_id and not found[0]["truncated"]
                and all(item["query_id"] == found[0]["query_id"] and 0 <= item["index"] < found[0]["row_count"]
                        for item in raw[name])
                and found[0]["windows"][name][key] == digest([[r["index"], r["row"]] for r in raw[name]]),
                "receipt_mismatch", "原件的来源与期间回执不符。")
    point, rebuilt = endpoint(d, raw, clock, q, original["groups"])
    require(all(original.get(k) == v for k, v in rebuilt.items()), "scope_mismatch", "无法重建原件事实及资格。")
    return point


def graph_for(state, index=0, *, owner="工作区", review=None, readers=(), overrides=None, trial=False):
    """Resolve study-local tags and type each operand in its own fact's catalog."""
    from ..tsm.binding import Calendar
    from ..tsm.ir import compile_authoring, compile_expression
    from ..tsm.knowledge import Proposal, fields, semantic_projection
    from ..v2_contracts import DefinitionGraph, EntityRelation, GlossaryTerm, PredicateExpr
    from .access import logical_id

    proposal = Proposal.model_validate(state["proposal"])
    variant = proposal.variants[index]
    main = (proposal.fact.fact_id or "base") if proposal.fact else None
    population = None
    control = state.get("control") or {}
    controls = control.get("by_fact", {})
    tables = state["tables"]
    calendar = Calendar(zone=state["zone"])
    terms, paths, facts, edges, operands = {}, {}, {}, {}, {}
    axes, types = proposal.axes, proposal.types
    inputs = variant.inputs()
    layers = [r.model_copy(deep=True) for r in proposal.rule_layers + variant.rule_layers]
    ratio = bool(variant.right and not variant.formulas)
    percent = (ratio or bool(variant.formulas)) and proposal.unit == "%"
    labels = {"dimension": "维度", "date": "业务日", "identity": "业务键", "measure": "度量", "attribute": "属性"}
    private = {name.casefold() for t in tables.values() for name in (t["table"], *t["columns"])}
    exposure = {}

    def term(key, table, col, kind, value_kind, label=None):
        meta = table.get("labels", {}).get(col, {})
        name = (overrides or {}).get(key) or label or meta.get("display_name") or (labels[kind] + " #" + digest(key)[:6])
        item = GlossaryTerm(term_id=key, kind=kind, display_name=name, value_kind=value_kind,
                            codebook=meta.get("codebook", {}))
        previous = terms.setdefault(key, item)
        require((previous.kind, previous.value_kind) == (kind, value_kind),
                "term_type", "共同词条在各个事实中必须有一致的业务类型。")

    for edge in proposal.relations + variant.relations:
        dim = tables[edge.dimension_table]
        fid = edge.from_fact or main
        keys = [(k.fact_col, k.dim_col) for k in edge.join_keys]
        names = {b for _, b in keys} | set(edge.terms().values())
        names.update(c for c in (edge.valid_from_col, edge.valid_to_col, edge.known_at_col,
                                  edge.revision_col, edge.cancelled_col) if c)
        require(edge.terms() and names <= dim["columns"].keys(), "role_binding", "关联角色须提供已授权的维度词条。")
        exposed = {}
        for role, col in edge.terms().items():
            key = logical_id(role) if role.casefold() in private else role
            exposure[fid, role] = key
            exposed[key] = col
            domain = predicates.domain(dim["columns"][col], None)
            term(key, dim, col, "dimension", domain.kind, axes.get(role))
        eid = edge.edge_id or edge.role
        edges[eid] = EntityRelation(
            edge_id=eid, from_fact=fid, role=edge.role, to_source_id=dim["source_id"], to_table=dim["table"],
            snapshot_id=dim["snapshot_id"], join_keys=keys, exposed_terms=exposed,
            physical_types={c: dim["columns"][c] for c in names}, cardinality=edge.cardinality,
            temporal_mode=edge.temporal_mode, temporal_anchor=edge.temporal_anchor,
            unmatched_policy=edge.unmatched_policy, valid_from_col=edge.valid_from_col, valid_to_col=edge.valid_to_col,
            known_at_col=edge.known_at_col, revision_col=edge.revision_col, cancelled_col=edge.cancelled_col)

    raw_layers = proposal.rule_layers + variant.rule_layers
    for fid, fact in proposal.facts().items():
        table = tables[fact.table]
        schema = table["columns"]
        local = {k: v for k, v in inputs.items() if (v.fact_id or main) == fid}
        require(local, "unused_fact", "每个事实须绑定至少一个计算项。")
        measures = {v.field for v in local.values() if v.field}
        names = {fact.day, *fact.keys, *measures, *fields(variant.population), *(axes.keys() & schema.keys())}
        for op in local.values():
            names.update(fields(op.where))
        for raw, layer in zip(raw_layers, layers, strict=True):
            if layer.target_scope != "population" and layer.target_scope not in local:
                continue
            for attr in ("predicate", "applies_to"):
                src, dest = getattr(raw, attr), getattr(layer, attr)
                if src is None:
                    continue
                for atom, target in zip(src.leaves(), dest.leaves(), strict=True):
                    col = atom.term_id
                    key = exposure.get((fid, col))
                    if not key:
                        names.add(col)
                    require(target.term_id in (col, key or logical_id(col)),
                            "rule_binding", "共同规则词条在不同事实间含义不一致。")
                    target.term_id = key or logical_id(col)
        require(names <= schema.keys(), "rule_binding", "计算或限定字段未绑定到对应事实。")
        ids, domains = {}, {}
        for col in sorted(names):
            kind = ("date" if col == fact.day else "identity" if col in fact.keys else "dimension" if col in axes
                    else "measure" if col in measures else "attribute")
            key = ids[col] = logical_id(col)
            spec = domains[col] = predicates.domain(
                schema[col], kind if kind in ("date", "identity") else types.get(col), calendar=calendar,
                date_kind=fact.date_kind if col == fact.day else "business_date")
            term(key, table, col, kind, spec.kind, axes.get(col))
        if fid == main:
            population = compile_expression(variant.population, ids, domains)
        for slot, op in local.items():
            operands[slot] = dict(operand_id=slot, fact_id=fid, op=op.op, measure_term=ids.get(op.field),
                                  where=compile_expression(op.where, ids, domains), unit=(op.unit or "") if variant.formulas else "" if ratio else proposal.unit,
                                  label=("分子" if slot == "left" else "分母") if ratio else proposal.name)
        physical = names | {c for c in (fact.known_at_col, fact.revision_col, fact.cancelled_col) if c}
        physical.update(a for edge in edges.values() if edge.from_fact == fid for a, _ in edge.join_keys)
        require(physical <= schema.keys(), "fact_binding", "生命周期或关联字段不在授权范围。")
        paths[fid] = dict(fact_id=fid, table=table["table"], source_id=table["source_id"],
                          snapshot_id=table["snapshot_id"], day_column=fact.day, day_kind=fact.date_kind,
                          term_columns={v: k for k, v in ids.items()}, physical_types={c: schema[c] for c in physical},
                          known_at_column=fact.known_at_col, revision_column=fact.revision_col,
                          cancelled_column=fact.cancelled_col,
                          effective_view_proof=control.get("effective_view_proofs", {}).get(fid, ""))
        facts[fid] = dict(fact_id=fid, label="业务事实 " + str(len(facts) + 1), day_term=ids[fact.day],
                          grain_terms=[ids[k] for k in fact.keys], revision_mode=fact.revision_mode or "unique",
                          moved_day_policy=fact.moved_day_policy or "day_scoped", missing_group=fact.missing_group or "unknown")
        if trial:
            # A role need not be a common alignment axis. Force its lookup on its
            # own branch with a total predicate, retaining even null members.
            checks = [PredicateExpr(op="any", children=[
                PredicateExpr(op="leaf", leaf=dict(term_id=key, op=op)) for op in ("is_null", "present")])
                for (parent, _), key in exposure.items() if parent == fid]
            if checks:
                facts[fid]["population"] = checks[0] if len(checks) == 1 else PredicateExpr(op="all", children=checks)
    require(not overrides or overrides.keys() <= terms.keys(), "unknown_term", "请使用已选业务词条。")
    rosters, batches = [], []
    for fid, ctl in sorted(controls.items()):
        if ctl.get("batch"):
            batches.append(ctl["batch"])
        if r := ctl.get("roster"):
            table = tables[ctl["tag"]]
            # The draft runs the same independence checks as the signed trial.
            # The review packet still requires a separate human attestation on
            # each roster before this evidence can be registered or published.
            independent = (table["snapshot_id"] and table["source_id"] != paths[fid]["source_id"]
                           and table["snapshot_id"] != paths[fid]["snapshot_id"] and ctl.get("roster_digest"))
            if review or control.get("fact_controls"):
                independent = independent and control["fact_controls"][fid]["independent_attested"]
            rosters.append(dict(fact_id=fid, source_id=table["source_id"], snapshot_id=table["snapshot_id"],
                                table=table["table"], key_columns=r["keys"], day_column=r["day"],
                                day_kind=r.get("date_kind", "business_date"), content_digest=ctl["roster_digest"],
                                independent_attested=bool(independent)))
    formulas = {"result": dict(node_id="result", label="比率", op="divide", inputs=["left", "right"],
                               unit=proposal.unit)} if ratio else {}
    if variant.formulas:
        from .learn_inventory import checked_refs
        checked_refs(state, proposal.wire())
        for node in variant.formulas:
            entry = node.wire()
            if ref := node.metric_ref:
                entry["metric_ref"] = ref.model_dump(include={"object_id", "release_id", "version", "fingerprint"})
                name = state["published_metrics"][ref.metric_tag]["name"]
                terms.setdefault(ref.object_id, GlossaryTerm(term_id=ref.object_id, kind="measure",
                                                              display_name=name, value_kind="number", unit=ref.unit))
            formulas[node.node_id] = entry
    provenance = dict(evidence=review or {"control": control})
    if review and variant.formulas:
        provenance["published_metrics"] = state["published_metrics"]
    if review:
        tags = learn_registration.bound_tags(proposal, control)
        provenance.update(study=review["study"], revision=review["revision"], proposal=proposal.wire(),
                          sources={t: {k: tables[t][k] for k in ("source_id", "table", "snapshot_id")} for t in tags},
                          semantic_projection=semantic_projection(proposal, fact_controls=control["fact_controls"]).wire())
    allowed = ["C01", "C02", "C03", "C04", "C10", *(["C06", "C07"] if ratio else ["C05"])]
    if variant.formulas:
        allowed.extend(["C06", "C07"])
    if variant.formulas or sum(t.kind == "dimension" for t in terms.values()) >= 2:
        allowed.append("C08")
    return compile_authoring(DefinitionGraph(
        lifecycle="published" if review else "draft_explore", object_id=state["object"], owner=owner,
        name=proposal.name, unit=proposal.unit, display_format="percent" if percent else "number",
        space_id=state.get("space_id", "workspace"), glossary=dict(terms=terms), facts=facts, operands=operands,
        evaluation_scope=dict(population=population, calendar_zone=calendar.zone), rule_layers=layers,
        output=variant.output or ("result" if ratio else "left"), formulas=formulas,
        binding=dict(facts=paths, calendar=calendar, relations=edges, readers=list(readers),
                     uses=["explore", "workflow", "restate"], basis=(review or {}).get("basis", "")),
        policy=dict(allowed=allowed, compare="percentage_points" if percent else "difference",
                    ratio=("left", "right") if ratio else None, min_group_size=state.get("min_group_size", 1)),
        assurance=dict(minimum_publish_level=control.get("level", "L2"), enterprise_floor=control.get("floor", "L2"),
                       allow_empty_days=control.get("allow_empty_days", True), rosters=rosters, batch_controls=batches),
        provenance=provenance))
