"""Explicit typed interpretations of the original source examples. No language-based adjudication."""
from types import SimpleNamespace

import pytest

from app.tally.contracts import Period, Refusal, digest
from app.tally.host import agent, learn_consequences, trials
from app.tally.tsm import predicates
from app.tally.tsm.graph import compile_rule
from tests.tally_logic_samples import (
    COLUMNS, Example, atom as t, both, cite, claim, compare, differences, distinguish, either, exercise,
    inverse, members, occurrences, plan,
)


A, B = t("zone", "eq", "A"), t("zone", "eq", "B")
C, D = t("mode", "eq", "C"), t("mode", "eq", "D")
G, L = t("mass", "ge", 4), t("mass", "lt", 4)
P, N = t("mass", "present"), t("mass", "is_null")
NA, NB = t("zone", "ne", "A"), t("zone", "ne", "B")
NC, ND = t("mode", "ne", "C"), t("mode", "ne", "D")
E = t("site", "eq", "E")


def measured(state, rows):
    """Run real unsigned TSM definitions and TSE reductions on the same in-memory identities."""
    task = SimpleNamespace(state=state, id="synthetic", revision=1)
    defs = [compile_rule(task, i, "fixture") for i in range(len(state["proposal"]["variants"]))]
    period = Period(start="2024-02-29", end="2024-03-01")
    raw = {"base": [], "expected": []}
    for i, data in enumerate(rows):
        item = dict(when_at="2024-02-29", item=str(i))
        raw["base"].append(dict(index=i, query_id="fixture-base", row={**item, **data}))
        raw["expected"].append(dict(index=i, query_id="fixture-expected", row=item))
    results, witnesses = zip(*(trials._result(d, raw, period) for d in defs))
    assert all("issue" not in r and r["proof"]["observed"] == len(rows) for r in results), results
    feedback = trials._feedback(defs, None, results, witnesses, period)
    assert all(feedback["effects"]["complete"])
    return feedback, witnesses


def contrast(state, feedback=None):
    return learn_consequences.compare(state["proposal"]["variants"], scope="sample",
                                      fingerprint=digest(state["proposal"]), feedback=feedback)


@pytest.mark.parametrize("text,expected,mutated", [
    (Example("分子计数且 (zone=A 或 zone=B) 且 mode=C。", both(either(A, B), C)), [[C, A], [B, C]], [[A], [B, C]]),
    (Example("分子仅计 (zone=A 且 mode=C) 或 (zone=B 且 mode=D)。", either(both(A, C), both(B, D))), [[B, D], [C, A]], [[A, D], [B, C]]),
    (Example("分子计入 (zone=A 且 mode=C) 或 (zone=B 且 mode=D)。", either(both(A, C), both(B, D))), [[D, B], [A, C]], [[A, C], [B, C, D]]),
    (Example("分子仅计 zone=A 或 (mode=C 且 mass>=4)。", either(A, both(C, G))), [[A], [C, G]], [[A, C], [A, G]]),
    (Example("分子计数，zone=A，mode=C 或 mode=D。", both(A, either(C, D))), [[A, D], [A, C]], [[A, D], [C]]),
    (Example("分子 zone=A，或 mode=C。", either(A, C)), [[A], [C]], [[A, C]]),
    (Example("分子仅计 mass>=4，且 mass<10。", both(G, t("mass", "lt", 10))), [[G, t("mass", "lt", 10)]], [[G]]),
    (Example("分子只计 mass>=4。", G), [[t("mass", "gt", 4)], [t("mass", "eq", 4)]], [[t("mass", "gt", 4)]]),
    (Example("分子只计 zone=A 或 zone=B。", either(A, B)), [[t("zone", "in", "B", "A")]], [[A, B]]),
    (Example("分子只计 zone in ('A', 'B') 且 mode=C。", both(t("zone", "in", "A", "B"), C)), [[C, B], [C, A]], [[A], [B, C]]),
    (Example("分子排除 zone in ('A', 'B')。", inverse(t("zone", "in", "A", "B"))), [[NA, NB]], [[NA], [NB]]),
    (Example("分子排除 (zone=A 且 mode=C)。", inverse(both(A, C))), [[NA], [NC]], [[NA, NC]]),
    (Example("分子只计 非（zone=A 或 mode=C）。", inverse(either(A, C))), [[NA, NC]], [[NA], [C]]),
    (Example("分子只计 zone=A 但排除 (mode=C 或 mode=D)。", both(A, inverse(either(C, D)))), [[A, NC, ND]], [[A, NC], [A, ND]]),
    (Example("分子 zone=A，(mode=C 且 mass>=4) 除外。", both(A, inverse(both(C, G)))), [[A, NC], [A, L]], [[A, NC, L]]),
    (Example("分子只计 zone=A 且 mode=C 除外。", both(A, inverse(C))), [[A, NC]], [[NA], [NC]]),
    (Example("分子排除非 (zone=A 或 mode=C)。", inverse(inverse(either(A, C)))), [[C], [A]], [[A, C]]),
    (Example("分子排除 (zone!=A 或 mass<4)。", inverse(either(NA, L))), [[G, A]], [[NA, G]]),
    (Example("Numerator only when not (zone=A and (mode=C or mass>=4)).", inverse(both(A, either(C, G)))), [[NA], [NC, L]], [[NA, NC], [L]]),
    (Example("分子仅计 mass>=4 或 mass<4。", either(G, L)), [[L], [G]], [[P]]),
    (Example("分子仅计 mass 非空。", P), [[P]], [[G], [L]]),
    (Example("分子只计 mass 为空 或 mass 非空。", either(N, P)), [], [[G], [L]]),
    (Example("分子只计 mass>=4 且 mass<4。", both(G, L)), [[G, L]], [[P, N]]),
    (Example("分子只计 mass>0.00000000000000024。", t("mass", "gt", "0.00000000000000024")), [[t("mass", "gt", "24e-17")]], [[t("mass", "gt", 0)]]),
    (Example("分子只计 when_at > 2024-02-28。", t("when_at", "gt", "2024-02-28")), [[t("when_at", "ge", "2024-02-29")]],
     [[t("when_at", "ge", "2024-03-01")]]),
])
def test_both_directions_in_the_complete_role(text, expected, mutated):
    exercise(text, text.expression, expected, mutated)


