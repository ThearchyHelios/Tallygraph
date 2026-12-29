"""Three-valued execution and structured corrections on the original paired examples."""
from itertools import product
import json
from types import SimpleNamespace

import pytest

from app.tally.contracts import Refusal, digest
from app.tally.host import agent, learn_consequences
from app.tally.tse import qualified
from app.tally.tsm import predicates
from app.tally.tsm.knowledge import Test as Predicate
from tests.tally_logic_samples import (
    Example, atom, both, cite, claim, compare, differences, direction, distinguish,
    either, exercise, inverse, occurrences, plan, supplement,
)


@pytest.fixture(params=[("shelf", "format_id", "pages", "open", "audio", 80),
                        ("plot", "phase", "heat", "south", "bud", 17)], ids=["library", "greenhouse"])
def case(request):
    x, y, z, p, q, k = request.param
    columns = {x: "TEXT", y: "TEXT", z: "INTEGER", "stamp": "DATE", "serial": "TEXT"}
    return SimpleNamespace(
        x=x, y=y, z=z, k=k, a=f"{x}={p}", b=f"{y}={q}", c=f"{z}>={k}",
        A=atom(x, "eq", p), B=atom(y, "eq", q), C=atom(z, "ge", k),
        NA=atom(x, "ne", p), NB=atom(y, "ne", q), NC=atom(z, "lt", k),
        tables={"facts": dict(table="facts", columns=columns, snapshot_id="local")})


def groups(case, spec):
    # Only the small, typed fixture notation is decoded here. Source prose is opaque.
    return [[getattr(case, n) for n in branch.split()] for branch in spec.split("|")]


def subject(case, source, good, bad):
    text = source.format(**vars(case))
    oracle = source.expression(case)
    exercise(text, oracle, groups(case, good), groups(case, bad), case=case)
    # A single textual condition can occur multiple times after distribution.
    terms = {term["field"]: term for branch in predicates.normalize(oracle) for term in branch}
    words = sorted([x for x in (case.a, case.b, case.c) if x in text], key=text.index)
    fields = {case.a: case.x, case.b: case.y, case.c: case.z}
    refs = [claim(text, terms[fields[word]], word) for word in words]
    result = plan(text, oracle, case=case, claims=refs)
    rows = result["grounding"]["claims"]
    assert cite(text, [(r["start"], r["quote"]) for r in rows]) == words
    assert {row["slot"] for row in rows} == {"left." + field for field in terms}


def compare_revision(case, text, prior, requested, good, wrong):
    change = f"{case.z}>={case.k + 1}"
    answer = "分子改为 " + change
    earlier = plan(text, prior, case=case)
    current = supplement(earlier, answer, "left." + case.z)
    assert current["answers"][0]["response"] == answer
    assert cite(answer, [(answer.index(change), change)]) == [change]
    expected = plan(text, requested, case=case)
    suggested = plan(text, good, case=case)
    assert not differences(expected, suggested)
    assert compare(case.tables["facts"]["columns"], requested, good) == ["equal"]
    distinguish(earlier, suggested)
    for bad in wrong:
        distinguish(expected, plan(text, bad, case=case))
        assert compare(case.tables["facts"]["columns"], requested, bad) != ["equal"]
    return earlier, current, expected


