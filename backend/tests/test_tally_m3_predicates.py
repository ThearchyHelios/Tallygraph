"""Synthetic paired observations for the two approved predicate contracts."""
from copy import deepcopy
from itertools import product
from types import SimpleNamespace

import pytest

from app.tally.contracts import Constraint, Period, Refusal, digest
from app.tally.tse import aggregate, facts, planning, qualified
from app.tally.tse.request import Request, member_scope, tree
from app.tally.tsm import graph, predicates as pred
from app.tally.tsm.binding import Definition, Predicate
from app.tally.tsm.knowledge import Test as Atom


DAY = "2025-05-01"
PERIOD = Period(start=DAY, end="2025-05-02")
AXES = ("region", "code", "tag")


def atom(field, op, *values):
    return dict(field=field, op=op, values=list(values))


def source(field, op, *values):
    return dict(column=field, op=op, values=list(values))


def manual(*tests, population=None, roles=None, allow_unknown=False, missing="reject", latest=False):
    dims = {k: dict(label=k, entity=k, role=k, allow_unknown=allow_unknown) for k in AXES}
    link = dict(source_id="s", table="items", key=["item"], date_column="day",
                fields={"left": "amount"}, roles=roles or {k: dict(column=k) for k in AXES},
                predicates=list(tests))
    if latest:
        link.update(revision="rev", cancelled="cancelled")
    return Definition.model_validate(dict(
        model=dict(object_id="total", owner="owner", name="Total", basis="example", population="rows",
                   dimensions=dims, output="left",
                   facts=dict(base=dict(label="Items", grain="item", population=population or {},
                                        revision="latest" if latest else "unique")),
                   measures=dict(left=dict(label="Total", fact="base", missing=missing))),
        binding=dict(basis="example", calendar=dict(zone="UTC"), implementations=[dict(kind="tables", facts=dict(base=link))])))


def learned(*, population=(), where=(), types=None, right=None, roster=True):
    keys = {"item": "TEXT", "day": "DATE"}
    fields = {**keys, "amount": "INTEGER", "rank": "INTEGER", "active": "BOOLEAN",
              **{k: "TEXT" for k in AXES}}
    tables = {t: dict(source_id="s", table=t, snapshot_id="v", columns=columns)
              for t, columns in (("items", fields), ("required", keys))}
    proposal = dict(name="Total", unit="", axes={k: k for k in AXES}, types=types or {},
                    fact=dict(table="items", day="day", keys=["item"]),
                    roster=dict(table="required", day="day", keys=["item"]) if roster else None,
                    variants=[dict(meaning="rows", quote="example", population=population,
                                   left=dict(op="sum", field="amount", where=where), right=right)])
    state = dict(tables=tables, proposal=proposal, object="total", zone="UTC")
    return graph.compile_rule(SimpleNamespace(state=state, id="example", revision=1), 0, "owner")


def records(*rows):
    base, expected = [], []
    for i, values in enumerate(rows):
        row = dict(item=str(i), day=DAY, amount=i+1, rank=i, active=True, code="01", region="N", tag="A")
        row.update(values)
        base.append(dict(index=i, query_id="q", row=row))
        expected.append(dict(index=len(rows)+i, query_id="q", row=dict(item=row["item"], day=row["day"])))
    return dict(base=base, expected=expected)


def bound(d, filters=(), logic=None):
    roles = {col: key for key, col in d.program.roles.items()} if isinstance(d, graph.Scoped) else {}
    constraints = [Constraint(dimension=roles.get(k, k), op=op, members=members) for k, op, members in filters]
    return planning.bind(d, Request(release_id="r", period=PERIOD, filters=constraints, logic=logic), "explore")


def materialize(d, raw, filters=(), groups=()):
    b = bound(d, filters)
    link = d.binding.implementations[0].facts["base"]
    return facts.materialize(d.model, "base", link, raw["base"], d.binding.calendar,
                             as_of=None, windows=b.windows, filters=b.request.filters, groups=list(groups))["target"]


def qualify(d, raw, filters=(), logic=None):
    b = bound(d, filters, logic)
    return qualified.qualify(d, raw, b.windows["target"], b.request.filters, tree(b.request))


