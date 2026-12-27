"""Independent, local fixtures for the source audit and the regular Host binding."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.tally.contracts import Period
from app.tally.host import agent, learn_evidence as evidence, learn_obligations as obligations
from app.tally.host import learn_verification as checks, learning, trials
from app.tally.host.learn_knowledge import NONBINDING
from app.tally.host.learn_review import anchors
from app.tally.host.learn_sources import Sources, prose, ref
from app.tally.tsm.graph import compile_rule


@pytest.fixture(params=["exhibits", "inspections"])
def scenario(request):
    if request.param == "exhibits":
        title, fact, register = "展品出借", "J4", "K6"
        fields = ("loan_date", "item_no", "gallery", "plan_date", "accession", "room")
        cross = False
    else:
        title, fact, register = "机房巡检", "Q5", "P7"
        fields = ("check_day", "visit_no", "team", "rota_day", "task_no", "crew")
        cross = True
    d, k, g, rd, rk, rg = fields
    tables = {
        fact: dict(table="events", source_id="first", snapshot_id="pin-1",
                   columns={d: "DATE", k: "TEXT", g: "TEXT", k+"_ref": "TEXT"}),
        register: dict(table="schedule", source_id="second" if cross else "first",
                       snapshot_id="pin-2" if cross else "pin-1",
                       columns={rd: "DATE", rk: "TEXT", rg: "TEXT", "alt_group": "TEXT"}),
    }
    sentence = title + "计数"
    draft = dict(name=title, unit="", axes={g: "归属"},
                 fact=dict(table=fact, day=d, keys=[k]),
                 roster=dict(table=register, day=rd, keys=[rk]),
                 variants=[dict(meaning=sentence, quote=sentence, left=dict(op="count"))])

    def build(*, sources=None, grain=None, mapping=None, extra=""):
        text = (sources or f"本次 {fact} 是实际明细。{register} 是独立应报清单。")
        text += grain or f"业务日 {d}。业务键 {k}。按 {g} 分组。"
        text += mapping or f"{fact} {d} 对应 {register} {rd}。{fact} {k} 对应 {register} {rk}。"
        text += extra + sentence + "。"
        prop = learning.validate_proposal(draft, tables, text)["proposal"]
        return Sources(dict(materials=text, tables=deepcopy(tables))), prop
    return build, fact, register, fields


def cite(book, slot, text, table, field=None):
    lo = book.text.index(text)
    claim = dict(kind="identity" if field else "source", slot=slot, table=table,
                 ref=ref(book.text, lo, lo + len(text)))
    if field:
        claim["field"] = field
    return claim


def bind(book, prop):
    needs = list(anchors(book))
    gap, proof = evidence.source_binding(book, prop, lambda p: not NONBINDING.search(prose(p.body)), needs=needs)
    assert not gap and not proof["pending"], (gap, [(n.slot, n.kind, n.value) for n in needs])
    return proof


def accept(book, prop, *claims):
    proof = bind(book, prop)
    items = obligations.verify(book, prop, list(claims))
    assert all(item["ref"] in proof["references"] for item in items if item["kind"] != "requirement")
    assert all(any(obligations._supports(book, c, item) for item in items) for c in claims)
    return items


def test_verified_partial_alias_does_not_change_sides(scenario):
    build, a, b, (d, k, g, rd, rk, rg) = scenario
    book, prop = build()
    claims = [cite(book, "time", f"{d} 对应 {b} {rd}", a, d),
              cite(book, "identity", f"{k} 对应 {b} {rk}", a, k)]
    accept(book, prop, *claims)
    for wrong in (dict(claims[0], table=b), dict(claims[1], field=g), dict(claims[1], slot="time")):
        with pytest.raises(agent.Repair):
            obligations.verify(book, prop, [wrong])


def test_partial_roles_stay_at_the_verified_occurrence(scenario):
    build, a, b, _ = scenario
    book, prop = build(extra="旧版采用事实明细。")
    accept(book, prop, cite(book, "fact", "实际明细", a), cite(book, "roster", "独立应报清单", b))
    for slot, text, name in (("fact", "独立应报清单", a), ("roster", "实际明细", b),
                             ("fact", "本次", a), ("fact", "事实明细", a)):
        with pytest.raises(agent.Repair):
            obligations.verify(book, prop, [cite(book, slot, text, name)])


def test_complete_parallel_designations(scenario):
    build, a, b, _ = scenario
    book, prop = build(sources=f"{a} 是实际明细且 {b} 是独立应报清单。")
    accept(book, prop, cite(book, "fact", f"{a} 是实际明细", a),
           cite(book, "roster", f"{b} 是独立应报清单", b))
    for text in (f"{b} 是实际明细且 {a} 是独立应报清单。",
                 f"{a} 是实际明细且 {b} 是独立应报清单。撤销此前对清单独立性的认定。",
                 f"假设 {a} 是实际明细且 {b} 是独立应报清单。"):
        book, prop = build(sources=text)
        with pytest.raises(agent.Repair):
            obligations.verify(book, prop, [])


def test_a_partial_column_name_cannot_borrow_a_later_operand(scenario):
    build, a, b, (d, k, g, rd, rk, rg) = scenario
    book, prop = build(grain=f"业务日 {d}。业务键 {k}_ref、{k}。按 {g} 分组。",
                       mapping=f"{a} {d} 对应 {b} {rd}。{a} {k} 对应 {b} {rk}。")
    book.tables[b]["columns"][k+"_ref"] = "TEXT"
    prop["fact"]["keys"].insert(0, k+"_ref")
    prop["roster"]["keys"].insert(0, k+"_ref")
    accept(book, prop, cite(book, "identity", k+"_ref", a, k+"_ref"))
    with pytest.raises(agent.Repair):
        obligations.verify(book, prop, [cite(book, "identity", f"业务键 {k}", a, k)])


def test_one_statement_contains_three_business_roles(scenario):
    build, a, b, (d, k, g, rd, rk, rg) = scenario
    book, prop = build(grain=f"业务日 {d}、业务键 {k}、按 {g} 分组。")
    accept(book, prop, cite(book, "time", f"业务日 {d}", a, d),
           cite(book, "identity", f"业务键 {k}", a, k))


def test_declared_alignment_with_grouping_in_the_same_vector(scenario):
    build, a, b, (d, k, g, rd, rk, rg) = scenario
    book, prop = build(mapping=f"{a} {d}、{k}、{g} 分别对应 {b} {rd}、{rk}、{rg}。")
    accept(book, prop, cite(book, "time", rd, b, rd), cite(book, "identity", rk, b, rk))


def test_omission_misdirection_and_contrary_evidence(scenario):
    build, a, b, (d, k, g, rd, rk, rg) = scenario
    for book, prop in (build(grain=f"业务日 {d}。业务键 {k}、{k}_ref。按 {g} 分组。"),
                       build(extra=f"{a} {k} 不对应 {b} {rk}。"),
                       build(extra=f"{b} 是 {a} 的副本。"),
                       build(mapping=f"{a} {d}、{k} 分别对应 {b} {rk}、{rd}。")):
        assert evidence.source_binding(book, prop, lambda s: True, needs=anchors(book))[0]
        with pytest.raises(agent.Repair):
            obligations.verify(book, prop, [])


def assignment_trial(book, prop, seen, due):
    state = dict(materials=book.text, tables=book.tables, proposal=prop, object="measure")
    period = Period(start="2026-06-10", end="2026-06-11")
    definition = compile_rule(SimpleNamespace(id="local", revision=1, state=state), 0, "synthetic")
    duties = checks.obligations(state)
    [assignment] = [row for row in duties if row["kind"] == "same"]
    [proof] = [row for row in accept(book, prop) if row.get("check") == "same"]
    assert (assignment["ref"], assignment["field"], assignment["peer"]) == (
        proof["ref"], proof["field"], proof["peer"])
    links = definition.program.links()
    checks.extend(links, duties)
    assert set(links["expected"].fields.values()) == {assignment["peer"]}
    assert set(links["base"].fields.values()) == {assignment["field"]}
    raw = {}
    for side, values in (("base", seen), ("expected", due)):
        link = links[side]
        [field] = link.fields.values()
        raw[side] = [dict(query_id=side, index=i, row={link.date_column: "2026-06-10",
                          link.key[0]: identity, field: value})
                     for i, (identity, value) in enumerate(values)]
    result, witness = trials._result(definition, raw, period)
    assert result["proof"]["complete"]
    result, witness = evidence.check_coverage(evidence.coverage_basis(state), period.wire(), result, witness)
    result, witness = checks.verify(state, duties, definition, raw, period, result, witness)
    if witness:
        assert checks.supports(state, result["proof"], period.wire())
    return result


def test_ordered_assignment_by_identity_and_external_counterevidence(scenario):
    build, a, b, (d, k, g, rd, rk, rg) = scenario
    book, prop = build(mapping=f"{a} {d}、{k}、{g} 分别对应 {b} {rd}、{rk}、{rg}。",
                       extra=f"{a} 的 {g} 允许值为 BLUE、RED。每日应报成员为 D1、D2。")
    rows = [("D1", "BLUE"), ("D2", "RED")]
    ok = assignment_trial(book, prop, rows, rows[::-1])
    assert ok["proof"]["checks"]["complete"] and ok["proof"]["external"]["complete"]
    switched = [("D1", "RED"), ("D2", "BLUE")]
    issue = assignment_trial(book, prop, rows, switched)["issue"]
    assert issue["proof"]["checks"]["errors"][0]["reason"] == "assignment"
    wrong = [("D1", "BLUE"), ("D2", "GREEN")]
    issue = assignment_trial(book, prop, wrong, wrong)["issue"]
    assert issue["proof"]["checks"]["errors"][0]["reason"] == "outside_domain"
    issue = assignment_trial(book, prop, rows[:1], rows[:1])["issue"]
    assert issue["proof"]["external"]["errors"][0]["reason"] == "missing"


def test_ambiguous_reversed_and_denied_axis_links(scenario):
    build, a, b, (d, k, g, rd, rk, rg) = scenario
    for text in (f"{a} {g} 对应 {b} alt_group。", f"{a} {g} 不对应 {b} {rg}。",
                 f"{a} {g} 对应 {b} {rk}。", f"撤回 {a} {g} 对应 {b} {rg} 的说明。"):
        book, prop = build(extra=f"{b} {rg} 对应 {a} {g}。" + text)
        assert evidence.source_binding(book, prop, lambda s: True, needs=anchors(book))[0], text
        with pytest.raises(agent.Repair):
            obligations.verify(book, prop, [])
        rules = checks.obligations(dict(materials=book.text, tables=book.tables, proposal=prop))
        assert any(rule["kind"] == "unresolved" for rule in rules)


def test_counterexamples_do_not_let_a_key_become_an_axis(scenario):
    build, a, b, (d, k, g, rd, rk, rg) = scenario
    book, prop = build(grain=f"业务日 {d}、业务键 {k}、{g}。按 {g} 分组。")
    with pytest.raises(agent.Repair):
        obligations.verify(book, prop, [])
    book, prop = build(grain=f"业务日 {d}、业务键 {k}、按 {g} 分组。")
    prop["axes"] = {}
    with pytest.raises(agent.Repair):
        obligations.verify(book, prop, [])