@pytest.mark.parametrize("source,good,bad", [
    (Example("分子排除满足 {a} 或 {b} 的记录。", lambda c: inverse(either(c.A, c.B))), "NA NB", "NA|B"),
    (Example("分子剔除同时满足 {a} 且 {b} 的对象。", lambda c: inverse(both(c.A, c.B))), "NA|NB", "NA B"),
    (Example("分子仅计非 {a} 且 {b}。", lambda c: both(inverse(c.A), c.B)), "NA B", "NA|NB"),
    (Example("分子仅计 {a} 且 {b} 除外。", lambda c: both(c.A, inverse(c.B))), "A NB", "NA|NB"),
    (Example("分子计数，{a} 或 {b} 均不计入。", lambda c: inverse(either(c.A, c.B))), "NA NB", "A|NB"),
    (Example("分子计数，满足 {a} 且 {b} 者不纳入。", lambda c: inverse(both(c.A, c.B))), "NA|NB", "A NB"),
    (Example("分子计数，排除任一条件成立的行：{a}，{b}，{c}。", lambda c: inverse(either(c.A, c.B, c.C))), "NA NB NC", "NA B C"),
    (Example("分子计数，同时满足以下条件：{a}、{b}、{c}。", lambda c: both(c.A, c.B, c.C)), "A B C", "A|B|C"),
    (Example("分子满足任一条件：{a}，{b}，{c}。", lambda c: either(c.A, c.B, c.C)), "A|B|C", "A B C"),
    (Example("分子只计 {a} 或 {b}，但排除 {c}。", lambda c: both(either(c.A, c.B), inverse(c.C))), "NC B|A NC", "A|B NC"),
    (Example("分子只计 {a} 或 {b} 但排除 {c}。", lambda c: both(either(c.A, c.B), inverse(c.C))), "A NC|B NC", "A|B NC"),
    (Example("分子只计 {c} 但排除满足 {a} 或 {b} 的对象。", lambda c: both(c.C, inverse(either(c.A, c.B)))), "C NB NA", "C NA|B"),
    (Example("分子仅计 {c}，但 {a} 或 {b} 的记录除外。", lambda c: both(c.C, inverse(either(c.A, c.B)))), "C NA NB", "C A|C NB"),
    (Example("分子仅计 {c}，但排除 ({a} 且非 {b})。", lambda c: both(c.C, inverse(both(c.A, inverse(c.B))))), "C B|NA C", "C NA B"),
    (Example("分子仅计 {c} 或 (非 {a} 且 {b})。", lambda c: either(c.C, both(inverse(c.A), c.B))), "NA B|C", "NA C|B"),
    (Example("分子只计非（{a} 或 ({b} 且非 {c})）。", lambda c: inverse(either(c.A, both(c.B, inverse(c.C))))), "NA NB|NA C", "NA NB C"),
    (Example("分子要求 ({a} 或 {b})，其中 {c} 除外。", lambda c: both(either(c.A, c.B), inverse(c.C))), "A NC|B NC", "A|B NC"),
    (Example("分子排除 {a} 且排除 {b}。", lambda c: both(inverse(c.A), inverse(c.B))), "NA NB", "NA|NB"),
    (Example("分子只计 {a} 或 非 {b}。", lambda c: either(c.A, inverse(c.B))), "A|NB", "A|B"),
    (Example("Numerator excludes rows satisfying {a} or {b}.", lambda c: inverse(either(c.A, c.B))), "NA NB", "NA|B"),
    (Example("Numerator must satisfy {c} except ({a} or {b}).", lambda c: both(c.C, inverse(either(c.A, c.B)))), "C NB NA", "C NA|B"),
])
def test_group_subject_local_operand_and_exception(case, source, good, bad):
    subject(case, source, good, bad)


@pytest.mark.parametrize("source,mutant", [
    (Example("分子排除满足 {a} 或 {b} 的记录。", lambda c: inverse(either(c.A, c.B))), lambda c: [[c.NA], [c.B]]),
    (Example("分子计数，{a} 或 {b} 均不计入。", lambda c: inverse(either(c.A, c.B))), lambda c: [[c.A], [c.NB]]),
    (Example("分子计数，排除任一条件成立的行：{a}，{b}，{c}。", lambda c: inverse(either(c.A, c.B, c.C))), lambda c: [[c.NA, c.B, c.C]]),
    (Example("分子满足任一条件：{a}，{b}，{c}。", lambda c: either(c.A, c.B, c.C)), lambda c: [[c.A, c.B, c.C]]),
    (Example("分子计数，满足 {a} 且 {b} 者不纳入。", lambda c: inverse(both(c.A, c.B))), lambda c: [[c.A, c.NB]]),
])
def test_wrong_subject_never_passes_review(case, source, mutant):
    text = source.format(**vars(case))
    reference = source.expression(case)
    exercise(text, reference, predicates.normalize(reference), mutant(case), case=case)


