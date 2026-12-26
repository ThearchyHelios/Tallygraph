"""Source-to-plan tests with deliberately indistinguishable field inventories."""
from types import SimpleNamespace

import pytest

from app.tally.host.learn_knowledge import Knowledge
from app.tally.host.learn_review import Review, anchors, differing, effects, matches
from app.tally.host.learn_sources import Sources


def t(field, op, *values):
    return dict(field=field, op=op, values=list(values))


A, B = t("zone", "eq", "A"), t("zone", "eq", "B")
C, D = t("mode", "eq", "C"), t("mode", "eq", "D")
G, L = t("mass", "ge", 4), t("mass", "lt", 4)
P, N = t("mass", "present"), t("mass", "is_null")
NA, NB = t("zone", "ne", "A"), t("zone", "ne", "B")
NC, ND = t("mode", "ne", "C"), t("mode", "ne", "D")
E = t("site", "eq", "E")


def source(text):
    columns = dict(zone="TEXT", mode="TEXT", mass="DECIMAL", when_at="DATE",
                   site="TEXT", item="TEXT", verified="BOOLEAN")
    return dict(materials=text, object="synthetic", tables={"F": {"columns": columns}})


def review(text, *exprs, pop=(), right=None, quote=None, basis=None, types=None):
    state = source(text)
    book = Sources(state)
    turn = SimpleNamespace(revision=1, uid="local", actor="owner", incoming={})
    memory = Knowledge(state, turn, book)
    result = Review(book, memory)
    result.discover([])
    quote = quote or text
    count = lambda groups: dict(op="count", field=None, where=list(groups))
    variants = [dict(quote=quote, meaning=str(i), population=list(pop), left=count(left),
                     right=count(right) if right is not None else None) for i, left in enumerate(exprs)]
    prop = dict(variants=variants, fact=dict(table="F", keys=["item"], day="when_at"),
                name="记录", unit="", types=types or {})
    result.check(dict(proposal=prop, locations=[book.cite(quote)[:2]]*len(variants)),
                 {slot: book.cite(q) for slot, q in (basis or {}).items()})
    return result


@pytest.mark.parametrize("text,expected,mutated", [
    ("分子计数且 (zone=A 或 zone=B) 且 mode=C。", [[C, A], [B, C]], [[A], [B, C]]),
    ("分子仅计 (zone=A 且 mode=C) 或 (zone=B 且 mode=D)。", [[B, D], [C, A]], [[A, D], [B, C]]),
    ("分子计入 (zone=A 且 mode=C) 或 (zone=B 且 mode=D)。", [[D, B], [A, C]], [[A, C], [B, C, D]]),
    ("分子仅计 zone=A 或 (mode=C 且 mass>=4)。", [[A], [C, G]], [[A, C], [A, G]]),
    ("分子计数，zone=A，mode=C 或 mode=D。", [[A, D], [A, C]], [[A, D], [C]]),
    ("分子 zone=A，或 mode=C。", [[A], [C]], [[A, C]]),
    ("分子仅计 mass>=4，且 mass<10。", [[G, t("mass", "lt", 10)]], [[G]]),
    ("分子只计 mass>=4。", [[t("mass", "gt", 4)], [t("mass", "eq", 4)]], [[t("mass", "gt", 4)]]),
    ("分子只计 zone=A 或 zone=B。", [[t("zone", "in", "B", "A")]], [[A, B]]),
    ("分子只计 zone in ('A', 'B') 且 mode=C。", [[C, B], [C, A]], [[A], [B, C]]),
    ("分子排除 zone in ('A', 'B')。", [[NA, NB]], [[NA], [NB]]),
    ("分子排除 (zone=A 且 mode=C)。", [[NA], [NC]], [[NA, NC]]),
    ("分子只计 非（zone=A 或 mode=C）。", [[NA, NC]], [[NA], [C]]),
    ("分子只计 zone=A 但排除 (mode=C 或 mode=D)。", [[A, NC, ND]], [[A, NC], [A, ND]]),
    ("分子 zone=A，(mode=C 且 mass>=4) 除外。", [[A, NC], [A, L]], [[A, NC, L]]),
    ("分子只计 zone=A 且 mode=C 除外。", [[A, NC]], [[NA], [NC]]),
    ("分子排除非 (zone=A 或 mode=C)。", [[C], [A]], [[A, C]]),
    ("分子排除 (zone!=A 或 mass<4)。", [[G, A]], [[NA, G]]),
    ("Numerator only when not (zone=A and (mode=C or mass>=4)).", [[NA], [NC, L]], [[NA, NC], [L]]),
    ("分子仅计 mass>=4 或 mass<4。", [[L], [G]], [[P]]),
    ("分子仅计 mass 非空。", [[P]], [[G], [L]]),
    ("分子只计 mass 为空 或 mass 非空。", [], [[G], [L]]),
    ("分子只计 mass>=4 且 mass<4。", [[G, L]], [[P, N]]),
    ("分子只计 mass>0.00000000000000024。", [[t("mass", "gt", "24e-17")]], [[t("mass", "gt", 0)]]),
    ("分子只计 when_at > 2024-02-28。", [[t("when_at", "ge", "2024-02-29")]],
     [[t("when_at", "ge", "2024-03-01")]]),
])
def test_both_directions_in_the_complete_role(text, expected, mutated):
    valid = review(text, expected)
    assert not valid.gaps, (valid.gaps, valid.needs)
    assert review(text, mutated).gaps


