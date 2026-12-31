"""Phase 2 seams on frozen V2 graphs, typed predicates and independent aggregate observations."""
from __future__ import annotations

from datetime import date, timedelta, timezone
from fractions import Fraction
from itertools import product

import pytest

from app.tally.contracts import AnalysisOptions, Period, Refusal, digest, number
from app.tally.tae.analysis import EDITION_V2, EDITION_V2_2, METHODS, analyze_v2, analyze_v2_2
from app.tally.tae.requirements import execution_endpoint, execution_parent
from app.tally.tae.version import DefaultBiTemporalRestater, restate_bitemporal
from app.tally.tse.executor_v2 import _filter
from app.tally.tse.request import predicate_v2
from app.tally.tse.rollup import align_v2, display_v2
from app.tally.tsm import predicates
from app.tally.tsm.glossary import GlossaryRenderer
from app.tally.tsm.identity import executable_identity, execution_coordinates
from app.tally.tsm.rules import DefaultRuleCompiler, compile_schedule, detect_conflicts, verify_schedule
from app.tally.v2_contracts import (
    AssuranceReceipt, BiTemporalEvidence, BiTemporalRestater, CompiledRuleSchedule, DefinitionGraph,
    DisplaySpec, ExecutionRequestV2, ExecutionResultV2, FactAssuranceProof, NumericPolicy,
    PredicateExpr, PredicateLeaf, ReleaseWrapperV2, RuleCompiler, RuleLayer, TemporalJoinProof,
)
from tests.test_tally_v2_phase2_contracts import JAN, T0, T1, _phase2_multirole_graph

MID = Period(start="2026-01-12", end="2026-01-18")
GROUPS = ["order_dept", "current_dept"]


def leaf(term, op, *values):
    return PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id=term, op=op, values=list(values)))


def rule(key, predicate, **options):
    return RuleLayer(layer_id=key, predicate=predicate, provenance_ref="private_document", **options)


def graph_for(*rules, numeric=None):
    return _phase2_multirole_graph(rule_layers=list(rules), numeric=numeric)


PAID = leaf("status", "eq", "PAID")
WEST = leaf("region", "eq", "WEST")
SETTLED = leaf("status", "eq", "SETTLED")


def test_compiler_protocol_empty_identity_and_operand_isolation():
    compiler = DefaultRuleCompiler()
    assert isinstance(compiler, RuleCompiler)
    graph = graph_for(rule("only_amt", PAID, target_scope="amt", effective=MID))
    s = compiler.compile_schedule(graph, JAN, fact_id="orders")
    assert s.day_term == "biz_day" and len(s.slices) == 1 and s.slices[0].period == JAN
    assert not s.slices[0].active_layer_ids and s.lowered_predicate is s.slices[0].effective_predicate is None
    assert verify_schedule(graph, CompiledRuleSchedule.model_validate(s.wire())) == s
    assert s == compile_schedule(graph_for(), JAN, fact_id="orders")
    operand = compile_schedule(graph, JAN, fact_id="orders", target_scope="amt")
    assert [x.active_layer_ids for x in operand.slices] == [[], ["only_amt"], []]
    assert operand.slices[1].period == MID and operand.mdd_proof_digest != s.mdd_proof_digest
    matches = predicate_v2(operand.lowered_predicate, graph.glossary)
    for day, passed in [("2025-12-31", False), ("2026-01-01", True), ("2026-01-12", False),
                        ("2026-01-17", False), ("2026-01-18", True), ("2026-02-01", False)]:
        assert matches(dict(biz_day=day, status=None)) is passed
    for scope, fid in (("missing", "orders"), ("amt", "missing")):
        with pytest.raises(Refusal):
            compile_schedule(graph, JAN, fact_id=fid, target_scope=scope)


@pytest.mark.parametrize("effect", ["include", "require", "exclude"])
def test_three_valued_overrides_against_independent_truth_table(effect):
    # Both guard and decision contain nested NOT. Negating a totalized leaf
    # before evaluating the original guard would silently admit NULLs.
    guard = PredicateExpr(op="not", children=[PredicateExpr(
        op="any", children=[leaf("region", "eq", "EAST"), leaf("amount", "lt", 1)])])
    decision = PredicateExpr(op="not", children=[PredicateExpr(
        op="all", children=[leaf("status", "ne", "SETTLED"), leaf("current_dept", "ne", "R")])])
    graph = graph_for(rule("parent", PAID, priority=999), rule(
        "child", decision, priority=-999, effect=effect, applies_to=guard, overrides=["parent"], effective=MID))
    assert detect_conflicts(graph) == []
    schedule = compile_schedule(graph, JAN, fact_id="orders")
    assert [s.active_layer_ids for s in schedule.slices] == [["parent"], ["child", "parent"], ["parent"]]
    assert not any(s.overridden_layer_ids for s in schedule.slices)
    context = {k: predicates.domain("DECIMAL" if k == "amount" else "DATE" if k == "biz_day" else "TEXT")
               for k in ("biz_day", "amount", "status", "current_dept", "region")}
    tree = predicates.condition_expr(schedule.lowered_predicate, context)
    for day, region, amount, status, dept in product(("2026-01-11", "2026-01-12", "2026-01-18"),
            ("EAST", "WEST", None), (0, 1, None), ("PAID", "SETTLED", None), ("R", "S", None)):
        row = dict(biz_day=day, region=region, amount=amount, status=status, current_dept=dept)
        applies = day == "2026-01-12" and region == "WEST" and amount == 1
        child_pass = (status == "SETTLED" or dept == "R") != (effect == "exclude")
        assert tree.truth(row) is (child_pass if applies else status == "PAID")


def test_fully_overridden_ancestors_and_semantic_proof_reverification():
    graph = graph_for(rule("a", PAID), rule("b", SETTLED, overrides=["a"]),
                      rule("c", WEST, overrides=["b"], effective=MID, effect="include"))
    schedule = compile_schedule(graph, JAN, fact_id="orders")
    assert schedule.slices[1].active_layer_ids == ["c"]
    assert schedule.slices[1].overridden_layer_ids == ["a", "b"]
    graph.rule_layers.reverse()
    graph.rule_layers[1].priority = 120
    assert verify_schedule(graph, schedule) == schedule
    for field, value in [("day_term", "other"), ("lowered_predicate", PAID), ("mdd_proof_digest", "0"*64)]:
        with pytest.raises(Refusal):
            verify_schedule(graph, schedule.model_copy(update={field: value}))
    for field, value in [("active_layer_ids", ["b"]), ("overridden_layer_ids", ["a"]),
                         ("effective_predicate", SETTLED), ("period", JAN)]:
        tampered = schedule.model_copy(deep=True)
        setattr(tampered.slices[1], field, value)
        with pytest.raises(Refusal):
            verify_schedule(graph, tampered)
    graph.rule_layers[0].effect = "exclude"
    with pytest.raises(Refusal):
        verify_schedule(graph, schedule)


def test_zero_data_conflict_on_the_only_distinguishing_null_and_mdd_equivalence():
    # x = A and NOT(x != A IS TRUE) differ only at NULL.
    graph = graph_for(rule("a", PAID, priority=900, effective=MID),
                      rule("b", leaf("status", "ne", "PAID"), effect="exclude", applies_to=WEST))
    conflict, = detect_conflicts(graph)
    assert conflict.proof_status == "counterexample_proved" and conflict.relation == "wider"
    assert conflict.typed_witness["status"] is None and conflict.typed_witness["region"] == "WEST"
    assert conflict.overlap_window == MID and "2026-01-12" <= conflict.typed_witness["biz_day"] < "2026-01-18"
    with pytest.raises(Refusal) as exc:
        compile_schedule(graph, JAN, fact_id="orders")
    assert exc.value.code == "rule_conflict" and exc.value.details["conflicts"] == [conflict.wire()]
    graph.rule_layers[0].applies_to = leaf("status", "present")
    assert not detect_conflicts(graph)
    compile_schedule(graph, JAN, fact_id="orders")