@pytest.mark.parametrize("source", [
    Example("分子计数，{a} 且 {b} 或 {c}。", lambda c: (either(both(c.A, c.B), c.C), both(c.A, either(c.B, c.C)))),
    Example("分子只计 {a}，或者不明列=1。", lambda c: (None, either(c.A, atom("不明列", "eq", 1)))),
    Example("分子只计 ({a} 或 {b}）。", lambda c: (None, {"any": [c.A, c.B], "unclosed": True})),
    Example("分子只计 {a} 且未列字段等于'Y'。", lambda c: (None, both(c.A, atom("未列字段", "eq", "Y")))),
    Example("分子只计 {a} 除非 {b}。", lambda c: (None, {"unless": [c.A, c.B]})),
    Example("分子计数，至少满足以下两项之一：{a}、{b}、{c}。",
            lambda c: (either(c.A, c.B, c.C), either(both(c.A, c.B), both(c.A, c.C), both(c.B, c.C)))),
])
def test_unproved_structure_is_not_completed_from_candidate(case, source):
    text = source.format(**vars(case))
    assert cite(text, [(0, text)]) == [text]
    options = ([], [[case.A]], [[case.A, case.B, case.C]], [[case.A], [case.B], [case.C]])
    for expr in options:
        state = plan(text, expr, case=case)
        assert state["proposal"]["variants"][0]["left"]["where"] == expr
    variants = plan(text, *options, case=case)["proposal"]["variants"]
    choices = learn_consequences.compare(variants, scope="sample", fingerprint=digest(variants), feedback=None)
    assert choices and all(item["status"] == "unknown" for item in choices)
    one, other = source.expression(case)
    if one is None:
        with pytest.raises(agent.Repair):
            plan(text, other, case=case)
    else:
        distinguish(plan(text, one, case=case), plan(text, other, case=case))
        assert compare(case.tables["facts"]["columns"], one, other) != ["equal"]


def test_independent_same_field_boundaries_do_not_overwrite_each_other(case):
    c = case
    upper = atom(c.z, "lt", c.k + 4)
    text = f"分子按 {c.c} 还是 {c.z}>{c.k} 待定。分子按 {c.z}<{c.k+4} 还是 {c.z}<={c.k+4} 待定。"
    bounds = [c.C, atom(c.z, "gt", c.k)], [upper, atom(c.z, "le", c.k + 4)]
    options = [[[lo, hi]] for lo, hi in product(*bounds)]
    variants = plan(text, *options, case=c)["proposal"]["variants"]
    choices = learn_consequences.compare(variants, scope="sample", fingerprint=digest(variants), feedback=None)
    assert {d["position"] for d in choices} == {"left.any[0].all[0]", "left.any[0].all[1]"}
    assert all(not d["missing"] and len(d["comparisons"]) == 2 and d["status"] == "unknown" for d in choices)
    valid = plan(text, [[upper, c.C]], case=c, claims=[claim(text, c.C, c.c), claim(text, upper, f"{c.z}<{c.k+4}")])
    assert len(valid["grounding"]["claims"]) == len(occurrences(valid)) == 2
    for bad in ([[upper]], [[c.C]], [[upper], [c.C]]):
        exercise(text, both(c.C, upper), [[upper, c.C]], bad, case=c)


def test_typed_boundary_expansion_and_null_sensitive_rejection(case):
    c = case
    text = f"分子须满足 {c.c}。"
    exact = [[atom(c.z, "gt", c.k)], [atom(c.z, "eq", c.k)]]
    columns = c.tables["facts"]["columns"]
    assert compare(columns, c.C, exact) == ["equal"]
    for where, word in [([[c.C], [atom(c.z, "is_null")]], "放宽"),
                        ([[atom(c.z, "gt", c.k)]], "收紧"),
                        ([[c.NC]], "多计又漏计"),
                        ([[c.C, atom(c.z, "present")]], "未知")]:
        verdict, = compare(columns, c.C, where)
        assert {"wider": "放宽", "narrower": "收紧", "different": "多计又漏计", "unknown": "未知"}[verdict] == word
        distinguish(plan(text, exact, case=c), plan(text, where, case=c))