def test_proof_records_every_original_occurrence_even_after_absorption():
    text = "分子只计 (zone=A 且 mode=C) 或 (zone=A 且非 (mode=C 或 mass<4)) 或 zone=A。"
    checked = review(text, [[A]])
    assert not checked.gaps
    rows = checked.claims[0]["conditions"]
    assert [checked.book.read(row["ref"]) for row in rows] == [
        "zone=A", "mode=C", "zone=A", "mode=C", "mass<4", "zone=A"]
    assert [row["negated"] for row in rows] == [False, False, False, True, True, False]
    assert [row["branch"] for row in rows] == [[0], [0], [1], [1], [1], [2]]
    assert all(row["force"] == "rule" and row["slot"].startswith("left.") for row in rows)


def test_conjunction_distributes_without_losing_the_shared_occurrence():
    text = "分子只计 (zone=A 或 zone=B) 且 (mode=C 或 mode=D)。分子还须 mass>=4。"
    checked = review(text, [[t("zone", "in", "A", "B"), t("mode", "in", "C", "D"), G]])
    assert not checked.gaps
    assert [row["branch"] for row in checked.claims[0]["conditions"]][:4] == [[0, 1], [2, 3], [0, 2], [1, 3]]
    assert review(text, [[A, C, G], [B, D, G]]).gaps


def test_standalone_matches_preserves_branch_pairing_and_legacy_fingerprints():
    text = "分子只计 (zone=A 且 mode=C) 或 (zone=B 且 mode=D)。"
    book = Sources(source(text))
    needs = list(anchors(book))
    rule = dict(population=[], left=dict(op="count", field=None, where=[[A, C], [B, D]]))
    other = dict(rule, left=dict(rule["left"], where=[[A, D], [B, C]]))
    assert all(matches(n, {}, rule, book, {}) for n in needs)
    assert not any(matches(n, {}, other, book, {}) for n in needs)
    prop = dict(variants=[rule, other], fact=dict(table="F", day="when_at", keys=["item"]), name="X", unit="")
    assert differing(effects(prop)) == ["left.$logic"]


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
    checked = review(text, left, pop=pop, right=right)
    assert (not checked.gaps) == allowed, checked.gaps


@pytest.mark.parametrize("phrase", ["旧版分子只计 mode=C", "假设分子要求 mode=C", "分子 mode=C，已作废",
                                     "样本中分子 mode=C", "分子 mode=C，仅供讨论", "historical rule numerator mode=C"])
def test_inactive_evidence_is_not_current_even_when_cited(phrase):
    text = phrase + "。现行分子只计 zone=A。"
    checked = review(text, [[A]], quote="现行分子只计 zone=A")
    assert not checked.gaps and checked.restricted
    assert review(text, [[A, C]], basis={"left.mode": phrase}).gaps
    assert review(text, [[A]], quote=phrase).gaps
    assert review(text, [[A]], basis={"left.zone": phrase}).gaps


@pytest.mark.parametrize("raw", ["A", "001", " A ", "A, B; C", "当前或假设", "否定且排除", "分母", "A 或 mode=C。"])
def test_opaque_literals_are_not_grammar_or_evidence_for_a_nearby_code(raw):
    text = f"分子限定 zone=“{raw}” 且 mode=C。"
    result = review(text, [[t("zone", "eq", raw), C]])
    assert not result.gaps, (result.gaps, result.needs)
    assert review(text, [[t("zone", "eq", raw.strip()+"1"), C]]).gaps