def test_mdd_proves_disjointness_by_time_guard_or_joint_domain_and_respects_effective_overrides():
    graph = graph_for(rule("a", PAID, applies_to=leaf("amount", "gt", 10)),
                      rule("b", SETTLED, applies_to=leaf("amount", "le", 10)),
                      rule("local", SETTLED, target_scope="amt"))
    assert not detect_conflicts(graph) and not detect_conflicts(graph, target_scope="amt")
    graph.rule_layers[0].applies_to = leaf("biz_day", "ge", "2026-01-18")
    graph.rule_layers[1].effective = MID
    assert not detect_conflicts(graph)
    graph.rule_layers[0].applies_to = WEST
    graph.rule_layers[1].applies_to = PAID
    conflict, = detect_conflicts(graph)
    assert conflict.typed_witness["region"] == "WEST" and conflict.typed_witness["status"] == "PAID"
    assert conflict.relation == "narrower"
    compile_schedule(graph, Period(start="2026-01-18", end="2026-01-30"), fact_id="orders")
    graph.rule_layers.append(rule("resolution", PAID, applies_to=WEST, overrides=["a", "b"]))
    assert not detect_conflicts(graph)
    graph.rule_layers[-1].effective = Period(start="2026-01-13", end="2026-01-18")
    assert detect_conflicts(graph)[0].typed_witness["biz_day"] == "2026-01-12"


def test_joint_numeric_partition_witness_is_replayable_and_respects_ingest_rounding():
    a = rule("a", PAID, applies_to=leaf("amount", "gt", "1/3"))
    b = rule("b", SETTLED, applies_to=leaf("amount", "lt", "2/5"))
    graph = graph_for(a, b)
    witness = detect_conflicts(graph)[0].typed_witness
    assert Fraction(1, 3) < number(witness["amount"]) < Fraction(2, 5)
    assert witness["status"] in {"PAID", "SETTLED"}
    assert not detect_conflicts(graph_for(a, b, numeric=NumericPolicy(mode="bounded_decimal", decimal_scale=1)))
    assert detect_conflicts(graph_for(a, b, numeric=NumericPolicy(mode="bounded_decimal", decimal_scale=2)))


@pytest.mark.parametrize("bound_to", ["fact", "edge"])
def test_aliases_share_one_mdd_variable_and_project_to_the_logical_witness(bound_to):
    graph = graph_for(rule("a", PAID), rule("b", leaf("region", "eq", "PAID")))
    cols = graph.binding.facts["orders"].term_columns
    if bound_to == "edge":
        del cols["status"], cols["region"]
        cols = graph.binding.relations["emp_at_order"].exposed_terms
    cols["region"] = cols["status"] = "status_cd"
    assert not detect_conflicts(graph)
    compile_schedule(graph, JAN, fact_id="orders")
    graph.rule_layers[1].predicate = WEST
    conflict, = detect_conflicts(graph)
    assert conflict.proof_status == "counterexample_proved"
    witness = conflict.typed_witness
    assert witness["status"] == witness["region"] in ("PAID", "WEST")
    graph.rule_layers[0].applies_to = WEST
    graph.rule_layers[1].applies_to = PAID
    assert not detect_conflicts(graph)  # no single value can satisfy both guards


def test_distinct_temporal_lookups_do_not_alias_even_on_the_same_source_table_and_column():
    graph = graph_for(rule("a", leaf("order_dept", "eq", "A")), rule("b", leaf("current_dept", "eq", "A")))
    graph.binding.relations["emp_at_as_of"].to_source_id = "erp_pg"
    conflict, = detect_conflicts(graph)
    assert conflict.proof_status == "counterexample_proved"
    assert conflict.typed_witness["order_dept"] != conflict.typed_witness["current_dept"]
    # Moving a role to the other edge changes the domain even for a valid single-layer plan.
    graph.rule_layers.pop()
    schedule = compile_schedule(graph, JAN, fact_id="orders")
    graph.binding.relations["emp_at_order"].exposed_terms["current_dept"] = "dept_code"
    del graph.binding.relations["emp_at_as_of"]
    with pytest.raises(Refusal) as error:
        verify_schedule(graph, schedule)
    assert error.value.code == "rule_schedule_mismatch"


def test_incompatible_aliases_fail_closed_without_an_impossible_witness():
    graph = graph_for(rule("a", PAID), rule("b", leaf("amount", "gt", 1)))
    graph.binding.facts["orders"].term_columns["amount"] = "status_cd"
    conflict, = detect_conflicts(graph)
    assert (conflict.proof_status, conflict.relation, conflict.typed_witness) == (
        "mdd_unknown_fail_closed", "unknown", {})
    with pytest.raises(Refusal) as error:
        compile_schedule(graph, JAN, fact_id="orders")
    assert error.value.code == "rule_conflict"


@pytest.mark.parametrize("active", [False, True])
def test_business_day_must_be_date_even_for_an_identity_schedule(active):
    graph = graph_for(rule("a", PAID)) if active else graph_for()
    graph.glossary.terms["biz_day"].value_kind = "text"
    with pytest.raises(Refusal) as error:
        compile_schedule(graph, JAN, fact_id="orders")
    assert error.value.code == "rule_scope"


def test_real_mdd_partition_budget_exhaustion_never_silently_allows():
    large = PredicateExpr(op="any", children=[
        leaf("region", "in", *(f"code{i}_{j}" for j in range(500))) for i in range(33)])
    graph = graph_for(rule("a", PAID, applies_to=large), rule("b", SETTLED))
    witness, = detect_conflicts(graph)
    assert (witness.proof_status, witness.relation, witness.typed_witness) == ("mdd_unknown_fail_closed", "unknown", None)
    with pytest.raises(Refusal) as exc:
        compile_schedule(graph, JAN, fact_id="orders")
    assert exc.value.code == "rule_conflict"


def test_64_simultaneous_guards_fit_the_frozen_tree_without_losing_provenance():
    graph = graph_for(*(rule(f"r{i}", PAID, applies_to=leaf("region", "eq", f"area{i}")) for i in range(64)))
    schedule = compile_schedule(graph, JAN, fact_id="orders")
    assert len(schedule.slices[0].active_layer_ids) == 64
    matches = predicate_v2(schedule.lowered_predicate, graph.glossary)
    for region in [None, "outside", "area0", "area63"]:
        for status in ["PAID", "SETTLED", None]:
            assert matches(dict(biz_day="2026-01-15", region=region, status=status)) is (
                region in (None, "outside") or status == "PAID")


def test_129_half_open_slices_roundtrip_and_overflow():
    def one(i):
        start = JAN.start + timedelta(days=2*i+1)
        return rule(f"day_{i}", PAID, effective=Period(start=start, end=start + timedelta(days=1)))

    graph = graph_for(*(one(i) for i in range(64)))
    period = Period(start=JAN.start, end=JAN.start + timedelta(days=132))
    schedule = compile_schedule(graph, period, fact_id="orders")
    assert len(schedule.slices) == 129 and CompiledRuleSchedule.model_validate(schedule.wire()) == schedule
    matches = predicate_v2(schedule.lowered_predicate, graph.glossary)
    for i in range(133):
        assert matches(dict(biz_day=(period.start + timedelta(days=i)).isoformat(), status=None)) == (
            i < period.days and (i % 2 == 0 or i > 127))
    graph.rule_layers.append(one(64))  # simulate an unvalidated mutable edit after graph construction
    with pytest.raises(Refusal) as exc:
        compile_schedule(graph, period, fact_id="orders")
    assert exc.value.code == "rule_schedule_overflow"


def _dated_layer(index, expr, **options):
    start = JAN.start + timedelta(days=2 * index + 1)
    return rule(f"r{index}", expr, effective=Period(start=start, end=start + timedelta(days=1)), **options)


def _size(expr):
    return 1 + sum(_size(child) for child in expr.children)