def indices(rows):
    return sorted(row["coordinate"][1] for row in rows)


def paired(a, b, raw, expected, filters=(), *, learned_filters=None, logic=None):
    fixed = materialize(a, raw, filters)
    scoped, proof, states = qualify(b, raw, filters if learned_filters is None else learned_filters, logic)
    assert indices(fixed) == indices(scoped) == expected
    assert proof["participants"] == proof["qualified"]["left"] == len(expected)
    assert proof["expected"] == proof["observed"] == len(raw["base"])
    if expected:
        clock = bound(a).windows["target"]
        first = aggregate.aggregate(a.model, {"base": fixed}, clock, [])
        second = qualified.reduce(b, clock, scoped, proof, [])
        total = sum(raw["base"][i]["row"]["amount"] for i in expected)
        assert first["parent"]["value"] == second["parent"]["value"] == str(total)
    return states


@pytest.mark.parametrize("op,values,expected", [
    ("eq", [2], [2]), ("ne", [2], [0, 1, 3]), ("ge", [2], [2, 3]), ("gt", [2], [3]),
    ("le", [2], [0, 1, 2]), ("lt", [2], [0, 1]), ("in", [3, 1, 3], [1, 3]),
    ("not_in", [3, 1], [0, 2]), ("gt", [3], []),
])
def test_source_and_local_predicates_on_the_same_rows(op, values, expected):
    raw = records({}, {}, {}, {})
    a = manual(source("rank", op, *values))
    b = learned(where=[[atom("rank", op, *values)]])
    states = paired(a, b, raw, expected)
    assert [s["left"] for s in states.values()] == [i in expected for i in range(4)]


@pytest.mark.parametrize("op,expected", [("is_null", [0]), ("present", [1, 2, 3])])
def test_null_is_distinct_from_blank_and_zero(op, expected):
    raw = records({"tag": None}, {"tag": ""}, {"tag": " "}, {"tag": "0"})
    paired(manual(source("tag", op)), learned(where=[[atom("tag", op)]]), raw, expected)


def test_fixed_population_query_exclusions_and_negative_group_keep_the_same_coordinates():
    raw = records({}, {"region": "S"}, {"tag": "B"}, {"code": "1"}, {"tag": " A "}, {"rank": 20})
    a = manual(source("rank", "lt", 10), population={"region": ["N"]})
    b = learned(population=[[atom("region", "in", "N")]], where=[[atom("rank", "lt", 10)]])
    filters = [("code", "in", ["01"]), ("tag", "exclude", ["B"]), ("tag", "exclude", [" A "])]
    states = paired(a, b, raw, [0], filters, learned_filters=[
        filters[0], ("tag", "in", ["B"]), ("tag", "in", [" A "])],
        logic={"all": [0, {"not": {"any": [1, 2]}}]})
    assert states[DAY, "1"] == {"population": False, "scope": False}
    assert states[DAY, "2"] == {"population": True, "scope": False}
    assert states[DAY, "5"] == {"population": True, "scope": True, "left": False, "values": {}}
    assert facts.match(bound(a, filters).request.filters, {"code": "01", "tag": "A"})
    assert not facts.match(bound(a, filters).request.filters, {"code": "1", "tag": "A"})


@pytest.mark.parametrize("x,y", list(product([False, True, None], repeat=2)))
def test_not_any_and_not_all_with_unknowns(x, y):
    values = {True: "Y", False: "N", None: None}
    raw = records({"tag": values[x], "region": values[y]})
    row = raw["base"][0]["row"]
    leaves = [atom(k, "eq", "Y") for k in ("tag", "region")]
    # Fixed bindings can express NOT (x OR y) by two complete restrictions.
    # Their WHERE boundary must discard UNKNOWN, even after a negation.
    a = manual(source("tag", "ne", "Y"), source("region", "not_in", "Y", "Z"))
    assert indices(materialize(a, raw)) == ([0] if x is False and y is False else [])
    for op, decisive in (("any", True), ("all", False)):
        expected = (not decisive if decisive in (x, y) else None if None in (x, y) else decisive)
        expr = pred.normalize({"not": {op: leaves}})
        b = learned(where=expr)
        typed = b.program.rule.left.where
        assert pred.condition(typed, b.program.domains).truth(row) is expected
        if expected is None:
            with pytest.raises(Refusal) as error:
                qualify(b, raw)
            assert error.value.code == "unknown_membership"
        else:
            assert indices(qualify(b, raw)[0]) == ([0] if expected else [])
            assert qualified.matches(typed, row, b.program.domains) is expected