def test_equivalent_plans_are_not_choices_but_a_true_boundary_change_is_a_choice():
    text = "分子按 mass>=4 还是 mass>4 待定。"
    split = [[t("mass", "gt", 4)], [t("mass", "eq", 4)]]
    duplicate = review(text, [[G]], split)
    assert [gap["slot"] for gap in duplicate.gaps] == ["goal"]
    assert not review(text, split, [[t("mass", "gt", 4)]]).gaps


@pytest.mark.parametrize("text", ["分子只计 (zone=A 或 mode=C", "分子仅计 zone=A 且", "分子只计 zone=A xor mode=C",
                                  "分子只计 zone=A 除非 mode=C", "分子仅计 zone=A 且 wrong=Y", "分子只计 zone=“A'。"])
def test_incomplete_or_ambiguous_syntax_never_falls_back_to_the_first_operand(text):
    assert review(text, [[A]]).gaps


def test_no_authority_from_an_absorbed_unsupported_literal_or_from_the_catalog():
    text = "分子仅计 zone=A。另有 mode=C 的旧版示例。"
    assert review(text, [[A], [A, C]]).gaps
    assert review(text, [[A], [A, B]]).gaps
    assert review("分子只计 zone、mode 两个字段规定的合格项。", [[A, C]]).gaps


def test_ambiguous_scope_does_not_infer_precedence_from_the_candidate():
    text = "分子计入 zone=A 且 mode=C 或 zone=B 且 mode=D。"
    result = review(text, [[D, B], [A, C]])
    assert any(g["kind"] == "structure" and "分组" in g["problem"] for g in result.gaps)
    explicit = "分子计入 (zone=A 且 mode=C) 或 (zone=B 且 mode=D)。"
    verified = review(explicit, [[D, B], [A, C]])
    assert not verified.gaps
    assert verified.claims[0]["conditions"][1]["path"] == ["any", 0, "all", 1]


@pytest.mark.parametrize("raw", ["", "O'Brien", "x，y", "n!=2"])
def test_quoted_text_is_a_complete_value_including_an_empty_string(raw):
    text = f"分子计入 mode=“{raw}”。"
    assert not review(text, [[t("mode", "eq", raw)]]).gaps
    assert review(text, [[t("mode", "is_null")]]).gaps


def test_a_pointer_is_bound_to_the_atom_not_just_the_right_sentence():
    text = "分子只计 zone=A 且 mode=C。"
    assert not review(text, [[C, A]], basis={"left.zone": "zone=A"}).gaps
    assert review(text, [[C, A]], basis={"left.zone": "mode=C"}).gaps


def test_alternative_explanations_have_independent_grouping_and_negation():
    text = "分子排除 (zone=A 或 mode=C) 还是只计 (zone=B 且 mode=D) 待定。"
    assert not review(text, [[NA, NC]], [[B, D]]).gaps
    assert review(text, [[NA, C]], [[B, D]]).gaps
    assert review(text, [[NA, D]], [[B, C]]).gaps


def test_bare_and_partial_comparisons_do_not_authorize_an_unrestricted_role():
    for text in ("分子只计 zone=A#42。", "分子规则为 invalid=Q。", "分子只计 zone=。"):
        assert review(text, []).gaps
        assert review(text, [[A]]).gaps


def test_invented_numeric_literals_cannot_hide_in_redundant_branches():
    assert review("分子只计 mass>=4。", [[G], [G, t("mass", "gt", 1729)]]).gaps


@pytest.mark.parametrize("definition,where", [
    ("合格指 mass>=4。", [[G]]),
    ("合格定义为 (zone=A 或 zone=B) 且 mass>=4。", [[G, B], [G, A]]),
    ("zone=A 且 mass>=4 才合格。", [[G, A]]),
])
def test_an_eligibility_definition_is_bound_at_the_use_not_a_new_global_filter(definition, where):
    text = "分子计数。分母仅计合格的对象。" + definition
    result = review(text, [], right=where)
    assert not result.gaps, result.gaps
    assert review(text, where, right=[]).gaps
    assert review(text, [], pop=where, right=[]).gaps


def test_scope_of_a_second_heading_does_not_depend_on_the_first_having_a_field():
    text = "分子计数且分母只计 zone=A。"
    assert not review(text, [], right=[[A]]).gaps
    assert review(text, [[A]], right=[]).gaps


def test_missing_role_or_common_marker_cannot_authorize_one_component_only():
    assert review("分子和分母必须满足 zone=A。", [[A]], right=[]).gaps
    assert review("分子计数，分母计数。必须满足 zone=A。", [[A]], right=[]).gaps