def test_proof_records_every_original_occurrence_even_after_absorption():
    text = "分子只计 (zone=A 且 mode=C) 或 (zone=A 且非 (mode=C 或 mass<4)) 或 zone=A。"
    source = either(both(A, C), both(A, inverse(either(C, L))), A)
    words = ["zone=A", "mode=C", "zone=A", "mode=C", "mass<4", "zone=A"]
    claims = []
    start = 0
    for word, term, branch, negated in zip(words, [A, C, A, NC, G, A], [1, 1, 2, 2, 2, 3],
                                           [False, False, False, True, True, False], strict=True):
        start = text.index(word, start)
        claims.append(claim(text, term, word, start=start, branch=branch, negated=negated))
        start += len(word)
    original = plan(text, source, claims=claims)
    rows = original["grounding"]["claims"]
    assert cite(text, [(c["start"], c["quote"]) for c in rows]) == words
    assert [row["kind"] == "exception" for row in rows] == [False, False, False, True, True, False]
    assert [row["branch"] - 1 for row in rows] == [0, 0, 1, 1, 1, 2]
    assert all(row["slot"].startswith("left.") for row in rows)
    assert compare(COLUMNS, source, [[A]]) == ["equal"]
    assert [row["field"] for _, row in occurrences(original)] == ["zone", "mode", "zone", "mode", "mass", "zone"]
    distinguish(original, plan(text, [[A]]), path="grounding.claims")


def test_conjunction_distributes_without_losing_the_shared_occurrence():
    text = "分子只计 (zone=A 或 zone=B) 且 (mode=C 或 mode=D)。分子还须 mass>=4。"
    source = both(either(A, B), either(C, D), G)
    compact = [[t("zone", "in", "A", "B"), t("mode", "in", "C", "D"), G]]
    exercise(text, source, compact, [[A, C, G], [B, D, G]])
    actual = plan(text, source)["proposal"]["variants"][0]["left"]["where"]
    assert [[i for i, terms in enumerate(actual) if term in terms] for term in (A, B, C, D, G)] == [
        [0, 1], [2, 3], [0, 2], [1, 3], [0, 1, 2, 3]]


