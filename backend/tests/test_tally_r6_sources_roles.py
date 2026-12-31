"""Independent, local fixtures for the source audit and the regular Host binding."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.tally.contracts import Period
from app.tally.host import agent, learning, trials
from app.tally.tse import qualified
from app.tally.tsm import predicates
from app.tally.tsm.graph import compile_rule
from app.tally.tsm.knowledge import Test as Predicate
from tests.tally_logic_samples import cite
from tests.test_tally_r6_sources import blocked, claim, offer, positions, supported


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
        return dict(materials=text, tables=deepcopy(tables), proposal=prop, object="measure")
    return build, fact, register, fields


def ref(data, slot, quote, table, field=None):
    return claim(data, quote, "identity" if field else "source", slot, table=table, field=field)


def group_ref(data, group, quote):
    return claim(data, quote, "axis", "axes." + group, field=group, table=data["proposal"]["fact"]["table"])


def test_verified_partial_alias_does_not_change_sides(scenario):
    build, a, b, (d, k, g, rd, rk, rg) = scenario
    state = build()
    claims = [ref(state, "time", f"{d} 对应 {b} {rd}", a, d),
              ref(state, "identity", f"{k} 对应 {b} {rk}", a, k)]
    values = positions(offer(state, *claims))
    assert values["fact.day"] == d and values["roster.day"] == rd
    assert values["fact.keys[0]"] == k and values["roster.keys[0]"] == rk
    for wrong in (dict(claims[0], table=b), dict(claims[1], field=g), dict(claims[1], slot="time")):
        with pytest.raises(agent.Repair):
            offer(state, wrong)


def test_partial_roles_stay_at_the_verified_occurrence(scenario):
    build, a, b, _ = scenario
    state = build(extra="旧版采用事实明细。")
    current = offer(state, ref(state, "fact", "实际明细", a), ref(state, "roster", "独立应报清单", b))
    assert [v["table"] for v in positions(current)["correspondence"]] == [a, b]
    text = state["materials"]
    supported(text, "实际明细", role="fact")
    supported(text, "独立应报清单", role="roster")
    for slot, phrase, kind in (("fact", "独立应报清单", "roster"), ("roster", "实际明细", "fact"),
                               ("fact", "本次", "context")):
        blocked(text, phrase, "role_mismatch", role=kind, demanded=slot)
    blocked(text, "事实明细", "inactive", role="fact", active=False)


def test_complete_parallel_designations(scenario):
    build, a, b, _ = scenario
    state = build(sources=f"{a} 是实际明细且 {b} 是独立应报清单。")
    positive = offer(state, ref(state, "fact", f"{a} 是实际明细", a),
                     ref(state, "roster", f"{b} 是独立应报清单", b))
    assert [v["table"] for v in positions(positive)["correspondence"]] == [a, b]
    wrong = build(sources=f"{b} 是实际明细且 {a} 是独立应报清单。")
    with pytest.raises(agent.Repair):
        offer(wrong, ref(wrong, "fact", f"{b} 是实际明细", b), ref(wrong, "roster", f"{a} 是独立应报清单", a))
    for clause in (f"{a} 是实际明细且 {b} 是独立应报清单。撤销此前对清单独立性的认定。",
                   f"假设 {a} 是实际明细且 {b} 是独立应报清单。"):
        data = build(sources=clause)
        blocked(data["materials"], f"{b} 是独立应报清单", "inactive", role="roster", active=False)
        assert offer(data, pending=[clause])["proposal"]["unresolved"] == [clause]


def test_a_partial_column_name_cannot_borrow_a_later_operand(scenario):
    build, a, b, (d, k, g, rd, rk, rg) = scenario
    state = build(grain=f"业务日 {d}。业务键 {k}_ref、{k}。按 {g} 分组。",
                  mapping=f"{a} {d} 对应 {b} {rd}。{a} {k} 对应 {b} {rk}。")
    state["tables"][b]["columns"][k + "_ref"] = "TEXT"
    for side in ("fact", "roster"):
        state["proposal"][side]["keys"].insert(0, k + "_ref")
    good = offer(state, ref(state, "identity", k + "_ref", a, k + "_ref"))
    assert positions(good)["fact"]["keys"] == [k + "_ref", k]
    assert positions(good)["roster"]["keys"] == [k + "_ref", rk]
    blocked(state["materials"], f"业务键 {k}_ref", "unbound_control", quoted=f"业务键 {k}",
            required=k + "_ref", used=k)
    blocked(state["materials"], f"业务键 {k}_ref", "unresolved_quote", quoted=k,
            at=state["materials"].index("、" + k) + 1)


def test_one_statement_contains_three_business_roles(scenario):
    build, a, b, (d, k, g, rd, rk, rg) = scenario
    state = build(grain=f"业务日 {d}、业务键 {k}、按 {g} 分组。")
    data = offer(state, ref(state, "time", f"业务日 {d}", a, d), ref(state, "identity", f"业务键 {k}", a, k),
                 group_ref(state, g, f"按 {g} 分组"))
    slots = positions(data)
    assert (slots["fact.day"], slots["fact.keys[0]"], slots["axes[0]"]) == (d, k, [g, "归属"])


def test_declared_alignment_with_grouping_in_the_same_vector(scenario):
    build, a, b, (d, k, g, rd, rk, rg) = scenario
    mapping = f"{a} {d}、{k}、{g} 分别对应 {b} {rd}、{rk}、{rg}。"
    state = build(mapping=mapping)
    data = offer(state, ref(state, "time", rd, b, rd), ref(state, "identity", rk, b, rk),
                 group_ref(state, g, f"按 {g} 分组"))
    slots = positions(data)
    assert (slots["roster.day"], slots["roster.keys[0]"], slots["axes[0]"]) == (rd, rk, [g, "归属"])
    supported(state["materials"], mapping, role="correspondence", required=[[d, rd], [k, rk], [g, rg]])
    with pytest.raises(agent.Repair):
        offer(state, ref(state, "identity", rg, b, rg))


def test_omission_misdirection_and_contrary_evidence(scenario):
    build, a, b, (d, k, g, rd, rk, rg) = scenario
    omitted = build(grain=f"业务日 {d}。业务键 {k}、{k}_ref。按 {g} 分组。")
    with pytest.raises(agent.Repair):
        offer(omitted, ref(omitted, "identity", k + "_ref", a, k + "_ref"))
    for clause, kind in ((f"{a} {k} 不对应 {b} {rk}。", "denial"), (f"{b} 是 {a} 的副本。", "copy")):
        current = build(extra=clause)
        blocked(current["materials"], clause, "role_mismatch", role=kind, demanded="correspondence")
        assert offer(current, pending=[clause])["proposal"]["unresolved"] == [clause]
    reversed_mapping = build(mapping=f"{a} {d}、{k} 分别对应 {b} {rk}、{rd}。")
    with pytest.raises(agent.Repair):
        offer(reversed_mapping, ref(reversed_mapping, "time", rk, b, rk), ref(reversed_mapping, "identity", rd, b, rd))


def assignment_trial(state, fields, seen, due):
    d, k, g, rd, rk, rg = fields
    period = Period(start="2026-06-10", end="2026-06-11")
    definition = compile_rule(SimpleNamespace(id="local", revision=1, state=state), 0, "synthetic")
    pg = definition.program
    assert list(pg.roles.values()) == [g] and g != k and rg != rk
    links = pg.links()
    assert set(links["base"].fields.values()) == {g}
    # An unsigned proposal does not request an extra projection on the control table.
    # Feed the two named synthetic columns directly to the index and compare by full key.
    assert not links["expected"].fields
    raw, keyed = {}, {}
    for side, day, key, group, values, relation, domains in (
        ("base", d, k, g, seen, pg.fact, pg.domains),
        ("expected", rd, rk, rg, due, pg.roster, pg.control),
    ):
        raw[side] = [dict(query_id=side, index=i, row={day: "2026-06-10", key: identity, group: value})
                     for i, (identity, value) in enumerate(values)]
        index, duplicates = qualified.index_rows(raw[side], relation, period.wire(), definition.binding.calendar, domains)
        assert not duplicates
        keyed[side] = {identity: row["row"][group] for identity, row in index.items()}
    result, witness = trials._result(definition, raw, period)
    assert result["proof"]["complete"] and "external" not in result["proof"]
    assert set(witness) == keyed["base"].keys() == keyed["expected"].keys()
    allowed = Predicate(field=g, op="in", values=["BLUE", "RED"])
    return (
        {key for key in witness if keyed["base"][key] != keyed["expected"][key]},
        {key for key in witness if not qualified.matches([[allowed]], {g: keyed["base"][key]},
                                                       {g: predicates.domain("TEXT")})},
        {("2026-06-10", "D1"), ("2026-06-10", "D2")} - set(witness),
    )


def test_ordered_assignment_by_identity_and_external_counterevidence(scenario):
    build, a, b, fields = scenario
    d, k, g, rd, rk, rg = fields
    mapping = f"{a} {d}、{k}、{g} 分别对应 {b} {rd}、{rk}、{rg}。"
    state = build(mapping=mapping, extra=f"{a} 的 {g} 允许值为 BLUE、RED。每日应报成员为 D1、D2。")
    refs = [group_ref(state, g, f"按 {g} 分组"),
            claim(state, mapping, "requirement", "scope", table=b, field=rg),
            claim(state, "允许值为 BLUE、RED", "requirement", "scope", table=a, field=g, values=["BLUE", "RED"]),
            claim(state, "每日应报成员为 D1、D2", "requirement", "scope", table=b, field=rk, values=["D1", "D2"])]
    data = offer(state, *refs)
    assert cite(state["materials"], [(r["start"], r["quote"]) for r in refs]) == [r["quote"] for r in refs]
    rows = [("D1", "BLUE"), ("D2", "RED")]
    one, two = ("2026-06-10", "D1"), ("2026-06-10", "D2")
    assert assignment_trial(data, fields, rows, rows[::-1]) == (set(), set(), set())
    switched = [("D1", "RED"), ("D2", "BLUE")]
    assert assignment_trial(data, fields, rows, switched) == ({one, two}, set(), set())
    wrong = [("D1", "BLUE"), ("D2", "GREEN")]
    assert assignment_trial(data, fields, wrong, wrong) == (set(), {two}, set())
    assert assignment_trial(data, fields, rows[:1], rows[:1]) == (set(), set(), {two})


def test_ambiguous_reversed_and_denied_axis_links(scenario):
    build, a, b, (d, k, g, rd, rk, rg) = scenario
    prior = f"{b} {rg} 对应 {a} {g}。"
    for text, target in ((f"{a} {g} 对应 {b} alt_group。", "alt_group"),
                         (f"{a} {g} 不对应 {b} {rg}。", "denied"),
                         (f"{a} {g} 对应 {b} {rk}。", rk),
                         (f"撤回 {a} {g} 对应 {b} {rg} 的说明。", "withdrawn")):
        state = build(extra=prior + text)
        blocked(state["materials"], text, "unbound_control", required=[a, g, b, rg], used=[a, g, b, target])
        blocked(state["materials"], prior, "inactive", role="axis", active=False)
        pending = offer(state, pending=[text])
        assert pending["proposal"]["unresolved"] == [text] and positions(pending)["axes[0]"] == [g, "归属"]


def test_counterexamples_do_not_let_a_key_become_an_axis(scenario):
    build, a, b, (d, k, g, rd, rk, rg) = scenario
    state = build(grain=f"业务日 {d}、业务键 {k}、{g}。按 {g} 分组。")
    with pytest.raises(agent.Repair):
        offer(state, ref(state, "identity", f"业务键 {k}、{g}", a, g))
    current = build(grain=f"业务日 {d}、业务键 {k}、按 {g} 分组。")
    axis = group_ref(current, g, f"按 {g} 分组")
    assert positions(offer(current, axis))["axes[0]"] == [g, "归属"]
    current["proposal"]["axes"] = {}
    with pytest.raises(agent.Repair):
        offer(current, axis)