@pytest.mark.parametrize("op", ["eq", "ne", "lt", "le", "gt", "ge", "in", "not_in"])
def test_ordinary_comparisons_of_null_have_no_true_or_false_complement(op):
    p = Predicate(**source("rank", op, 1))
    condition = pred.source_condition(p)
    assert condition.truth({"rank": None}) is None
    assert not facts.accepts(None, p)
    assert qualified.test(Atom(**atom("rank", op, 1)), None, pred.domain("INTEGER")) is None
    assert not materialize(manual(p), records({"rank": None}))
    with pytest.raises(Refusal) as error:
        qualify(learned(population=[[atom("rank", op, 1)]]), records({"rank": None}))
    assert error.value.code == "unknown_membership"


def test_unknown_scope_requires_a_decisive_operand_and_a_confirmed_member():
    raw = records({"tag": None}, {"tag": "B", "region": "S"}, {"tag": "A"})
    filters = [("tag", "in", ["B"]), ("region", "in", ["N"])]
    b = learned()
    with pytest.raises(Refusal) as err:
        qualify(b, raw, filters, logic={"not": {"all": [0, 1]}})
    assert err.value.code == "unknown_scope"
    assert indices(qualify(b, raw, filters, logic={"any": [0, 1]})[0]) == [0, 1, 2]
    with pytest.raises(Refusal) as err:
        qualify(b, raw, [("tag", "exclude", ["unseen"])])
    assert err.value.code == "member_unconfirmed"
    with pytest.raises(Refusal) as err:
        materialize(manual(), raw, filters)
    assert err.value.code == "unknown_member"
    a = manual(allow_unknown=True)
    rows = materialize(a, raw, [("tag", "in", ["__unknown__"])], ["tag"])
    assert indices(rows) == [0] and rows[0]["members"]["tag"] == "__unknown__"


def test_authorization_and_occurrence_constraints_are_retained():
    filters = [("code", "in", ["01"]), ("code", "exclude", ["02"])]
    with pytest.raises(Refusal) as err:
        bound(manual(), filters, {"not": {"all": [0, 1]}})
    assert err.value.code == "unsupported_logic"
    with pytest.raises(Refusal) as err:
        bound(learned(), filters, {"all": [0, 0]})
    assert err.value.code == "logic_coverage"
    with pytest.raises(Refusal) as err:
        bound(manual(), [("code", "in", ["01"]), ("code", "exclude", ["01"])])
    assert err.value.code == "empty_scope"
    for d in (manual(), learned()):
        with pytest.raises(Refusal) as err:
            planning.bind(d, Request(release_id="r", period=PERIOD), "monitor")
        assert err.value.code == "use_denied"


def test_legacy_mixed_list_and_conjunction_are_lazy_and_ordered():
    raw = records({"code": "other"}, {"code": "01"}, {"code": None}, {"code": "2"})
    assert indices(materialize(manual(source("code", "in", "other", 1)), raw)) == [0, 1]
    assert indices(materialize(manual(source("code", "not_in", "other", 1)), raw)) == [3]
    with pytest.raises(Refusal) as err:
        materialize(manual(source("code", "in", 1, "other")), raw)
    assert err.value.code == "not_numeric"
    rejected = records({"tag": None, "code": "other"})
    assert not materialize(manual(source("tag", "ne", "X"), source("code", "eq", 1)), rejected)
    with pytest.raises(Refusal) as err:
        learned(where=[[atom("code", "in", "other", 1)]])
    assert err.value.code == "text_type"