@pytest.mark.parametrize("scope", ["population", "amt"])
@pytest.mark.parametrize("count", [31, 39, 40, 64])
def test_distinct_one_day_decisions_keep_every_gap_and_null(scope, count):
    period = Period(start=JAN.start, end=JAN.start + timedelta(days=2 * count + 1))
    labels = [f"paid_{i}" for i in range(count)]
    graph = graph_for(*(_dated_layer(i, leaf("status", "eq", label), target_scope=scope)
                        for i, label in enumerate(labels)))
    schedule = compile_schedule(graph, period, fact_id="orders", target_scope=scope)
    assert len(schedule.slices) == 2 * count + 1
    assert verify_schedule(graph, CompiledRuleSchedule.model_validate(schedule.wire())) == schedule
    if count <= 39:
        assert schedule.lowered_mode == "single_predicate" and "lowered_mode" not in schedule.wire()
        assert _size(schedule.lowered_predicate) <= 128
        assert sum(a.term_id == "biz_day" and a.op == "eq" for a in schedule.lowered_predicate.leaves()) == count
        domains = {"biz_day": predicates.domain("DATE"), "status": predicates.domain("TEXT")}
        matches = predicates.condition_expr(schedule.lowered_predicate, domains).truth
    else:
        assert schedule.wire()["lowered_mode"] == "piecewise_slices" and schedule.lowered_predicate is None
        matches = _filter(None, schedule, graph.glossary)
        for field, value in (("effective_predicate", PAID), ("active_layer_ids", ["wrong"])):
            changed = schedule.model_copy(deep=True)
            setattr(changed.slices[1], field, value)
            with pytest.raises(Refusal, match="规则计划"):
                verify_schedule(graph, changed)
        with pytest.raises(Refusal, match="规则计划"):
            verify_schedule(graph, schedule.model_copy(update={"mdd_proof_digest": "a" * 64}))
    for offset, status in product([None, *range(-1, period.days + 1)], [None, "other", *labels]):
        day = (period.start + timedelta(days=offset)).isoformat() if offset is not None else None
        expected = offset is not None and 0 <= offset < period.days and (
            offset % 2 == 0 or status == labels[offset // 2])
        assert matches(dict(biz_day=day, status=status)) is expected
    if count == 64:
        graph.rule_layers.append(_dated_layer(64, PAID, target_scope=scope))
        with pytest.raises(Refusal) as exc:
            compile_schedule(graph, Period(start=period.start, end=period.end + timedelta(days=2)),
                             fact_id="orders", target_scope=scope)
        assert exc.value.code == "rule_schedule_overflow"


@pytest.mark.parametrize("effect", ["require", "exclude"])
def test_compaction_preserves_three_valued_comparisons_and_negation(effect):
    import operator

    tests = {"eq": operator.eq, "ne": operator.ne, "in": operator.eq, "not_in": operator.ne,
             "lt": operator.lt, "gt": operator.gt, "le": operator.le, "ge": operator.ge}
    layers, evaluations = [], []
    for i in range(39):
        op = tuple(tests)[i % len(tests)]
        expr = leaf("amount", op, i)
        negate = i % 3 == 1
        if negate:
            expr = PredicateExpr(op="not", children=[expr])
        if i < 2:
            expr = leaf("amount", "is_null" if i == 0 else "present")
        layers.append(_dated_layer(i, expr, effect=effect))
        evaluations.append((tests[op], negate))
    graph = graph_for(*layers)
    period = Period(start=JAN.start, end=JAN.start + timedelta(days=79))
    schedule = compile_schedule(graph, period, fact_id="orders")
    assert schedule.lowered_mode == "single_predicate" and _size(schedule.lowered_predicate) <= 128
    tree = predicates.condition_expr(schedule.lowered_predicate, {
        "biz_day": predicates.domain("DATE"), "amount": predicates.domain("DECIMAL")})
    for i, amount in product(range(39), [None, *range(-1, 41)]):
        compare, negate = evaluations[i]
        # NOT UNKNOWN stays UNKNOWN. Exclude rejects only a positive TRUE.
        positive = amount is not None and (compare(amount, i) != negate)
        if i < 2:
            positive = (amount is None) == (i == 0)
        day = layers[i].effective.start
        assert tree.truth(dict(biz_day=day.isoformat(), amount=amount)) is (positive != (effect == "exclude"))
        assert tree.truth(dict(biz_day=(day - timedelta(days=1)).isoformat(), amount=amount)) is True
        assert tree.truth(dict(biz_day=None, amount=amount)) is False


@pytest.mark.parametrize("slices", [1, 2])
def test_reject_forged_piecewise_mode_on_small_schedule(slices):
    effective = JAN if slices == 1 else Period(start=MID.start, end=JAN.end)
    graph = graph_for(rule("paid", PAID, effective=effective))
    schedule = compile_schedule(graph, JAN, fact_id="orders")
    assert len(schedule.slices) == slices and schedule.lowered_mode == "single_predicate"
    forged = schedule.model_copy(update={"lowered_predicate": None, "lowered_mode": "piecewise_slices"})
    with pytest.raises(Refusal) as error:
        verify_schedule(graph, forged)
    assert error.value.code == "rule_schedule_mismatch"


def test_identity_and_public_glossary_preserve_role_and_rule_semantics_only():
    graph = graph_for(rule("base", PAID, target_scope="amt"), rule("copy", PAID, target_scope="amt"),
                      rule("private_layer", SETTLED, effect="include", applies_to=WEST, effective=MID,
                           target_scope="amt", overrides=["base", "copy"]))
    graph.glossary.terms["status"].codebook = {"PAID": "已付", "SETTLED": "已结算"}
    graph.glossary.terms["region"].codebook = {"WEST": "西区"}
    role = graph.binding.relations["emp_at_order"]
    role.join_keys.append(("private_key", "private_dim"))
    role.role = "private_role"
    renderer = GlossaryRenderer()
    description, population = renderer.render_definition(graph)
    assert all(x in population for x in ("已结算", "西区", "金额", "仅第1项", "纳入", "2026-01-12", "覆盖层"))
    assert all(x in description for x in ("下单归属部门", "当前所属部门", "事实业务日", "知识截止时点所在业务日"))
    altered = graph.model_copy(deep=True)
    altered.binding.relations["emp_at_order"].snapshot_id = "private_snapshot"
    altered.binding.relations["emp_at_order"].join_keys.reverse()
    altered.binding.relations = dict(reversed(altered.binding.relations.items()))
    altered.rule_layers[2].overrides.reverse()
    altered.rule_layers[2].priority = 511
    altered.rule_layers.reverse()
    assert executable_identity(graph) == executable_identity(altered)
    assert renderer.render_definition(altered) == (description, population)
    altered.rule_layers[0].effect = "exclude"
    assert executable_identity(altered) != executable_identity(graph)
    assert "排除" in renderer.render_definition(altered)[1]
    altered.binding.relations["emp_at_order"].temporal_anchor = "period_end"
    diff = renderer.render_diff(graph, altered)
    assert all(x in diff for x in ("纳入", "排除", "期间最后一个业务日", "西区", "下单归属部门"))
    assert not any(x in description + population + diff for x in (
        "private_", "erp_pg", "public.", "emp_id", "dept_code", "status_cd", "SETTLED", "order_day", "known_at"))


@pytest.mark.parametrize(("owner", "field", "value"), [
    ("role", "temporal_anchor", "period_end"), ("role", "valid_time_kind", "timestamp"),
    ("role", "unmatched_policy", "reject"), ("fact", "moved_day_policy", "day_scoped"),
    ("layer", "effect", "exclude"), ("layer", "target_scope", "amt"), ("layer", "applies_to", WEST),
    ("layer", "predicate", SETTLED), ("layer", "effective", MID),
])
def test_each_executable_change_alone_changes_identity(owner, field, value):
    graph = graph_for(rule("base", PAID))
    identity = executable_identity(graph)
    obj = {"role": graph.binding.relations["emp_at_order"], "fact": graph.facts["orders"],
           "layer": graph.rule_layers[0]}[owner]
    setattr(obj, field, value)
    assert executable_identity(DefinitionGraph.model_validate(graph.wire())) != identity


def _release(graph, i):
    return ReleaseWrapperV2(release_id=f"sales_{i}", space_id=graph.space_id, version=i,
                            definition=graph, fingerprint=digest(["approved", i, graph.wire()]))


def _receipt(proofs):
    return AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 daily",
                            control_digest="sealed", fact_proofs=proofs)


def _proof(fid, pin, count):
    return FactAssuranceProof(fact_id=fid, source_pin=pin, raw_row_count=count, achieved_level="L2",
                              statement_digests=[digest(fid)], control_digest=digest([fid, pin, count]))


def _bitemporal(mode="symmetric", *, same_release=False, same_instant=False, daily=False, pp=False,
                unsupported=False, incompatible=False, forbidden=False, unit=None):
    old = graph_for(rule("paid", PAID))
    if daily:
        old.policy.unequal_months = "daily_rate"
    if unit:
        old.unit = old.operands["amt"].unit = old.glossary.terms["amount"].unit = unit
    if pp:
        old.policy.compare = "percentage_points"
        old.display_format = "percent"
        old.unit = old.operands["amt"].unit = old.glossary.terms["amount"].unit = "%"
    if unsupported:
        old.binding.relations["emp_at_as_of"].temporal_anchor = "period_end"
        old.binding.facts["orders"].known_at_column = None
    if forbidden:
        old.policy.allowed.remove("C10")
    new = old.model_copy(deep=True)
    new.rule_layers[0].predicate = SETTLED
    if incompatible:
        new.object_id = "other_metric"
    original = _release(DefinitionGraph.model_validate(old.wire()), 1)
    current = original if same_release else _release(DefinitionGraph.model_validate(new.wire()), 2)
    after = T0.astimezone(timezone(timedelta(hours=8))) if same_instant else T1
    cells = {}
    for key in ("00", "01", "10", "11"):
        if mode == "ordered_data_first" and key == "10" or mode == "ordered_rule_first" and key == "01":
            continue
        rel = original if key[0] == "0" else current
        instant = T0 if key[1] == "0" else after
        pin = "batch_1" if instant == T0 else "batch_2"
        data = int(instant != T0)
        rules = int(rel != original)
        amount = str(100 + 15 * data + 20 * rules + 5 * data * rules)
        query = ExecutionRequestV2(release_id=rel.release_id, purpose="restate", period=JAN,
                                   reference_period=JAN, as_of=instant, groups=GROUPS, scope_filters=WEST)
        # Independent evaluations can all be target-side. References are valid too.
        material = execution_coordinates(rel.definition, query, "reference" if key == "10" else "target")
        material.update(assurance="L2", release_fingerprint=rel.fingerprint, parent_support={"orders": 3},
                        source_pins={"dim_pg": "dim_snap_1", "erp_pg": pin}, actor_domain="ledger")
        material["as_of"] = instant.isoformat()
        cells["cell_" + key] = ExecutionResultV2(
            plan_id="tse_plan_" + key, parent_total=amount, parent_operands={"amt": amount},
            replay_material=material, assurance=_receipt({"orders": _proof("orders", pin, 5)}))
    return BiTemporalEvidence(original_release=original, current_release=current, period=JAN,
                              as_of_before=T0, as_of_after=after, mode=mode, **cells)


@pytest.mark.parametrize(("mode", "data", "rule_change"), [
    ("ordered_data_first", "15", "25"), ("ordered_rule_first", "20", "20"), ("symmetric", "35/2", "45/2")])
def test_bitemporal_exact_decomposition(mode, data, rule_change):
    evidence = _bitemporal(mode)
    original = evidence.wire()
    restater = DefaultBiTemporalRestater()
    assert isinstance(restater, BiTemporalRestater)
    result = restater.restate_bitemporal(evidence)
    assert evidence.wire() == original
    assert result.method == f"bitemporal.{mode}/1" and result.status == "verified"
    assert (result.original_reported, result.current_restated, result.total_delta) == ("100", "140", "40")
    assert (result.data_revision_delta, result.qualification_and_rule_delta) == (data, rule_change)
    assert result.unit == "CNY" and result.coordinates["00"]["release_fingerprint"] == evidence.original_release.fingerprint
    assert len(result.coordinates) == (4 if mode == "symmetric" else 3)
    assert restate_bitemporal(BiTemporalEvidence.model_validate(original)) == result


@pytest.mark.parametrize("daily,pp", list(product([False, True], repeat=2)))
def test_exact_units_normalize_once_and_only_scale_percentage_points(daily, pp):
    result = restate_bitemporal(_bitemporal(daily=daily, pp=pp))
    scale = Fraction(100 if pp else 1, JAN.days if daily else 1)
    assert result.unit == ("个百分点" if pp else "CNY") + ("/天" if daily else "")
    assert number(result.original_reported) == 100 * scale
    assert number(result.current_restated) == 140 * scale
    assert number(result.data_revision_delta) == Fraction(35, 2) * scale
    assert number(result.qualification_and_rule_delta) == Fraction(45, 2) * scale


@pytest.mark.parametrize("length", [39, 40])
def test_daily_rate_suffix_refuses_overlength_unit_without_raw_validation_error(length):
    with pytest.raises(Refusal) as error:
        restate_bitemporal(_bitemporal(daily=True, unit="元" * length))
    assert error.value.code == "invalid_unit"
    assert restate_bitemporal(_bitemporal(daily=True, unit="元" * 38)).unit == "元" * 38 + "/天"
    assert restate_bitemporal(_bitemporal(unit="元" * length)).unit == "元" * length


@pytest.mark.parametrize("mode", ["ordered_data_first", "ordered_rule_first", "symmetric"])
@pytest.mark.parametrize("same_release,same_instant", [(True, False), (False, True), (True, True)])
def test_pure_revision_or_qualification_accepts_equal_instants_across_time_zones(mode, same_release, same_instant):
    evidence = _bitemporal(mode, same_release=same_release, same_instant=same_instant)
    evidence.cell_00.replay_material["as_of"] = T0.astimezone(timezone(timedelta(hours=-3)))
    result = restate_bitemporal(evidence)
    assert result.data_revision_delta == ("0" if same_instant else "15")
    assert result.qualification_and_rule_delta == ("0" if same_release else "20")
    assert result.status == "verified"


@pytest.mark.parametrize("problem", ["incompatible", "unsupported", "L1", "no_value", "missing_cell"])
def test_inadequate_history_never_issues_deltas_or_hides_another_bad_seal(problem):
    evidence = _bitemporal(incompatible=problem == "incompatible", unsupported=problem == "unsupported")
    # The frozen input rejects these on initial parse. Mutations of an already
    # parsed object must also be handled when a crossed observation is unavailable.
    if problem == "L1":
        evidence.cell_01.assurance = AssuranceReceipt(achieved_level="L1", requested_level="L1", trust_label="L1")
    if problem == "missing_cell":
        evidence.cell_10 = None
    if problem == "no_value":
        evidence.cell_00.parent_total = None
    result = restate_bitemporal(evidence)
    assert result.status == "insufficient_evidence" and result.uncertain_items
    assert result.total_delta is result.data_revision_delta is result.qualification_and_rule_delta is None
    evidence.cell_11.replay_material["release_fingerprint"] = "wrong"
    with pytest.raises(Refusal):
        restate_bitemporal(evidence)


@pytest.mark.parametrize(("key", "bad"), [
    ("graph_fingerprint", "changed"), ("release_fingerprint", "changed"), ("release_id", "other"),
    ("period", MID.wire()), ("as_of", T0.isoformat()), ("side", "trial"), ("actor_domain", "other"),
    ("groups", GROUPS[::-1]), ("scope_filters", None), ("purpose", "explore"),
    ("source_pins", {"erp_pg": "batch_2", "dim_pg": "wrong"}),
])
def test_recheck_crossed_coordinates_even_for_an_optional_fourth_cell(key, bad):
    evidence = _bitemporal()
    evidence.mode = "ordered_rule_first"  # 01 is optional but was supplied
    evidence.cell_01.replay_material[key] = bad
    with pytest.raises(Refusal):
        restate_bitemporal(evidence)


def test_restatement_rejects_relative_unauthorized_pin_changes_and_inconsistent_observations():
    relative = _bitemporal()
    relative.original_release.definition.policy.compare = "relative"
    with pytest.raises(Refusal) as error:
        restate_bitemporal(relative)
    assert error.value.code == "version_quantity"
    with pytest.raises(Refusal) as error:
        restate_bitemporal(_bitemporal(forbidden=True))
    assert error.value.code == "not_approved"
    evidence = _bitemporal(same_instant=True)
    for cell in (evidence.cell_01, evidence.cell_11):
        cell.replay_material["source_pins"]["erp_pg"] = cell.assurance.fact_proofs["orders"].source_pin = "changed"
    with pytest.raises(Refusal) as error:
        restate_bitemporal(evidence)
    assert error.value.code == "different_scope"
    evidence = _bitemporal(same_release=True)
    evidence.cell_11.parent_total = evidence.cell_11.parent_operands["amt"] = "123"
    with pytest.raises(Refusal) as error:
        restate_bitemporal(evidence)
    assert error.value.code == "inconsistent_observation"
    evidence = _bitemporal()
    evidence.cell_10.parent_operands["amt"] = "999"
    with pytest.raises(Refusal) as error:
        restate_bitemporal(evidence)
    assert error.value.code == "endpoint_mismatch"


def test_same_executable_rule_cannot_claim_qualification_effect_from_priority_or_renaming():
    evidence = _bitemporal()
    current = evidence.current_release
    current.definition.rule_layers[0].predicate = PAID
    current.definition.rule_layers[0].priority = 70
    current.definition.name = "新的显示名称"
    current.fingerprint = digest(["renamed", current.definition.wire()])
    for cell in (evidence.cell_10, evidence.cell_11):
        cell.replay_material.update(graph_fingerprint=digest(current.definition.wire()),
                                    release_fingerprint=current.fingerprint)
    with pytest.raises(Refusal) as exc:
        restate_bitemporal(BiTemporalEvidence.model_validate(evidence.wire()))
    assert exc.value.code == "inconsistent_observation"
    current.definition.object_id = "other_metric"
    current.fingerprint = digest(["another", current.definition.wire()])
    for cell in (evidence.cell_10, evidence.cell_11):
        cell.replay_material.update(graph_fingerprint=digest(current.definition.wire()),
                                    release_fingerprint=current.fingerprint)
    assert restate_bitemporal(evidence).status == "insufficient_evidence"


def _multifact(shape):
    """Two-role fact branches with distinct sources. Plan occurs twice in the three-fact DAG."""
    graph = graph_for().wire()
    fields = ("actual", "plan", "capacity") if shape == "product" else ("actual", "plan")
    fact = graph["facts"].pop("orders")
    source = graph["binding"]["facts"].pop("orders")
    edges = graph["binding"]["relations"]
    graph["binding"]["relations"] = {}
    control = graph["assurance"]["batch_controls"].pop()
    operand = graph["operands"].pop("amt")
    for name in fields:
        sid = "source_" + name
        graph["facts"][name] = dict(fact, fact_id=name, missing_group="structural_zero")
        graph["binding"]["facts"][name] = dict(source, fact_id=name, source_id=sid)
        graph["assurance"]["batch_controls"].append(dict(control, fact_id=name, source_id=sid))
        for eid, edge in edges.items():
            key = f"{name}_{eid}"
            graph["binding"]["relations"][key] = dict(edge, edge_id=key, from_fact=name,
                                                       to_source_id="dim_pg", snapshot_id="dim_snap_1")
        graph["operands"][name] = dict(operand, fact_id=name, operand_id=name, label=name)
    graph["output"] = "result"
    if shape == "net":
        graph["formulas"]["result"] = dict(node_id="result", label="净额", op="subtract", inputs=list(fields))
    else:
        graph.update(display_format="percent", unit="%")
        graph["policy"].update(compare="percentage_points", ratio=["actual", fields[-1]])
        graph["formulas"]["result"] = dict(node_id="result", label="比率", op="divide", inputs=["actual", "plan"])
        if shape == "product":
            graph["formulas"] = {
                "fill": dict(node_id="fill", label="达成率", op="divide", inputs=["actual", "plan"]),
                "load": dict(node_id="load", label="计划利用率", op="divide", inputs=["plan", "capacity"]),
                "result": dict(node_id="result", label="利用率", op="multiply", inputs=["fill", "load"], unit="%"),
            }
    return DefinitionGraph.model_validate(graph)


def _aligned(shape="net", *, summary=True, sparse=False):
    graph = _multifact(shape)
    mask = DisplaySpec(filters=[dict(dimension="current_dept", members=["X"])], limit=1,
                       order_by="contribution_abs_desc", include_hidden_summary=summary)
    query = ExecutionRequestV2(release_id="release", groups=GROUPS, reference_period=JAN.previous(),
                               period=JAN, display=mask)

    def endpoint(side, rows):
        reduced, proofs, pins = {}, {}, {"dim_pg": "dim_snap_1"}
        for i, fid in enumerate(graph.facts):
            source = graph.binding.facts[fid].source_id
            pins[source] = "pin_" + fid
            groups = {key: (2, {fid: Fraction(values[i])}) for key, values in rows.items()
                      if not (sparse and fid == "plan" and key == ("A", "Y"))}
            count = 2 * len(groups)
            total = sum(part[fid] for _, part in groups.values())
            reduced[fid] = {None: (count, {fid: total}), **groups}
            proofs[fid] = _proof(fid, pins[source], count)
        total, operands, partition, support = align_v2(graph, reduced, query.groups,
                                                      {fid: proof.raw_row_count for fid, proof in proofs.items()})
        shown, hidden = display_v2(graph, partition, query.display)
        return ExecutionResultV2(
            plan_id="actual_plan_" + side, parent_operands=operands, parent_total=total,
            full_partitions=partition, displayed_rows=shown, hidden_net=hidden, assurance=_receipt(proofs),
            replay_material={**execution_coordinates(graph, query, side), "actor_domain": "ledger",
                             "release_fingerprint": digest(graph.wire()), "parent_support": support,
                             "source_pins": pins, "partition_digest": digest(partition)})

    reference = endpoint("reference", {("A", "X"): (40, 80, 100), ("A", "Y"): (60, 120, 150), ("C", "Z"): (20, 40, 50)})
    target = endpoint("target", {("A", "X"): (65, 100, 120), ("A", "Y"): (35, 100, 130), ("D", "Z"): (60, 40, 50)})
    return graph, query, target, reference


def test_grouped_c07_replays_phase_one_digest_and_registers_the_masked_view_separately():
    from tests.test_tally_v2_tsm_tae import flagship, pair, request

    graph = flagship()
    base, target = pair(graph)
    query = request(groups=["region"], display=DisplaySpec(filters=[dict(dimension="region", members=["EAST"])]))
    options = AnalysisOptions(operations=["C07"])
    assert METHODS["tae.graph/2.0.0"] is analyze_v2 and METHODS["tae.graph/2.2.0"] is analyze_v2_2
    old = METHODS[EDITION_V2](graph, query, target, base, options=options)
    assert old["edition"] == "tae.graph/2.0.0"
    original = old["views"]["C07"]
    assert not {"drilldown", "visible_net", "hidden_net", "hidden_count"} & original.keys()
    # Captured from the accepted 81dd2e89 code using this exact sealed pair.
    assert digest(original) == "4bb2b043ca34443414525c82686e953369100335b70257a24c45fdf9fefc4e98"
    assert digest(old) == "c458340bbd81bcf19d8bb818ec6344d0d06d3edf9b4b59dcdefe1d3c440faabc"
    new = METHODS[EDITION_V2_2](graph, query, target, base, options=options)
    assert new["edition"] == "tae.graph/2.2.0"
    view = new["views"]["C07"]
    assert view["id"] != original["id"] and view["rows"] == original["rows"]
    assert view["parents"] == view["drilldown"]["parents"] == original["parents"]
    assert [row["members"] for row in view["drilldown"]["rows"]] == [["EAST"]]
    assert (view["visible_net"], view["hidden_net"], view["hidden_count"]) == ("10", "10", 1)
    assert number(view["visible_net"]) + number(view["hidden_net"]) == number(view["total"]) == 20


@pytest.mark.parametrize(("shape", "operation", "delta"), [("net", "C05", "40"), ("share", "C06", "50/3")])
@pytest.mark.parametrize("summary", [True, False])
def test_multifact_two_role_pairing_keeps_hidden_exits_and_entries_and_independent_parents(shape, operation, delta, summary):
    graph, query, target, reference = _aligned(shape, summary=summary)
    before = (target.wire(), reference.wire())
    analysis = analyze_v2_2(graph, query, target, reference,
                            options=AnalysisOptions(operations=[operation, "C07"]))
    assert analysis["status"] == "complete" and analysis["comparison"]["value"] == delta
    views = analysis["views"]
    assert views[operation]["parents"] == views["C07"]["parents"]
    for view in views[operation], views["C07"]["drilldown"]:
        assert view["total"] == view["delta"] == delta and view["groups"] == GROUPS
        assert len(view["rows"]) == 1 and view["rows"][0]["members"] == ["A", "X"]
        assert view["visible_net"] == view["rows"][0]["net"]
        if summary:
            assert view["hidden_count"] == 3
            assert number(view["visible_net"]) + number(view["hidden_net"]) == number(delta)
        else:
            assert "hidden_net" not in str(analysis) and "hidden_count" not in str(analysis)
    assert views["C07"]["total"] == delta
    assert len(views["C07"]["rows"]) == 2
    assert (target.wire(), reference.wire()) == before


@pytest.mark.parametrize(("players", "method"), [("direct", "integral"), ("underlying", "shapley")])
def test_three_fact_c07_preserves_shared_input_and_cancelling_group_offsets(players, method):
    graph, query, target, reference = _aligned("product")
    # The execution display and its one-period summary are not evidence for the change.
    target.displayed_rows, target.hidden_net = [], {"value": "99999"}
    options = AnalysisOptions(operations=["C07"], players=players)
    analysis = analyze_v2_2(graph, query, target, reference, options=options)
    assert analysis["status"] == "complete"
    formula = analysis["views"]["C07"]
    assert formula["method"] == f"formula.{method}/1" and formula["total"] == "40/3"
    assert sum(number(row["net"]) for row in formula["rows"]) == Fraction(40, 3)
    assert number(formula["visible_net"]) + number(formula["hidden_net"]) == Fraction(40, 3)
    assert formula["hidden_count"] == 3 and len(formula["drilldown"]["rows"]) == 1
    assert formula["drilldown"]["parents"] == formula["parents"]
    if players == "underlying":
        assert {r["key"]: r["net"] for r in formula["rows"]} == {"actual": "40/3", "plan": "0", "capacity": "0"}
    else:
        assert {row["key"] for row in formula["rows"]} == {"load", "fill"}
    # Even re-sealing a modified hidden member cannot replace independent parent proof.
    target.full_partitions[-1]["operands"]["actual"] = "61"
    target.full_partitions[-1]["value"] = "61/50"
    target.replay_material["partition_digest"] = digest(target.full_partitions)
    bad = analyze_v2_2(graph, query, target, reference, options=options)
    assert "C07" in bad["missing"] and "C07" not in bad["views"]


def test_sparse_alignment_only_permits_approved_structural_zeros():
    graph, query, target, reference = _aligned(sparse=True)
    result = analyze_v2_2(graph, query, target, reference, options=AnalysisOptions(operations=["C05", "C07"]))
    assert result["status"] == "complete"
    assert result["views"]["C05"]["delta"] == "20"  # 160 - 140 minus 120 - 120
    assert result["views"]["C05"]["visible_net"] == "5" and result["views"]["C05"]["hidden_net"] == "15"
    graph.facts["plan"].missing_group = "unknown"
    for cell in (target, reference):
        cell.replay_material.update(release_fingerprint=digest(graph.wire()), graph_fingerprint=digest(graph.wire()))
    with pytest.raises(Refusal) as exc:
        analyze_v2_2(graph, query, target, reference, options=AnalysisOptions(operations=["C05", "C07"]))
    assert exc.value.code == "small_group"


@pytest.mark.parametrize("defect", ["missing_days", "missing_keys_count", "extra_keys_count", "duplicate_keys_count",
                                     "missing_proof", "wrong_fact", "under_level", "wrong_pin", "wrong_dimension_pin"])
def test_one_facts_receipt_never_hides_another_facts_defect(defect):
    graph, _, target, _ = _aligned()
    receipt = target.assurance
    other, proof = receipt.fact_proofs["actual"], receipt.fact_proofs["plan"]
    receipt.verified_empty_days = other.verified_empty_days = [JAN.start]
    if defect == "missing_days":
        proof.missing_days = [JAN.start]
    elif defect == "missing_proof":
        del receipt.fact_proofs["plan"]
    elif defect == "under_level":
        proof.achieved_level = "L1"
    elif defect == "wrong_fact":
        proof.fact_id = "actual"
    elif defect == "wrong_pin":
        proof.source_pin = "wrong"
    elif defect == "wrong_dimension_pin":
        target.replay_material["source_pins"]["dim_pg"] = "wrong"
    else:
        setattr(proof, defect, 1)
    with pytest.raises(Refusal):
        execution_parent(graph, target)


def test_compiler_revalidates_override_edges_and_isolates_approved_predicates():
    graph = graph_for(rule("a", PAID), rule("b", SETTLED, overrides=["a"], effect="include"))
    schedule = compile_schedule(graph, JAN, fact_id="orders")
    leaf_ref = next(atom for atom in schedule.lowered_predicate.leaves() if atom.op == "eq")
    leaf_ref.values[0] = "changed"
    assert graph.rule_layers[1].predicate.leaf.values == ["SETTLED"]
    with pytest.raises(Refusal):
        verify_schedule(graph, schedule)
    graph.rule_layers[0].overrides.append("b")
    with pytest.raises(Refusal) as exc:
        compile_schedule(graph, JAN, fact_id="orders")
    assert exc.value.code == "invalid_rule_graph"


def test_boolean_false_is_a_legal_typed_witness():
    graph = graph_for(rule("a", leaf("region", "present")), rule("b", leaf("region", "present")))
    graph.glossary.terms["region"].value_kind = "boolean"
    graph.rule_layers[0].predicate = leaf("region", "eq", True)
    witness, = detect_conflicts(graph)
    assert witness.typed_witness["region"] is False and witness.relation == "wider"


def test_proposal_binds_terms_used_only_by_rule_applicability():
    from tests.test_tally_v2_tsm_tae import flagship

    graph = flagship(rule_layers=[rule("threshold", leaf("order", "present"), applies_to=leaf("cost", "ge", 5))])
    assert graph.binding.facts["base"].term_columns["cost"] == "priv_cost"
    schedule = compile_schedule(graph, JAN, fact_id="base")
    assert "cost" in schedule.lowered_predicate.referenced_terms()


def test_entire_proof_map_cannot_be_erased_in_place():
    graph, _, target, _ = _aligned()
    target.assurance.fact_proofs.clear()
    with pytest.raises(Refusal) as exc:
        execution_parent(graph, target)
    assert exc.value.code == "membership_gap"


def test_crossed_cells_cannot_replace_an_executed_rules_explicit_dimension_snapshot():
    evidence = _bitemporal()
    new = evidence.current_release
    new.definition.binding.relations["emp_at_as_of"].snapshot_id = "dim_snap_2"
    new.fingerprint = digest(["approved", 2, new.definition.wire()])
    for cell in (evidence.cell_10, evidence.cell_11):
        cell.replay_material.update(graph_fingerprint=digest(new.definition.wire()), release_fingerprint=new.fingerprint)
    for cell in (evidence.cell_01, evidence.cell_11):
        cell.replay_material["source_pins"]["dim_pg"] = "dim_snap_2"
    with pytest.raises(Refusal) as exc:
        restate_bitemporal(BiTemporalEvidence.model_validate(evidence.wire()))
    assert exc.value.code == "different_scope"
    for cell in (evidence.cell_00, evidence.cell_10):
        cell.replay_material["source_pins"]["dim_pg"] = "dim_snap_2"
    with pytest.raises(Refusal) as exc:
        restate_bitemporal(evidence)
    assert exc.value.code == "different_scope"


def _changed_dimension(*, union=True):
    evidence = _bitemporal()
    current = evidence.current_release
    relation = current.definition.binding.relations["emp_at_as_of"]
    relation.to_source_id, relation.snapshot_id = "new_dim", "dim_snap_2"
    current.fingerprint = digest(["approved", 2, current.definition.wire()])
    for cell in (evidence.cell_10, evidence.cell_11):
        cell.replay_material.update(graph_fingerprint=digest(current.definition.wire()),
                                    release_fingerprint=current.fingerprint)
        pins = cell.replay_material["source_pins"]
        pins["new_dim"] = "dim_snap_2"
        if not union:
            del pins["dim_pg"]
        proof = cell.assurance.fact_proofs["orders"]
        proof.join_proofs = [TemporalJoinProof(
            fact_id="orders", edge_id=relation.edge_id, role=relation.role,
            temporal_mode=relation.temporal_mode, temporal_anchor=relation.temporal_anchor,
            cardinality=relation.cardinality, to_source_id=relation.to_source_id, to_table=relation.to_table,
            to_source_pin="dim_snap_2", as_of_applied=cell.replay_material["as_of"],
            input_fact_rows=5, joined_rows=5, statement_digests=[digest("join")], proof_digest=digest("verified"))]
    if union:
        # The frozen wire contract requires equal pin vectors within each UTC instant.
        for cell in (evidence.cell_00, evidence.cell_01):
            cell.replay_material["source_pins"]["new_dim"] = "dim_snap_2"
        return BiTemporalEvidence.model_validate(evidence.wire())
    return evidence


@pytest.mark.parametrize("union", [False, True])
def test_crossed_cells_allow_verified_union_or_per_rule_sources_and_never_borrow_pins(union):
    evidence = _changed_dimension(union=union)
    result = restate_bitemporal(evidence)
    assert result.status == "verified"
    assert result.coordinates["00"]["input"] == result.coordinates["10"]["input"]
    assert result.coordinates["01"]["input"] == result.coordinates["11"]["input"]
    for cell_key, sid in (("10", "new_dim"), ("01", "dim_pg")):
        bad = evidence.model_copy(deep=True)
        cell = getattr(bad, "cell_" + cell_key)
        del cell.replay_material["source_pins"][sid]
        with pytest.raises(Refusal) as error:
            restate_bitemporal(bad)
        assert error.value.code == "different_scope"
    # An otherwise valid per-fact proof cannot change the fact pin shared at the same UTC instant.
    evidence.cell_10.assurance.fact_proofs["orders"].source_pin = "new_batch"
    evidence.cell_10.replay_material["source_pins"]["erp_pg"] = "new_batch"
    with pytest.raises(Refusal) as error:
        restate_bitemporal(evidence)
    assert error.value.code == "different_scope"


def test_crossed_execution_parent_validates_both_source_domains_and_rejects_extraneous_pins():
    evidence = _changed_dimension()
    current, original = evidence.current_release, evidence.original_release
    cell = evidence.cell_10

    def parent():
        return execution_parent(current.definition, cell, release=current, inputs=original.definition)

    assert parent()["value"] == "120"
    with pytest.raises(Refusal):  # no crossed input to authorize the extra dimension
        execution_parent(current.definition, cell, release=current)
    pins = cell.replay_material["source_pins"]
    for sid, pin in (("other", "extra"), ("new_dim", "wrong"), ("dim_pg", "wrong")):
        saved = dict(pins)
        pins[sid] = pin
        with pytest.raises(Refusal) as error:
            parent()
        assert error.value.code == "different_scope"
        pins.clear()
        pins.update(saved)
    del pins["new_dim"]
    with pytest.raises(Refusal) as error:
        parent()
    assert error.value.code == "different_scope"


@pytest.mark.parametrize("field,value", [
    ("to_source_pin", "wrong"), ("to_source_id", "dim_pg"), ("to_snapshot_id", "wrong"),
    ("edge_id", "emp_at_order"), ("edge_id", "missing"), ("fact_id", "other"),
    ("as_of_applied", T1), ("role", "other_role"), ("temporal_anchor", "fact_day"),
])
def test_nested_temporal_join_proofs_are_bound_to_the_executed_fact_edge_and_pin(field, value):
    evidence = _changed_dimension()
    setattr(evidence.cell_10.assurance.fact_proofs["orders"].join_proofs[0], field, value)
    with pytest.raises(Refusal) as error:
        restate_bitemporal(evidence)
    assert error.value.code in ("different_scope", "incomplete")


@pytest.mark.parametrize("field", ["fact_proofs", "join_proofs"])
def test_replay_proof_copies_cannot_contradict_receipt_pins(field):
    evidence = _changed_dimension()
    cell = evidence.cell_10
    cell.replay_material["fact_proofs"] = cell.assurance.wire()["fact_proofs"]
    cell.replay_material["join_proofs"] = {"orders": cell.assurance.wire()["fact_proofs"]["orders"]["join_proofs"]}
    assert restate_bitemporal(BiTemporalEvidence.model_validate(evidence.wire())).status == "verified"
    copy = cell.replay_material[field]["orders"]
    joins = copy["join_proofs"] if field == "fact_proofs" else copy
    joins[0]["to_source_pin"] = "tampered"
    with pytest.raises(Refusal) as error:
        restate_bitemporal(evidence)
    assert error.value.code == "membership_gap"


def test_zero_parent_requires_the_same_facts_verified_empty_period():
    graph, _, target, _ = _aligned()
    receipt = target.assurance
    target.replay_material["parent_support"]["plan"] = 0
    target.parent_operands["plan"] = "0"
    target.parent_total = target.parent_operands["actual"]
    proof = receipt.fact_proofs["plan"]
    proof.raw_row_count = 0
    days = [JAN.start + timedelta(days=i) for i in range(JAN.days)]
    receipt.fact_proofs["actual"].verified_empty_days = receipt.verified_empty_days = days[:1]
    with pytest.raises(Refusal) as exc:
        execution_parent(graph, target)
    assert exc.value.code == "membership_gap"
    receipt.fact_proofs["actual"].verified_empty_days = []
    proof.verified_empty_days = days[:1]
    with pytest.raises(Refusal):
        execution_parent(graph, target)
    proof.verified_empty_days = days
    assert execution_parent(graph, target)["value"] == "160"
    receipt.fact_proofs.clear()
    with pytest.raises(Refusal):
        execution_parent(graph, target)


JAN_DAYS = [JAN.start + timedelta(days=i) for i in range(JAN.days)]


def _legacy_zero_cell():
    evidence = _bitemporal()
    cell = evidence.cell_10
    cell.parent_total = cell.parent_operands["amt"] = "0"
    cell.replay_material["parent_support"]["orders"] = 0
    cell.assurance.verified_empty_days = JAN_DAYS.copy()
    cell.assurance.fact_proofs.clear()
    loaded = BiTemporalEvidence.model_validate(evidence.wire())
    assert "fact_proofs" not in loaded.cell_10.assurance.model_fields_set
    return loaded


@pytest.mark.parametrize("bad_days", [
    [date(1970, 1, 1)], [JAN.start], [JAN.start] * JAN.days, JAN_DAYS[:-1] + [JAN.end],
    JAN_DAYS + [date(1970, 1, 1)],
])
def test_legacy_zero_c10_parent_needs_all_and_only_in_period_days(bad_days):
    evidence = _legacy_zero_cell()
    assert restate_bitemporal(evidence).status == "verified"
    evidence.cell_10.assurance.verified_empty_days = bad_days
    with pytest.raises(Refusal):
        restate_bitemporal(BiTemporalEvidence.model_validate(evidence.wire()))


def test_legacy_receipt_reconciles_raw_counts_with_empty_and_nonempty_support():
    evidence = _legacy_zero_cell()
    cell = evidence.cell_10
    cell.replay_material["raw_counts"] = {"orders": 0}
    assert restate_bitemporal(evidence).status == "verified"
    cell.replay_material["raw_counts"]["orders"] = 1
    with pytest.raises(Refusal) as error:
        restate_bitemporal(evidence)
    assert error.value.code == "membership_gap"
    cell.replay_material["parent_support"]["orders"] = 3
    cell.assurance.verified_empty_days = []
    with pytest.raises(Refusal) as error:
        restate_bitemporal(evidence)
    assert error.value.code == "membership_gap"


@pytest.mark.parametrize("problem", [
    "zero", "claimed_empty", "phase2", "rule_schedules", "fact_proofs_required", "proof_digest", "statement_digests",
])
def test_multifact_omitted_proofs_cannot_survive_a_wire_round_trip(problem):
    graph, _, target, _ = _aligned()
    target.assurance.fact_proofs.clear()
    if problem == "zero":
        target.replay_material["parent_support"]["plan"] = 0
        target.parent_operands["plan"] = "0"
        target.parent_total = target.parent_operands["actual"]
    elif problem == "claimed_empty":
        target.assurance.verified_empty_days = [JAN.start]
    else:
        target.replay_material[problem] = {} if problem == "rule_schedules" else True
    target = ExecutionResultV2.model_validate_json(target.model_dump_json())
    assert "fact_proofs" not in target.assurance.model_fields_set
    with pytest.raises(Refusal) as error:
        execution_parent(graph, target)
    assert error.value.code == "membership_gap"


@pytest.mark.parametrize("side", ["target", "reference"])
def test_deleting_only_positive_multifact_proofs_cannot_hide_a_wrong_pin(side):
    graph, query, target, reference = _aligned("share")
    options = AnalysisOptions(operations=["C06", "C07"])
    assert analyze_v2_2(graph, query, target, reference, options=options)["status"] == "complete"
    cells = {"target": target, "reference": reference}
    cell = cells[side]
    assert cell.replay_material["parent_support"] == {"actual": 6, "plan": 6}
    assert not cell.assurance.verified_empty_days
    cell.assurance.fact_proofs["plan"].source_pin = "wrong"
    with pytest.raises(Refusal) as error:
        analyze_v2_2(graph, query, **cells, options=options)
    assert error.value.code == "different_scope"
    wire = cell.wire()
    del wire["assurance"]["fact_proofs"]
    cells[side] = ExecutionResultV2.model_validate(wire)
    with pytest.raises(Refusal) as error:
        analyze_v2_2(graph, query, **cells, options=options)
    assert error.value.code == "membership_gap"


def _restatement_for(graph, target):
    release = _release(graph, 1)

    def cell(instant):
        result = target.model_copy(deep=True)
        result.replay_material.update(release_id=release.release_id, release_fingerprint=release.fingerprint,
                                      purpose="restate", as_of=instant.isoformat())
        return result

    return BiTemporalEvidence(original_release=release, current_release=release, period=JAN,
                              as_of_before=T0, as_of_after=T1, cell_00=cell(T0), cell_01=cell(T1), cell_11=cell(T1))


def test_positive_multifact_crossed_cell_cannot_omit_proofs_on_reload():
    graph, _, target, _ = _aligned("share")
    evidence = _restatement_for(graph, target)
    assert restate_bitemporal(evidence).status == "verified"
    wire = evidence.wire()
    del wire["cell_01"]["assurance"]["fact_proofs"]
    with pytest.raises(Refusal) as error:
        restate_bitemporal(BiTemporalEvidence.model_validate(wire))
    assert error.value.code == "membership_gap"


@pytest.mark.parametrize("problem", [
    "receipt_outside", "proof_outside", "unproven_day", "zero_raw_partial_period", "nonzero_raw_full_period",
    "wrong_raw_counts",
])
def test_receipt_and_fact_empty_days_must_agree_with_raw_counts_and_period(problem):
    graph, _, target, _ = _aligned()
    receipt = target.assurance
    proof = receipt.fact_proofs["plan"]
    if problem == "receipt_outside":
        receipt.verified_empty_days = [date(1970, 1, 1)]
    if problem == "proof_outside":
        proof.verified_empty_days = [JAN.end]
    if problem == "unproven_day":
        receipt.verified_empty_days = [JAN.start]
        proof.verified_empty_days = [JAN_DAYS[2]]
    if problem == "zero_raw_partial_period":
        proof.raw_row_count = target.replay_material["parent_support"]["plan"] = 0
        proof.verified_empty_days = JAN_DAYS[:-1]
        target.parent_operands["plan"] = "0"
        target.parent_total = target.parent_operands["actual"]
    if problem == "nonzero_raw_full_period":
        proof.verified_empty_days = JAN_DAYS
    if problem == "wrong_raw_counts":
        target.replay_material["raw_counts"] = {"plan": proof.raw_row_count + 1}
    with pytest.raises(Refusal) as error:
        execution_parent(graph, ExecutionResultV2.model_validate(target.wire()))
    assert error.value.code in ("incomplete", "membership_gap")


def _count_cell(kind, *, effective=None, groups=()):
    graph = graph_for()
    op = graph.operands["amt"]
    op.op = "distinct" if kind == "distinct" else "count"
    op.measure_term = "status" if kind in ("column", "distinct") else None
    op.unit = graph.unit = "件"
    if kind in ("population", "operand"):
        graph.rule_layers = [rule("some", PAID, effective=effective,
                                  target_scope="population" if kind == "population" else "amt")]
    if kind == "where":
        op.where = PAID
    graph = DefinitionGraph.model_validate(graph.wire())
    query = ExecutionRequestV2(release_id="release", period=JAN, groups=list(groups))
    cell = ExecutionResultV2(
        plan_id="count_plan", parent_operands={"amt": "1"}, parent_total="1",
        assurance=_receipt({"orders": _proof("orders", "batch", 5)}),
        replay_material={**execution_coordinates(graph, query, "target"), "actor_domain": "ledger",
                         "release_fingerprint": digest(graph.wire()), "parent_support": {"orders": 3},
                         "source_pins": {"dim_pg": "dim_snap_1", "erp_pg": "batch"}})
    return graph, cell


@pytest.mark.parametrize("kind", ["all", "population", "operand", "where", "column", "distinct"])
def test_only_unfiltered_count_star_must_equal_parent_support(kind):
    graph, cell = _count_cell(kind)
    if kind in ("all", "population"):
        with pytest.raises(Refusal) as error:
            execution_parent(graph, cell)
        assert error.value.code == "invalid_count"
    else:
        assert execution_parent(graph, cell)["value"] == "1"
    cell.parent_operands["amt"] = cell.parent_total = "3"
    assert execution_parent(graph, cell)["value"] == "3"
    cell.parent_operands["amt"] = cell.parent_total = "4"
    with pytest.raises(Refusal) as error:
        execution_parent(graph, cell)
    assert error.value.code == "invalid_count"


@pytest.mark.parametrize("window", [JAN.previous(), Period(start=JAN.end, end="2026-03-01")])
def test_inactive_operand_rule_cannot_relax_count_star_in_c10_or_a_partition(window):
    graph, cell = _count_cell("operand", effective=window, groups=["region"])
    schedule = compile_schedule(graph, JAN, fact_id="orders", target_scope="amt")
    assert schedule.lowered_predicate is None
    with pytest.raises(Refusal) as error:
        restate_bitemporal(_restatement_for(graph, cell))
    assert error.value.code == "invalid_count"
    # Correct the parent only. The independently verified group must also count all three rows.
    cell.parent_operands["amt"] = cell.parent_total = "3"
    cell.full_partitions = [dict(region="WEST", support={"orders": 3}, amt="1")]
    cell.replay_material["partition_digest"] = digest(cell.full_partitions)
    with pytest.raises(Refusal) as error:
        execution_endpoint(graph, cell, ["region"])
    assert error.value.code == "invalid_count"
    cell.full_partitions[0]["amt"] = "3"
    cell.replay_material["partition_digest"] = digest(cell.full_partitions)
    assert execution_endpoint(graph, cell, ["region"])["cells"][0]["value"] == "3"


@pytest.mark.parametrize("window", [Period(start="2025-12-31", end="2026-01-02"),
                                    Period(start="2026-01-31", end="2026-02-02")])
def test_one_day_operand_overlap_still_allows_a_filtered_parent_and_partition(window):
    graph, cell = _count_cell("operand", effective=window, groups=["region"])
    cell.full_partitions = [dict(region="WEST", support={"orders": 3}, amt="1")]
    cell.replay_material["partition_digest"] = digest(cell.full_partitions)
    result = execution_endpoint(graph, cell, ["region"])
    assert result["parent"]["value"] == result["cells"][0]["value"] == "1"