def test_standalone_matches_preserves_branch_pairing_and_legacy_fingerprints():
    text = "分子只计 (zone=A 且 mode=C) 或 (zone=B 且 mode=D)。"
    correct, wrong = [[A, C], [B, D]], [[A, D], [B, C]]
    reference = either(both(A, C), both(B, D))
    exercise(text, reference, correct, wrong)
    assert compare(COLUMNS, reference, wrong) == ["different"]
    assert not differences(plan(text, reference), plan(text, [[D, B], [C, A]]))
    state = plan(text, correct, wrong, roster=True)
    positions = contrast(state)
    assert {item["position"] for item in positions} == {"left.any[0].all[1]", "left.any[1].all[1]"}
    assert all(item["status"] == "unknown" for item in positions)
    feedback, members = measured(state, [dict(zone=x, mode=y) for x in ("A", "B") for y in ("C", "D")])
    assert [r["value"] for r in feedback["results"]] == ["2", "2"]
    assert [set(k[1] for k, v in rows.items() if v["left"]) for rows in members] == [{"0", "3"}, {"1", "2"}]
    assert feedback["effects"]["pairs"][0]["inputs"]["left"]["added"] == 2
    assert all(item["status"] == "unknown" for item in contrast(state, feedback))


@pytest.mark.parametrize("left,right,pop,allowed", [
    ([[A]], [[C]], [[G]], True), ([[A]], [[G]], [[C]], False), ([[C]], [[A]], [[G]], False),
    ([[A, G]], [[C, G]], [], False), ([[A, G]], [[C]], [[G]], False),
    ([[A]], [[A, C]], [[G]], False), ([[A, C]], [], [[G]], False),
])
@pytest.mark.parametrize("text", [
    "总体只计 mass>=4。分子要求 zone=A，分母要求 mode=C。",
    "总体限定 mass>=4。分子只计 zone=A 且分母只计 mode=C。",
    "总体限定 mass>=4。分子只计 zone=A。分母只纳入合格的对象。mode=C 才合格。",
])
def test_roles_cannot_trade_conditions_even_if_the_effective_input_sets_agree(text, left, right, pop, allowed):
    expected = plan(text, [[A]], pop=[[G]], right=[[C]], roster=True)
    actual = plan(text, left, pop=pop, right=right, roster=True)
    diff = differences(expected, actual)
    assert (not diff) == allowed
    for role, reference, proposed in (("population", G, pop), ("left", A, left), ("right", C, right)):
        changed = compare(COLUMNS, reference, proposed) != ["equal"]
        assert changed == any(d["path"] == f"variants[0].{role}" for d in diff)
    rows = [dict(zone=x, mode=y, mass=z) for x in ("A", "B") for y in ("C", "D") for z in (3, 4)]
    _, (reference,) = measured(expected, rows)
    _, (observed,) = measured(actual, rows)
    for role, name, value, condition in (("left", "zone", "A", left), ("right", "mode", "C", right)):
        golden = {str(i) for i, row in enumerate(rows) if row["mass"] >= 4 and row[name] == value}
        assert {key[1] for key, info in reference.items() if info.get(role)} == golden
        measured_members = {key[1] for key, info in observed.items() if info.get(role)}
        assert measured_members == members(COLUMNS, rows, pop, condition)
        if allowed or left == [[A, G]]:
            assert measured_members == golden


@pytest.mark.parametrize("phrase", ["旧版分子只计 mode=C", "假设分子要求 mode=C", "分子 mode=C，已作废",
                                     "样本中分子 mode=C", "分子 mode=C，仅供讨论", "historical rule numerator mode=C"])
def test_inactive_evidence_is_not_current_even_when_cited(phrase):
    text = phrase + "。现行分子只计 zone=A。"
    live = "现行分子只计 zone=A"
    assert cite(text, [(0, phrase), (text.index(live), live)]) == [phrase, live]
    current = plan(text, [[A]], quote=live, claims=[claim(text, A, "zone=A")])
    illegal = plan(text, [[A, C]], claims=[claim(text, C, phrase)], basis={"left.mode": phrase})
    distinguish(current, illegal)
    distinguish(current, plan(text, [[A]], quote=phrase), path="variants[0].position")
    wrong = plan(text, [[A]], quote=live, claims=[claim(text, A, phrase)], basis={"left.zone": phrase})
    distinguish(current, wrong, path="grounding.claims")
    with pytest.raises(agent.Repair):
        plan(text, [[A]], claims=[claim(text, A, live, start=0)])