def test_literal_directed_order_never_leaks_into_scoped_domains_or_opaque_member_ids():
    raw = records({"code": "10"}, {"code": "2"}, {"code": "02"})
    assert indices(materialize(manual(source("code", "lt", "2")), raw)) == [0, 2]
    with pytest.raises(Refusal) as err:
        learned(where=[[atom("code", "lt", "2")]])
    assert err.value.code == "unordered_type"
    paired(manual(source("code", "le", 2)), learned(types={"code": "number"},
           where=[[atom("code", "le", 2)]]), raw, [1, 2])
    only_two = [("code", "in", ["2"])]
    paired(manual(), learned(types={"code": "code"}), raw, [1], only_two)
    assert indices(qualify(learned(types={"code": "number"}), raw, only_two)[0]) == [1, 2]
    paired(manual(source("active", "eq", True)), learned(where=[[atom("active", "eq", True)]]),
           records({"active": False}, {}), [1])
    assert facts.accepts("1", Predicate(**source("active", "eq", True)))
    with pytest.raises(Refusal) as err:
        qualify(learned(where=[[atom("active", "eq", True)]]), records({"active": "1"}))
    assert err.value.code == "physical_type"


def test_scope_cannot_hide_coverage_failures_or_revive_a_replaced_source_row():
    filters = [("region", "in", ["N"])]
    raw = records({"region": "S"}, {})
    raw["expected"].pop(0)
    with pytest.raises(Refusal) as err:
        qualify(learned(), raw, filters)
    assert err.value.code == "population_gap"
    history = records(
        dict(item="1", rank=1, rev=0, cancelled=0), dict(item="1", rank=0, rev=1, cancelled=0),
        dict(item="2", rank=1, rev=0, cancelled=0), dict(item="2", rank=1, rev=1, cancelled=1),
        dict(item="3", rank=1, rev=0, cancelled=0))
    a = manual(source("rank", "gt", 0), latest=True)
    assert indices(materialize(a, history, filters)) == [4]
    history["base"][0]["row"]["rev"] = 1
    with pytest.raises(Refusal) as err:
        materialize(a, history, filters)
    assert err.value.code == "revision_conflict"


def test_manual_population_uses_mapped_ids_including_parent_and_validity():
    roles = {"code": dict(column="code", parent_column="region", mapping=[
        dict(source_value="01", parent="N", member_id="group-1", label="North", valid=PERIOD.wire()),
        dict(source_value="01", parent="S", member_id="group-2", label="South"),
        dict(source_value="01", parent="N", member_id="expired", label="Past", valid=PERIOD.previous().wire())])}
    a = manual(population={"code": ["group-1"]}, roles=roles)
    raw = records({}, {"region": "S"})
    rows = materialize(a, raw, [("code", "exclude", ["group-2"])], ["code"])
    assert indices(rows) == [0] and rows[0]["labels"]["code"] == "North"
    assert not materialize(a, raw, [("code", "in", ["01"])])
    with pytest.raises(Refusal) as err:
        qualify(learned(), raw, [("code", "in", ["group-1"])])
    assert err.value.code == "member_unconfirmed"


@pytest.mark.parametrize("missing", ["reject", "zero", "skip"])
def test_missing_input_policy_is_separate_from_predicate_nulls(missing):
    raw = records({"amount": None}, {})
    a = manual(missing=missing)
    rows = materialize(a, raw)
    if missing == "reject":
        with pytest.raises(Refusal) as err:
            aggregate.cell(a.model, {"base": rows}, parent=True)
        assert err.value.code == "null_value"
    else:
        state = aggregate.cell(a.model, {"base": rows}, parent=True)["states"]["left"]
        assert state["value"] == "2" and state["skipped"] == int(missing == "skip")
    with pytest.raises(Refusal) as err:
        qualify(learned(), raw)
    assert err.value.code == "null_value"
    paired(manual(source("amount", "present")), learned(where=[[atom("amount", "present")]]), raw, [1])