def test_current_and_historical_clauses_never_swap_force():
    for text in ("旧版分子 zone=B，但现行分子 zone=A。", "现行分子 zone=A，旧版分子 zone=B。"):
        assert not review(text, [[A]]).gaps
        assert review(text, [[B]]).gaps
        assert review(text, [[t("zone", "in", "A", "B")]]).gaps


@pytest.mark.parametrize("text,correct,wrong", [
    ("分子计数，满足 zone=A 或 mode=C 的记录不计。", [[NA, NC]], [[A], [NC]]),
    ("分子计数，满足 zone=A 且 mode=C 的记录不计。", [[NA], [NC]], [[A, NC]]),
    ("分子计数，排除以下任一条件：zone=A 或 mode=C。", [[NA, NC]], [[NA], [C]]),
    ("分子只计 !(zone=A 或 mode=C)。", [[NA, NC]], [[A], [C]]),
    ("分子只计 zone=A 或 not (mode=C 且 mass>=4)。", [[A], [NC], [L]], [[A], [NC, L]]),
    ("分子计数，除 zone=A 之外均纳入。", [[NA]], [[A]]),
])
def test_exclusions_bind_to_their_explicit_extent(text, correct, wrong):
    checked = review(text, correct)
    assert not checked.gaps, (checked.gaps, checked.needs)
    assert review(text, wrong).gaps


def test_only_current_assertions_can_supply_the_source_even_inside_a_single_sentence():
    text = "假设分子 zone=B，当前分子 zone=A，历史实现分子 mode=C。"
    checked = review(text, [[A]])
    assert not checked.gaps
    assert [n.force for n in checked.needs if n.kind == "test"] == ["hypothesis", "rule", "history"]
    assert review(text, [[B]]).gaps
    assert review(text, [[C]]).gaps
    assert review(text, [[A, B]]).gaps


def test_an_oversized_product_yields_a_gap_instead_of_a_partial_dnf():
    text = "分子仅计 " + " 且 ".join(["(zone=A 或 mode=C)"]*6) + "。"
    checked = review(text, [[A], [C]])
    assert any(gap["kind"] == "structure" for gap in checked.gaps)


def test_heading_force_and_input_scope_cross_one_explicit_line_boundary():
    text = "旧版假设：\n分子只计 zone=B。\n分子：\nzone=A。\n分母：\nmode=C。"
    checked = review(text, [[A]], right=[[C]])
    assert not checked.gaps, checked.gaps
    assert review(text, [[B]], right=[[C]]).gaps
    assert review(text, [[C]], right=[[A]]).gaps
    assert not review("分子 zone=B，仅为假设。现行分子 zone=A。", [[A]]).gaps


def test_restricted_occurrences_remain_auditable_without_becoming_live_support():
    text = "旧版分子排除 (zone=A 或 mode=C)。现行分子只计 mass>=4。"
    checked = review(text, [[G]])
    assert not checked.gaps
    archived = [item["condition"] for item in checked.restricted if "condition" in item]
    assert [checked.book.read(row["ref"]) for row in archived] == ["zone=A", "mode=C"]
    assert all(row["negated"] and row["force"] == "history" for row in archived)
    assert [row["slot"] for row in checked.claims[0]["conditions"]] == ["left.mass"]


@pytest.mark.parametrize("actual,word", [
    ([[G], [N]], "放宽"), ([[G, P]], "未知"), ([[t("mass", "gt", 4)]], "收紧"), ([[L]], "多计又漏计"),
])
def test_gap_explains_the_direction_at_the_affected_input(actual, word):
    checked = review("分子只计 mass>=4。", actual)
    gap, = checked.gaps
    assert gap["slot"] == "left.mass" and gap["variant"] == 0
    assert word in gap["problem"] and "mass>=4" in checked.book.read(gap["ref"])


def test_a_new_reduction_does_not_inherit_the_population_heading():
    text = "总体只计 mode=C，计数只纳入 zone=A。"
    assert not review(text, [[A]], pop=[[C]]).gaps
    assert review(text, [], pop=[[C, A]]).gaps
    assert review(text, [[A]], pop=[[C]], right=[]).gaps


def test_independent_choices_are_composed_but_the_final_connective_is_still_proved():
    text = "第一输入按 mass<4 还是 mass>=4 待定。第一输入 zone=A 还是 zone=B 待定。"
    for bound in (G, L):
        for member in (A, B):
            result = review(text, [[member, bound]])
            assert not result.gaps, result.gaps
            assert len(result.claims[0]["conditions"]) == 2
    for expr in ([[A]], [[G], [A]], [[G, A, B]], [[G], [L, B]]):
        assert review(text, expr).gaps