def test_unsupported_operator_cannot_hide_in_absorbed_branch(case):
    c = case
    text = f"分子计入 {c.a} 且 {c.c}。"
    valid = [[c.C, c.A]]
    reference = plan(text, valid, case=c)
    for extra in (c.NC, c.NA, atom(c.z, "is_null")):
        expanded = valid + [[c.C, c.A, extra]]
        assert compare(c.tables["facts"]["columns"], both(c.A, c.C), expanded) == ["equal"]
        result = plan(text, expanded, case=c)
        distinguish(reference, result)
        assert occurrences(result)[-1] == ("left.any[1].all[2]", extra)
        with pytest.raises(agent.Repair):
            plan(text, valid, case=c, claims=[claim(text, extra, c.c)])


def test_roles_and_citations_are_bound_before_distribution(case):
    c = case
    text = f"总体要求 {c.c}。分子要求 {c.a}。分母排除满足 {c.a} 或 {c.b} 的记录。"
    yes = dict(right=[[c.NB, c.NA]], pop=[[c.C]], case=c)
    refs = [claim(text, c.C, c.c, role="population"), claim(text, c.A, c.a),
            claim(text, c.NA, c.a, role="right", start=text.rindex(c.a), negated=True),
            claim(text, c.NB, c.b, role="right", negated=True)]
    result = plan(text, [[c.A]], claims=refs, **yes)
    uses = result["grounding"]["claims"]
    assert [u["slot"] for u in uses] == ["population."+c.z, "left."+c.x, "right."+c.x, "right."+c.y]
    assert [u["kind"] == "exception" for u in uses] == [False, False, True, True]
    assert uses[1]["start"] != uses[2]["start"]
    assert cite(text, [(u["start"], u["quote"]) for u in uses]) == [c.c, c.a, c.a, c.b]
    misplaced = refs[:2] + [claim(text, c.NA, "分子要求 " + c.a, role="right", negated=True), refs[-1]]
    misplaced_plan = plan(text, [[c.A]], claims=misplaced, basis={"right."+c.x: "分子要求 "+c.a}, **yes)
    distinguish(result, misplaced_plan, path="grounding.claims")
    distinguish(result, plan(text, [[c.C, c.A]], right=[[c.C, c.NA, c.NB]], case=c), path="variants[0].population")
    swapped = plan(text, [[c.NB, c.NA]], right=[[c.A]], pop=[[c.C]], case=c)
    distinguish(result, swapped)
    distinguish(result, swapped, path="variants[0].right")


def test_correction_replaces_only_the_authorized_disjunct_after_serialization(case):
    c = case
    text = f"分子计入 ({c.a} 且 {c.c}) 或 ({c.b} 且 {c.z}<{c.k})。"
    new = atom(c.z, "ge", c.k + 1)
    prior = [[c.A, c.C], [c.B, c.NC]]
    requested = either(both(c.A, new), both(c.B, c.NC))
    wrong = ([[new, c.B], [c.NC, c.A]], [[new, c.A]], [[c.A, new], [c.B, c.NC, new]])
    original, current, revised = compare_revision(c, text, prior, requested, [[c.B, c.NC], [new, c.A]], wrong)
    assert json.loads(json.dumps(original["proposal"])) == current["proposal"]
    before, after = dict(occurrences(original)), dict(occurrences(revised))
    assert [key for key in before if before[key] != after[key]] == ["left.any[0].all[1]"]
    assert [value for _, value in occurrences(revised)] == [c.A, new, c.B, c.NC]
    answer = current["answers"][0]["response"]
    old_words = [c.a, c.c, c.b, f"{c.z}<{c.k}"]
    words = cite(text, [(text.index(w), w) for w in old_words])
    change = f"{c.z}>={c.k+1}"
    words[1], = cite(answer, [(answer.index(change), change)])
    assert words == [c.a, change, c.b, f"{c.z}<{c.k}"]
    assert [path for path, _ in occurrences(revised)] == [
        "left.any[0].all[0]", "left.any[0].all[1]", "left.any[1].all[0]", "left.any[1].all[1]"]