def test_both_paths_call_the_same_comparator_tree_and_membership(monkeypatch):
    original_compare, original_tree, original_classify = pred.compare, pred.evaluate, pred.Membership.classify
    visited = []

    def compare(term, raw, spec):
        visited.append(("leaf", term.field))
        return original_compare(term, raw, spec)

    def evaluate(root, leaf):
        visited.append(("logic", root))
        return original_tree(root, leaf)

    def classify(rule, row):
        visited.append(("membership", None))
        return original_classify(rule, row)

    monkeypatch.setattr(pred, "compare", compare)
    monkeypatch.setattr(pred, "evaluate", evaluate)
    monkeypatch.setattr(pred.Membership, "classify", classify)
    a = manual(source("rank", "ge", 0), population={"region": ["N"]})
    b = learned(population=[[atom("region", "in", "N")]], where=[[atom("rank", "ge", 0)]])
    for run, d in ((materialize, a), (qualify, b)):
        visited.clear()
        run(d, records({}), [("code", "in", ["01"])])
        assert sorted(name for event, name in visited if event == "leaf") == ["code", "rank", "region"]
        assert visited.count(("logic", 0)) == 3 and visited.count(("membership", None)) == 1


def test_conditional_inputs_and_membership_recompute_on_replay():
    b = learned(where=[[atom("rank", "ge", 1)]], right=dict(op="count", where=[[atom("tag", "present")]]))
    raw = records({"amount": None}, {"tag": None}, {"amount": 4})
    request = bound(b, [("code", "exclude", ["01"])], {"not": 0})
    endpoints, materials, issue = qualified.compute(request, [], raw)
    assert issue is None
    point, retained = endpoints["target"], materials["target"]
    assert point["parent"]["value"] == "3"
    assert [entry[1]["values"] for entry in retained["eligibility"]] == [
        {"right": "1"}, {"left": "2"}, {"left": "4", "right": "1"}]
    receipts = {"q": dict(source_id="s", snapshot="v", truncated=False, row_count=6)}
    restored = graph.decode(b.wire())
    assert qualified.replay(restored, request.request, retained, point["window"], receipts) == point
    changed = deepcopy(retained)
    changed["eligibility"][0][1]["left"] = True
    with pytest.raises(Refusal) as err:
        qualified.replay(restored, request.request, changed, point["window"], receipts)
    assert err.value.code == "eligibility_drift"
    revised = learned(where=[[atom("rank", "gt", 1)]], right=dict(op="count", where=[[atom("tag", "present")]]))
    with pytest.raises(Refusal) as err:
        qualified.replay(revised, request.request, retained, point["window"], receipts)
    assert err.value.code == "eligibility_drift"
    direct = manual(source("rank", "ge", 1))
    assert materialize(graph.decode(direct.wire()), raw) == materialize(direct, raw)


def test_uncontrolled_observation_uses_identical_conditions_without_implying_completeness():
    b = learned(where=[[atom("active", "eq", True)]], roster=False)
    raw = records({"active": False}, {})
    clock = bound(b).windows["target"]
    point, proof, states = qualified.observe(b, {"base": raw["base"]}, clock)
    assert point["value"] == "2" and not proof["complete"] and proof["expected"] is None
    assert states[DAY, "0"]["left"] is False and states[DAY, "1"]["left"] is True
    with pytest.raises(Refusal) as err:
        qualify(b, raw)
    assert err.value.code == "no_control"


@pytest.mark.parametrize("stage", ["predicate", "scope"])
def test_omitted_column_is_not_a_null_observation(stage):
    raw = records({})
    del raw["base"][0]["row"]["tag"]
    if stage == "predicate":
        a, b, filters = manual(source("tag", "is_null")), learned(where=[[atom("tag", "is_null")]]), []
    else:
        a, b, filters = manual(), learned(), [("tag", "in", ["A"])]
    with pytest.raises(Refusal) as err:
        qualify(b, raw, filters)
    assert err.value.code == "missing_field"
    with pytest.raises(Refusal) as err:
        materialize(a, raw, filters)
    assert err.value.code == "missing_field"
    if stage == "scope":
        with pytest.raises(Refusal) as err:
            materialize(manual(allow_unknown=True), raw, filters)
        assert err.value.code == "missing_field"
    request = bound(b, filters)
    del b.program.domains["tag"]
    with pytest.raises(Refusal) as err:
        qualified.qualify(b, records({}), request.windows["target"], request.request.filters)
    assert err.value.code == "untyped_release"
    if stage == "scope":
        with pytest.raises(Refusal) as err:
            bound(b, filters)
        assert err.value.code == "untyped_release"