@pytest.mark.parametrize("raw", ["A", "001", " A ", "A, B; C", "当前或假设", "否定且排除", "分母", "A 或 mode=C。"])
def test_opaque_literals_are_not_grammar_or_evidence_for_a_nearby_code(raw):
    text = f"分子限定 zone=“{raw}” 且 mode=C。"
    literal = t("zone", "eq", raw)
    exact = exercise(text, both(literal, C), [[literal, C]], [[t("zone", "eq", raw.strip()+"1"), C]])
    assert occurrences(exact)[0][1]["values"] == [raw]
    quoted = f"“{raw}”"
    assert cite(text, [(text.index(quoted), quoted)]) == [quoted]


def test_equivalent_plans_are_not_choices_but_a_true_boundary_change_is_a_choice():
    text = "分子按 mass>=4 还是 mass>4 待定。"
    strict = t("mass", "gt", 4)
    split = [[strict], [t("mass", "eq", 4)]]
    assert compare(COLUMNS, G, split, [[strict]]) == ["equal", "narrower"]
    rows = [dict(mass=i) for i in (3, 4, 5)]
    duplicate = plan(text, [[G]], split, roster=True)
    same, _ = measured(duplicate, rows)
    assert same["comparisons"][0]["status"] == "same_observed"
    choices = contrast(duplicate, same)
    assert choices and all(c["status"] != "necessary" for c in choices)
    distinct = plan(text, split, [[strict]], roster=True)
    changed, _ = measured(distinct, rows)
    question, = contrast(distinct, changed)
    assert question["status"] == "necessary" and question["comparisons"][0]["inputs"]["left"]["removed"] == 1
    absent, = contrast(distinct)
    assert absent["status"] == "unknown"
    equal_sample, _ = measured(distinct, rows[::2])
    deferred, = contrast(distinct, equal_sample)
    assert deferred["status"] == "deferrable" and deferred["window"]["basis"] == "observed_only"


@pytest.mark.parametrize("text", [
    Example("分子只计 (zone=A 或 mode=C", ("invalid", {"any": [A, C], "unclosed": True})),
    Example("分子仅计 zone=A 且", ("invalid", both(A, None))),
    Example("分子只计 zone=A xor mode=C", ("invalid", {"xor": [A, C]})),
    Example("分子只计 zone=A 除非 mode=C", ("invalid", {"unless": [A, C]})),
    Example("分子仅计 zone=A 且 wrong=Y", ("missing_column", both(A, t("wrong", "eq", "Y")))),
    Example("分子只计 zone=“A'。", ("unbound_literal", t("zone", "eq", "“A'"))),
])
def test_incomplete_or_ambiguous_syntax_never_falls_back_to_the_first_operand(text):
    # Without an independent interpretation the material remains unresolved even with an executable first term.
    assert cite(text, [(0, text)]) == [text]
    choices = plan(text, [[A]], [[A, C]], [[A], [C]])
    questions = contrast(choices)
    assert questions and all(q["status"] == "unknown" for q in questions)
    assert differences(plan(text, [[A]]), choices)
    kind, node = text.expression
    if kind == "invalid":
        with pytest.raises(Refusal) as caught:
            predicates.normalize(node)
        assert caught.value.code == "logic_shape"
        with pytest.raises(agent.Repair):
            plan(text, node)
    elif kind == "missing_column":
        with pytest.raises(agent.Repair):
            plan(text, node)
    else:
        assert compare(COLUMNS, node, [[A]]) == ["different"]
        distinguish(plan(text, node), plan(text, [[A]]))


def test_no_authority_from_an_absorbed_unsupported_literal_or_from_the_catalog():
    text = "分子仅计 zone=A。另有 mode=C 的旧版示例。"
    live = plan(text, [[A]], claims=[claim(text, A, "zone=A")])
    for extra in (C, B):
        hidden = [[A], [A, extra]]
        assert compare(COLUMNS, A, hidden) == ["equal"]
        distinguish(live, plan(text, hidden))
        assert occurrences(plan(text, hidden))[-1][1] == extra
    bare = "分子只计 zone、mode 两个字段规定的合格项。"
    assert cite(bare, [(0, bare)]) == [bare]
    ambiguous = plan(bare, [[A, C]], [])
    assert all(row["status"] == "unknown" for row in contrast(ambiguous))