def test_independent_rank_truth_including_unknown_and_off_diagonal_witnesses(case):
    """Use 0 < 1 < 2 for False, Unknown, True, independent of TSM logic."""
    c = case
    text = f"分子只计非（{c.a} 或 ({c.b} 且非 {c.c})）。"
    correct = [[c.NA, c.NB], [c.C, c.NA]]
    oracle = inverse(either(c.A, both(c.B, inverse(c.C))))
    source = plan(text, oracle, case=c)["proposal"]["variants"][0]["left"]["where"]
    columns = c.tables["facts"]["columns"]
    domains = {k: predicates.domain(v) for k, v in columns.items()}
    probes = list(product(range(3), repeat=3))
    rows = [{c.x: ("other", None, c.A["values"][0])[a], c.y: ("other", None, c.B["values"][0])[b],
             c.z: (c.k-1, None, c.k)[v]} for a, b, v in probes]
    reference = [2 - max(a, min(b, 2-v)) for a, b, v in probes]

    def trial(expr):
        tests = [[Predicate.model_validate(t) for t in branch] for branch in expr]
        results = []
        for row in rows:
            try:
                results.append(2 if qualified.matches(tests, row, domains) else 0)
            except Refusal as exc:
                assert exc.code == "unknown_membership"
                results.append(1)
        return results

    assert len(rows) == 27 and trial(source) == reference
    for expr, verdict in [(correct, "equal"), ([[c.NA]], "wider"), ([[c.NA, c.NB, c.C]], "narrower"),
                          ([[c.A, c.NB], [c.A, c.C]], "different"),
                          ([row + [atom(c.x, "present")] for row in correct], "unknown")]:
        observed = trial(expr)
        assert direction(reference, observed) == verdict
        assert compare(columns, oracle, expr) == [verdict]
        diff = differences(plan(text, correct, case=c), plan(text, expr, case=c))
        assert (not diff) == (verdict == "equal")


@pytest.mark.parametrize("source,good,bad", [
    (Example("分子仅计不满足 {a} 或 {b} 的记录。", lambda c: inverse(either(c.A, c.B))), "NA NB", "NA|B"),
    (Example("分子仅计不同时满足 {a} 和 {b} 的行。", lambda c: inverse(both(c.A, c.B))), "NA|NB", "A B"),
    (Example("分子排除满足 ({a} 或 {b}) 且 {c} 的记录。", lambda c: inverse(both(either(c.A, c.B), c.C))), "NA NB|NC", "NA NB C"),
    (Example("分子计数，{a}、{b} 中任一成立的记录不计。", lambda c: inverse(either(c.A, c.B))), "NA NB", "NA|NB"),
    (Example("分子计数，满足 {a} 或 {b} 的记录，不计入。", lambda c: inverse(either(c.A, c.B))), "NA NB", "A|B"),
    (Example("分子只计 {a} 或 {b} 但 {c} 除外。", lambda c: both(either(c.A, c.B), inverse(c.C))), "A NC|B NC", "A|B NC"),
    (Example("分子计数，排除 {a}，但 {b} 除外。", lambda c: inverse(both(c.A, inverse(c.B)))), "NA|B", "NA NB"),
    (Example("分子计数，排除 ({a} 或 {b})，但 {c} 除外。", lambda c: inverse(both(either(c.A, c.B), inverse(c.C)))), "NA NB|C", "NA NB NC"),
    (Example("分子只计 ({a} 或 {b}) 但 {c} 除外。", lambda c: both(either(c.A, c.B), inverse(c.C))), "A NC|B NC", "A|B NC"),
    (Example("分子仅计 {a} 或非{b}。", lambda c: either(c.A, inverse(c.B))), "A|NB", "A|B"),
])
def test_explicit_scope_in_a_subject_or_an_exception(case, source, good, bad):
    subject(case, source, good, bad)


def test_a_repeated_prior_atom_does_not_authorize_guessing_an_edit_location(case):
    c = case
    text = f"分子只计 ({c.a} 且 {c.c}) 或 ({c.b} 且 {c.c})。"
    old = [[c.A, c.C], [c.B, c.C]]
    refs = [claim(text, c.C, c.c, branch=1), claim(text, c.C, c.c, start=text.rindex(c.c), branch=2)]
    prior = plan(text, old, case=c, claims=refs)
    assert refs[0]["start"] != refs[1]["start"]
    assert cite(text, [(r["start"], r["quote"]) for r in prior["grounding"]["claims"]]) == [c.c, c.c]
    new = atom(c.z, "ge", c.k + 1)
    unchanged = supplement(prior, f"分子改为 {c.z}>={c.k+1}", "left." + c.z)
    for expr in ([[c.A, new], [c.B, c.C]], [[c.A, new], [c.B, new]]):
        suggestion = plan(text, expr, case=c)
        distinguish(unchanged, suggestion)
        assert compare(c.tables["facts"]["columns"], old, expr) == ["narrower"]
    assert unchanged["proposal"]["variants"][0]["left"]["where"] == old