def test_constants_are_bound_per_occurrence_for_this_execution_only(monkeypatch):
    raw = records(*({"code": str(i % 3)} for i in range(30)))
    a, b = manual(), learned()
    parsed = []
    original = pred.literals

    def count(atom, spec):
        parsed.append((atom.field, tuple(atom.values)))
        return original(atom, spec)

    monkeypatch.setattr(pred, "literals", count)
    for d in (a, b):
        for excluded, expected in [("0", [1, 2]), ("2", [0, 1])]:
            filters = [("code", "in", ["0", "1", "2"]), ("code", "exclude", [excluded])]
            request = bound(d, filters)
            parsed.clear()
            if d is a:
                rows = materialize(d, raw, filters)
            else:
                rows, _, _ = qualified.qualify(d, raw, request.windows["target"], request.request.filters)
            assert indices(rows) == [i for i in range(30) if i % 3 in expected]
            assert parsed == [("code", ("0", "1", "2")), ("code", (excluded,))]


def test_exact_numeric_decisions_are_not_binary_float_or_opaque_text_comparisons():
    raw = records({"code": "9007199254740992.000000000000000001"}, {"code": "9007199254740992"})
    n = 9007199254740992
    a = manual(source("code", "gt", n))
    b = learned(types={"code": "number"}, where=[[atom("code", "gt", n)]])
    paired(a, b, raw, [0])
    for run, d in ((materialize, a), (qualify, b)):
        with pytest.raises(Refusal) as err:
            run(d, records({"code": 0.5}))
        assert err.value.code == "binary_precision"
    assert facts.match([Constraint(dimension="axis.a-1", members=[" 01 "])], {"axis.a-1": " 01 "})
    assert not facts.match([Constraint(dimension="axis.a-1", members=["01"])], {"axis.a-1": " 01 "})


def test_scoped_identity_retains_the_approved_slots_polarity_and_occurrence_groups():
    b = learned(types={"code": "number"})
    filters = [("code", "in", ["1", "01", "2"]), ("tag", "exclude", [" A "]), ("code", "in", ["2"])]
    logic = {"not": {"any": [1, {"all": [0, 2]}]}}
    q = bound(b, filters, logic).request
    slots = b.program.slots
    first = digest([slots["code"], "number", "in", ["1", "2"]])
    second = digest([slots["tag"], "text", "not_in", [" A "]])
    third = digest([slots["code"], "number", "in", ["2"]])
    group = digest(["all", sorted([first, third])])
    expected = digest(["not", digest(["any", sorted([second, group])])])
    assert member_scope(q, b.program) == expected
    assert member_scope(Request.model_validate(q.wire()), graph.decode(b.wire()).program) == expected
    assert member_scope(bound(b, filters, logic["not"]).request, b.program) != expected
    assert member_scope(bound(b).request, b.program) is None


@pytest.mark.parametrize("tag,active,expected", [(None, False, False), (None, True, True),
                                                ("X", False, False), ("Y", False, True)])
def test_v2_negation_preserves_unknown_until_outer_disjunction(tag, active, expected):
    from app.tally.tse.request import predicate_v2
    from app.tally.v2_contracts import BusinessGlossary, PredicateExpr

    glossary = BusinessGlossary(terms={k: dict(term_id=k, display_name=k, kind="attribute", value_kind=kind)
                                       for k, kind in (("tag", "text"), ("active", "boolean"))})
    expr = PredicateExpr(op="any", children=[
        dict(op="not", children=[dict(op="leaf", leaf=dict(term_id="tag", op="in", values=["X"]))]),
        dict(op="leaf", leaf=dict(term_id="active", op="eq", values=[True])),
    ])
    assert predicate_v2(expr, glossary)({"tag": tag, "active": active}) is expected