def test_ambiguous_scope_does_not_infer_precedence_from_the_candidate():
    text = "分子计入 zone=A 且 mode=C 或 zone=B 且 mode=D。"
    candidate = [[D, B], [A, C]]
    alternate = both(A, either(C, B), D)
    assert compare(COLUMNS, alternate, candidate) != ["equal"]
    distinguish(plan(text, candidate), plan(text, alternate))
    explicit = "分子计入 (zone=A 且 mode=C) 或 (zone=B 且 mode=D)。"
    source = either(both(A, C), both(B, D))
    assert compare(COLUMNS, source, candidate) == ["equal"]
    verified = plan(explicit, source, claims=[claim(explicit, C, "mode=C", branch=1)])
    assert occurrences(verified)[1] == ("left.any[0].all[1]", C)
    with pytest.raises(agent.Repair):
        plan(explicit, source, claims=[claim(explicit, C, "mode=C", branch=2)])


@pytest.mark.parametrize("raw", ["", "O'Brien", "x，y", "n!=2"])
def test_quoted_text_is_a_complete_value_including_an_empty_string(raw):
    text = f"分子计入 mode=“{raw}”。"
    term = t("mode", "eq", raw)
    valid = exercise(text, term, [[term]], [[t("mode", "is_null")]])
    assert occurrences(valid)[0][1]["values"] == [raw]
    assert cite(text, [(text.index("“"), f"“{raw}”")]) == [f"“{raw}”"]


def test_a_pointer_is_bound_to_the_atom_not_just_the_right_sentence():
    text = "分子只计 zone=A 且 mode=C。"
    valid = plan(text, [[C, A]], claims=[claim(text, A, "zone=A")], basis={"left.zone": "zone=A"})
    adjacent = plan(text, [[C, A]], claims=[claim(text, A, "mode=C")], basis={"left.zone": "mode=C"})
    distinguish(valid, adjacent, path="grounding.claims")
    with pytest.raises(agent.Repair):
        plan(text, [[C, A]], claims=[claim(text, A, "zone=A", start=text.index("mode=C"))])


def test_alternative_explanations_have_independent_grouping_and_negation():
    text = "分子排除 (zone=A 或 mode=C) 还是只计 (zone=B 且 mode=D) 待定。"
    good = plan(text, [[NA, NC]], [[B, D]])
    assert compare(COLUMNS, inverse(either(A, C)), [[NA, NC]], [[NA, C]], [[NA, D]]) == [
        "equal", "different", "narrower"]
    assert compare(COLUMNS, both(B, D), [[B, D]], [[B, C]]) == ["equal", "different"]
    distinguish(good, plan(text, [[NA, C]], [[B, D]]))
    wrong = plan(text, [[NA, D]], [[B, C]])
    assert [d["kind"] for d in differences(good, wrong) if d["kind"] != "unresolved"] == [
        "first_only", "first_only", "second_only", "second_only"]


def test_bare_and_partial_comparisons_do_not_authorize_an_unrestricted_role():
    for text in ("分子只计 zone=A#42。", "分子规则为 invalid=Q。", "分子只计 zone=。"):
        assert cite(text, [(0, text)]) == [text]
        distinguish(plan(text, []), plan(text, [[A]]))
        assert contrast(plan(text, [], [[A]]))[0]["status"] == "unknown"
    with pytest.raises(agent.Repair):
        plan("分子规则为 invalid=Q。", [[t("invalid", "eq", "Q")]])
    assert compare(COLUMNS, t("zone", "eq", "A#42"), [[A]]) == ["different"]


def test_invented_numeric_literals_cannot_hide_in_redundant_branches():
    text = "分子只计 mass>=4。"
    extra = t("mass", "gt", 1729)
    hidden = [[G], [G, extra]]
    assert compare(COLUMNS, G, hidden) == ["equal"]
    result = plan(text, hidden)
    distinguish(plan(text, [[G]]), result)
    assert occurrences(result)[-1] == ("left.any[1].all[1]", extra)
    with pytest.raises(agent.Repair):
        plan(text, hidden, claims=[claim(text, extra, "1729", start=0)])


@pytest.mark.parametrize("definition,where", [
    (Example("合格指 mass>=4。", G), [[G]]),
    (Example("合格定义为 (zone=A 或 zone=B) 且 mass>=4。", both(either(A, B), G)), [[G, B], [G, A]]),
    (Example("zone=A 且 mass>=4 才合格。", both(A, G)), [[G, A]]),
])
def test_an_eligibility_definition_is_bound_at_the_use_not_a_new_global_filter(definition, where):
    text = "分子计数。分母仅计合格的对象。" + definition
    assert compare(COLUMNS, definition.expression, where) == ["equal"]
    result = plan(text, [], right=where)
    assert occurrences(result, "right") and not occurrences(result) and not occurrences(result, "population")
    for other, role in ((plan(text, where, right=[]), "left"), (plan(text, [], pop=where, right=[]), "population")):
        distinguish(result, other, path="variants[0].right")
        distinguish(result, other, path=f"variants[0].{role}")