def test_single_source_occurrence_distributed_over_two_branches_can_be_revised(case):
    c = case
    text = f"分子只计 ({c.a} 或 {c.b}) 且 {c.c}。"
    new = atom(c.z, "ge", c.k + 1)
    old = both(either(c.A, c.B), c.C)
    requested = both(either(c.A, c.B), new)
    original, current, revised = compare_revision(c, text, old, requested, [[new, c.B], [new, c.A]],
                                                  ([[new, c.A], [c.B, c.C]],))
    assert text.count(c.c) == 1
    before, after = dict(occurrences(original)), dict(occurrences(revised))
    affected = [key for key in before if before[key] != after[key]]
    assert affected == ["left.any[0].all[1]", "left.any[1].all[1]"]
    assert all(before[key] == c.C and after[key] == new for key in affected)
    answer = current["answers"][0]["response"]
    changed = f"{c.z}>={c.k+1}"
    assert cite(text, [(text.index(c.c), c.c)]) == [c.c]
    assert cite(answer, [(answer.index(changed), changed)]) == [changed]


def test_reversed_range_preserves_exact_occurrences_and_both_endpoints(case):
    c = case
    upper = atom(c.z, "lt", c.k+3)
    samples = [(f"分子仅计 {c.k} <= {c.z} < {c.k+3}。", f"{c.k} <= {c.z}", f"{c.z} < {c.k+3}"),
               (f"分子仅计 {c.k+3} > {c.z} ≥ {c.k}。", f"{c.z} ≥ {c.k}", f"{c.k+3} > {c.z}")]
    for text, lower_text, upper_text in samples:
        good = [[upper, c.C]]
        result = plan(text, good, case=c, claims=[claim(text, c.C, lower_text), claim(text, upper, upper_text)])
        spans = cite(text, [(r["start"], r["quote"]) for r in result["grounding"]["claims"]])
        assert len(set(spans)) == 2 and all(c.z in span for span in spans)
        for bad in ([[upper]], [[upper, atom(c.z, "gt", c.k)]]):
            exercise(text, both(c.C, upper), good, bad, case=c)
    uncertain = f"分子仅计 {c.c} 且 <{c.k+3} 或 {c.a}。"
    distinguish(plan(uncertain, [[c.C], [c.A]], case=c), plan(uncertain, [[c.C, upper], [c.A]], case=c))


def test_approved_definition_supplies_the_unchanged_branch_when_quote_is_short(case):
    c = case
    text = "计算记录数。分子计数。"
    prior = [[c.A, c.C], [c.B, c.NC]]
    update = atom(c.z, "ge", c.k + 1)
    expected = either(both(c.A, update), both(c.B, c.NC))
    wrong = ([[update]], [[update, c.A]], [[c.A, c.NC], [update, c.B]], [[c.B, c.NC], [c.A, c.C]])
    original, current, proposed = compare_revision(c, text, prior, expected, [[c.B, c.NC], [update, c.A]], wrong)
    # Reuse the *shape* of the supplied previous rule. No historical approval is asserted.
    base = json.loads(json.dumps(original["proposal"]))
    base["rule"], = base.pop("variants")
    assert base["rule"]["left"]["where"][1] == proposed["proposal"]["variants"][0]["left"]["where"][1]
    assert current["materials"] == text and current["answers"][0]["scope"] == "left." + c.z
    assert cite(text, [(0, text)]) == [text]
    assert all(quote not in text for quote in (c.a, c.b, c.c))
    with pytest.raises(agent.Repair):
        plan(text, expected, case=c, claims=[claim(text, c.B, c.b, start=0)])