def test_scope_of_a_second_heading_does_not_depend_on_the_first_having_a_field():
    text = "分子计数且分母只计 zone=A。"
    result = plan(text, [], right=[[A]], claims=[claim(text, A, "zone=A", role="right")])
    assert not occurrences(result) and occurrences(result, "right") == [("right.any[0].all[0]", A)]
    distinguish(result, plan(text, [[A]], right=[]))
    with pytest.raises(agent.Repair):
        plan(text, [], right=[[A]], claims=[claim(text, A, "zone=A")])


def test_missing_role_or_common_marker_cannot_authorize_one_component_only():
    for text in ("分子和分母必须满足 zone=A。", "分子计数，分母计数。必须满足 zone=A。"):
        one = plan(text, [[A]], right=[])
        distinguish(plan(text, [], pop=[[A]], right=[]), one, path="variants[0].population")
        distinguish(plan(text, [[A]], right=[[A]]), one, path="variants[0].right")
        assert cite(text, [(text.index("zone=A"), "zone=A")]) == ["zone=A"]


def test_current_and_historical_clauses_never_swap_force():
    for text in ("旧版分子 zone=B，但现行分子 zone=A。", "现行分子 zone=A，旧版分子 zone=B。"):
        valid = plan(text, [[A]], claims=[claim(text, A, "zone=A")])
        assert compare(COLUMNS, A, [[B]], [[t("zone", "in", "A", "B")]]) == ["different", "wider"]
        distinguish(valid, plan(text, [[B]], claims=[claim(text, B, "zone=B")]))
        distinguish(valid, plan(text, [[t("zone", "in", "A", "B")]]))
        assert cite(text, [(text.index("zone=A"), "zone=A"), (text.index("zone=B"), "zone=B")]) == ["zone=A", "zone=B"]


@pytest.mark.parametrize("text,correct,wrong", [
    (Example("分子计数，满足 zone=A 或 mode=C 的记录不计。", inverse(either(A, C))), [[NA, NC]], [[A], [NC]]),
    (Example("分子计数，满足 zone=A 且 mode=C 的记录不计。", inverse(both(A, C))), [[NA], [NC]], [[A, NC]]),
    (Example("分子计数，排除以下任一条件：zone=A 或 mode=C。", inverse(either(A, C))), [[NA, NC]], [[NA], [C]]),
    (Example("分子只计 !(zone=A 或 mode=C)。", inverse(either(A, C))), [[NA, NC]], [[A], [C]]),
    (Example("分子只计 zone=A 或 not (mode=C 且 mass>=4)。", either(A, inverse(both(C, G)))), [[A], [NC], [L]], [[A], [NC, L]]),
    (Example("分子计数，除 zone=A 之外均纳入。", inverse(A)), [[NA]], [[A]]),
])
def test_exclusions_bind_to_their_explicit_extent(text, correct, wrong):
    exercise(text, text.expression, correct, wrong)


def test_only_current_assertions_can_supply_the_source_even_inside_a_single_sentence():
    text = "假设分子 zone=B，当前分子 zone=A，历史实现分子 mode=C。"
    spans = ["假设分子 zone=B", "当前分子 zone=A", "历史实现分子 mode=C"]
    assert cite(text, [(text.index(s), s) for s in spans]) == spans
    current = plan(text, [[A]], quote=spans[1], claims=[claim(text, A, "zone=A")])
    for expr in ([[B]], [[C]], [[A, B]]):
        distinguish(current, plan(text, expr))
    for s in (spans[0], spans[2]):
        distinguish(current, plan(text, [[A]], quote=s), path="variants[0].position")


def test_an_oversized_product_yields_a_gap_instead_of_a_partial_dnf():
    text = "分子仅计 " + " 且 ".join(["(zone=A 或 mode=C)"]*6) + "。"
    assert len(predicates.normalize(both(*[either(A, C)] * 5))) == 32
    with pytest.raises(Refusal) as caught:
        predicates.normalize(both(*[either(A, C)] * 6))
    assert caught.value.code == "logic_limit"
    with pytest.raises(agent.Repair):
        plan(text, both(*[either(A, C)] * 6))
    partial = plan(text, [[A], [C]])
    assert len(occurrences(partial)) == 2


def test_heading_force_and_input_scope_cross_one_explicit_line_boundary():
    text = "旧版假设：\n分子只计 zone=B。\n分子：\nzone=A。\n分母：\nmode=C。"
    words = ["zone=B", "zone=A", "mode=C"]
    assert cite(text, [(text.index(w), w) for w in words]) == words
    checked = plan(text, [[A]], right=[[C]], claims=[claim(text, A, "zone=A"),
                                                     claim(text, C, "mode=C", role="right")])
    distinguish(checked, plan(text, [[B]], right=[[C]]))
    distinguish(checked, plan(text, [[C]], right=[[A]]))
    other = "分子 zone=B，仅为假设。现行分子 zone=A。"
    distinguish(plan(other, [[A]], quote="现行分子 zone=A"), plan(other, [[B]], quote="分子 zone=B"))


def test_restricted_occurrences_remain_auditable_without_becoming_live_support():
    text = "旧版分子排除 (zone=A 或 mode=C)。现行分子只计 mass>=4。"
    archive = plan(text, inverse(either(A, C)), quote="旧版分子排除 (zone=A 或 mode=C)",
                   claims=[claim(text, NA, "zone=A", negated=True), claim(text, NC, "mode=C", negated=True)])
    archived = archive["grounding"]["claims"]
    assert cite(text, [(a["start"], a["quote"]) for a in archived]) == ["zone=A", "mode=C"]
    assert all(a["kind"] == "exception" and a["op"] == "ne" for a in archived)
    checked = plan(text, [[G]], quote="现行分子只计 mass>=4", claims=[claim(text, G, "mass>=4")])
    assert [x["slot"] for x in checked["grounding"]["claims"]] == ["left.mass"]
    distinguish(checked, archive, path="grounding.claims")


@pytest.mark.parametrize("actual,word", [
    ([[G], [N]], "放宽"), ([[G, P]], "未知"), ([[t("mass", "gt", 4)]], "收紧"), ([[L]], "多计又漏计"),
])
def test_gap_explains_the_direction_at_the_affected_input(actual, word):
    text = "分子只计 mass>=4。"
    expected = plan(text, [[G]], claims=[claim(text, G, "mass>=4", branch=1)])
    actual_plan = plan(text, actual)
    distinguish(expected, actual_plan)
    direction, = compare(COLUMNS, G, actual)
    assert {"wider": "放宽", "unknown": "未知", "narrower": "收紧", "different": "多计又漏计"}[direction] == word
    changed, = [d for d in differences(expected, actual_plan) if d["path"] == "variants[0].left"]
    assert changed["first"]["where"] == [[G]]
    ref, = expected["grounding"]["claims"]
    assert ref["slot"] == "left.mass" and cite(text, [(ref["start"], ref["quote"])]) == ["mass>=4"]


def test_a_new_reduction_does_not_inherit_the_population_heading():
    text = "总体只计 mode=C，计数只纳入 zone=A。"
    expected = plan(text, [[A]], pop=[[C]])
    assert occurrences(expected, "population") == [("population.any[0].all[0]", C)]
    assert occurrences(expected) == [("left.any[0].all[0]", A)]
    distinguish(expected, plan(text, [], pop=[[C, A]]), path="variants[0].population")
    distinguish(expected, plan(text, [[A]], pop=[[C]], right=[]), path="variants[0].right")


def test_independent_choices_are_composed_but_the_final_connective_is_still_proved():
    text = "第一输入按 mass<4 还是 mass>=4 待定。第一输入 zone=A 还是 zone=B 待定。"
    options = []
    for bound in (G, L):
        for member in (A, B):
            result = plan(text, [[member, bound]])
            assert len(occurrences(result)) == 2
            assert compare(COLUMNS, both(bound, member), [[member, bound]]) == ["equal"]
            options.append(result)
    for expr in ([[A]], [[G], [A]], [[G, A, B]], [[G], [L, B]]):
        for correct in options:
            actual = plan(text, expr)
            distinguish(correct, actual)
            reference = correct["proposal"]["variants"][0]["left"]["where"]
            assert compare(COLUMNS, reference, expr) != ["equal"]
