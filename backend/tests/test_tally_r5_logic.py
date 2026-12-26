"""Source checks exercise the public review path with normalized TSM proposals."""
from copy import deepcopy
from itertools import product
import json
from types import SimpleNamespace

import pytest

from app.tally.contracts import Refusal
from app.tally.host.learn_knowledge import Knowledge
from app.tally.host.learn_logic import relation
from app.tally.host.learn_review import Review
from app.tally.host.learn_sources import Sources
from app.tally.tse import qualified
from app.tally.tsm import predicates
from app.tally.tsm.knowledge import Proposal, Test as Predicate


def atom(name, op, *values):
    return dict(field=name, op=op, values=list(values))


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


def proposal(text, left, right=None, population=None):
    def count(expr):
        return dict(op="count", field=None, where=expr)

    rule = dict(quote=text, meaning="计数", population=population or [], left=count(left),
                right=count(right) if right is not None else None)
    return Proposal(name="记录数", unit="", fact=dict(table="facts", keys=["serial"], day="stamp"),
                    axes={}, variants=[rule]).wire()


def check(case, text, left, *, right=None, population=None, earlier=None, answer=None, basis=None, book_type=Sources):
    state = dict(object="count", zone="UTC", materials=text, tables=case.tables)
    incoming = {}
    revision = 1
    if earlier:
        state.update(earlier)
        incoming = dict(response=answer, answer_kind="correction", scope="left." + case.z, issue_id="")
        state["materials"] += "\n业务方补充或纠正（最新）：" + answer
        revision += 1
    book = book_type(state)
    turn = SimpleNamespace(revision=revision, uid="local", actor="author", incoming=incoming)
    memory = Knowledge(state, turn, book)
    review = Review(book, memory)
    review.discover([])
    rule = proposal(text, left, right, population)
    review.check(dict(proposal=rule, locations=[book.cite(text)[:2]]),
                 {k: book.cite(v) for k, v in (basis or {}).items()})
    return review, rule


@pytest.mark.parametrize("source,good,bad", [
    ("分子排除满足 {a} 或 {b} 的记录。", "NA NB", "NA|B"),
    ("分子剔除同时满足 {a} 且 {b} 的对象。", "NA|NB", "NA B"),
    ("分子仅计非 {a} 且 {b}。", "NA B", "NA|NB"),
    ("分子仅计 {a} 且 {b} 除外。", "A NB", "NA|NB"),
    ("分子计数，{a} 或 {b} 均不计入。", "NA NB", "A|NB"),
    ("分子计数，满足 {a} 且 {b} 者不纳入。", "NA|NB", "A NB"),
    ("分子计数，排除任一条件成立的行：{a}，{b}，{c}。", "NA NB NC", "NA B C"),
    ("分子计数，同时满足以下条件：{a}、{b}、{c}。", "A B C", "A|B|C"),
    ("分子满足任一条件：{a}，{b}，{c}。", "A|B|C", "A B C"),
    ("分子只计 {a} 或 {b}，但排除 {c}。", "NC B|A NC", "A|B NC"),
    ("分子只计 {a} 或 {b} 但排除 {c}。", "A NC|B NC", "A|B NC"),
    ("分子只计 {c} 但排除满足 {a} 或 {b} 的对象。", "C NB NA", "C NA|B"),
    ("分子仅计 {c}，但 {a} 或 {b} 的记录除外。", "C NA NB", "C A|C NB"),
    ("分子仅计 {c}，但排除 ({a} 且非 {b})。", "C B|NA C", "C NA B"),
    ("分子仅计 {c} 或 (非 {a} 且 {b})。", "NA B|C", "NA C|B"),
    ("分子只计非（{a} 或 ({b} 且非 {c})）。", "NA NB|NA C", "NA NB C"),
    ("分子要求 ({a} 或 {b})，其中 {c} 除外。", "A NC|B NC", "A|B NC"),
    ("分子排除 {a} 且排除 {b}。", "NA NB", "NA|NB"),
    ("分子只计 {a} 或 非 {b}。", "A|NB", "A|B"),
    ("Numerator excludes rows satisfying {a} or {b}.", "NA NB", "NA|B"),
    ("Numerator must satisfy {c} except ({a} or {b}).", "C NB NA", "C NA|B"),
])
def test_group_subject_local_operand_and_exception(case, source, good, bad):
    text = source.format(**vars(case))

    def inspect(names):
        expr = [[getattr(case, n) for n in branch.split()] for branch in names.split("|")]
        return check(case, text, expr)[0]

    result = inspect(good)
    assert not result.gaps, (text, result.gaps)
    assert inspect(bad).gaps
    refs = [c["ref"] for c in result.claims[0]["conditions"]]
    assert [result.book.read(ref) for ref in refs] == sorted(
        [a for a in (case.a, case.b, case.c) if a in text], key=text.index)


@pytest.mark.parametrize("source,mutant", [
    ("分子排除满足 {a} 或 {b} 的记录。", lambda c: [[c.NA], [c.B]]),
    ("分子计数，{a} 或 {b} 均不计入。", lambda c: [[c.A], [c.NB]]),
    ("分子计数，排除任一条件成立的行：{a}，{b}，{c}。", lambda c: [[c.NA, c.B, c.C]]),
    ("分子满足任一条件：{a}，{b}，{c}。", lambda c: [[c.A, c.B, c.C]]),
    ("分子计数，满足 {a} 且 {b} 者不纳入。", lambda c: [[c.A, c.NB]]),
])
def test_wrong_subject_never_passes_review(case, source, mutant):
    result, _ = check(case, source.format(**vars(case)), mutant(case))
    assert any(g["kind"] == "logic" for g in result.gaps)


@pytest.mark.parametrize("source", [
    "分子计数，{a} 且 {b} 或 {c}。",
    "分子只计 {a}，或者不明列=1。",
    "分子只计 ({a} 或 {b}）。",
    "分子只计 {a} 且未列字段等于'Y'。",
    "分子只计 {a} 除非 {b}。",
    "分子计数，至少满足以下两项之一：{a}、{b}、{c}。",
])
def test_unproved_structure_is_not_completed_from_candidate(case, source):
    text = source.format(**vars(case))
    for expr in ([], [[case.A]], [[case.A, case.B, case.C]], [[case.A], [case.B], [case.C]]):
        result, _ = check(case, text, expr)
        assert result.gaps, (text, expr)


def test_independent_same_field_boundaries_do_not_overwrite_each_other(case):
    c = case
    upper = atom(c.z, "lt", c.k + 4)
    text = f"分子按 {c.c} 还是 {c.z}>{c.k} 待定。分子按 {c.z}<{c.k+4} 还是 {c.z}<={c.k+4} 待定。"
    valid, _ = check(c, text, [[upper, c.C]])
    assert not valid.gaps
    assert len(valid.claims[0]["conditions"]) == 2
    for bad in ([[upper]], [[c.C]], [[upper], [c.C]]):
        assert check(c, text, bad)[0].gaps


def test_typed_boundary_expansion_and_null_sensitive_rejection(case):
    c = case
    text = f"分子须满足 {c.c}。"
    exact = [[atom(c.z, "gt", c.k)], [atom(c.z, "eq", c.k)]]
    assert not check(c, text, exact)[0].gaps
    for where, word in [([[c.C], [atom(c.z, "is_null")]], "放宽"),
                        ([[atom(c.z, "gt", c.k)]], "收紧"),
                        ([[c.NC]], "多计又漏计"),
                        ([[c.C, atom(c.z, "present")]], "未知")]:
        gap, = check(c, text, where)[0].gaps
        assert gap["kind"] == "logic" and word in gap["problem"]


def test_unsupported_operator_cannot_hide_in_absorbed_branch(case):
    c = case
    text = f"分子计入 {c.a} 且 {c.c}。"
    valid = [[c.C, c.A]]
    for extra in (c.NC, c.NA, atom(c.z, "is_null")):
        result, _ = check(c, text, valid + [[c.C, c.A, extra]])
        assert any(g["kind"] == "support" for g in result.gaps)


def test_roles_and_citations_are_bound_before_distribution(case):
    c = case
    text = f"总体要求 {c.c}。分子要求 {c.a}。分母排除满足 {c.a} 或 {c.b} 的记录。"
    yes = dict(right=[[c.NB, c.NA]], population=[[c.C]])
    result, _ = check(c, text, [[c.A]], **yes)
    assert not result.gaps
    uses = result.claims[0]["conditions"]
    assert [u["slot"] for u in uses] == ["population."+c.z, "left."+c.x, "right."+c.x, "right."+c.y]
    assert [u["negated"] for u in uses] == [False, False, True, True]
    assert uses[1]["ref"] != uses[2]["ref"]
    assert check(c, text, [[c.A]], basis={"right."+c.x: "分子要求 "+c.a}, **yes)[0].gaps
    assert check(c, text, [[c.C, c.A]], right=[[c.C, c.NA, c.NB]])[0].gaps
    assert check(c, text, [[c.NB, c.NA]], right=[[c.A]], population=[[c.C]])[0].gaps


def test_correction_replaces_only_the_authorized_disjunct_after_serialization(case):
    c = case
    text = f"分子计入 ({c.a} 且 {c.c}) 或 ({c.b} 且 {c.z}<{c.k})。"
    result, plan = check(c, text, [[c.A, c.C], [c.B, c.NC]])
    assert not result.gaps
    saved = dict(proposal=plan, progress={}, question="")
    result.memory.save(saved, result)
    earlier = json.loads(json.dumps(saved))
    answer = f"分子改为 {c.z}>={c.k+1}"
    new = atom(c.z, "ge", c.k + 1)

    def revise(expr):
        return check(c, text, expr, earlier=deepcopy(earlier), answer=answer)

    valid, proposal = revise([[c.B, c.NC], [new, c.A]])
    assert valid.memory.new["state"] == "correction"
    assert not valid.memory.protect(proposal)
    assert not valid.gaps
    refs = valid.claims[0]["conditions"]
    assert [valid.book.read(r["ref"]) for r in refs] == [c.a, f"{c.z}>={c.k+1}", c.b, f"{c.z}<{c.k}"]
    assert [r["branch"] for r in refs] == [[0], [0], [1], [1]]
    assert [r["path"] for r in refs][1] == ["any", 0, "all", 1]
    for bad in ([[new, c.B], [c.NC, c.A]], [[new, c.A]], [[c.A, new], [c.B, c.NC, new]]):
        assert revise(bad)[0].gaps


def test_independent_rank_truth_including_unknown_and_off_diagonal_witnesses(case):
    """Use 0 < 1 < 2 for False, Unknown, True, independent of TSM logic."""
    c = case
    text = f"分子只计非（{c.a} 或 ({c.b} 且非 {c.c})）。"
    correct = [[c.NA, c.NB], [c.C, c.NA]]
    review, _ = check(c, text, correct)
    assert not review.gaps
    source = next(n.logic for n in review.needs if n.kind == "test").groups()
    domains = {k: predicates.domain(v) for k, v in c.tables["facts"]["columns"].items()}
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

    assert trial(source) == reference
    for expr, verdict in [(correct, "equal"), ([[c.NA]], "wider"), ([[c.NA, c.NB, c.C]], "narrower"),
                          ([[c.A, c.NB], [c.A, c.C]], "different"),
                          ([row + [atom(c.x, "present")] for row in correct], "unknown")]:
        observed = trial(expr)
        gain = any(y == 2 and x != y for x, y in zip(reference, observed))
        loss = any(x == 2 and y != x for x, y in zip(reference, observed))
        independent = ("different" if gain and loss else "wider" if gain else "narrower" if loss else
                       "equal" if observed == reference else "unknown")
        assert independent == verdict == relation(source, expr, domains)
        assert (not check(c, text, expr)[0].gaps) == (verdict == "equal")


@pytest.mark.parametrize("source,good,bad", [
    ("分子仅计不满足 {a} 或 {b} 的记录。", "NA NB", "NA|B"),
    ("分子仅计不同时满足 {a} 和 {b} 的行。", "NA|NB", "A B"),
    ("分子排除满足 ({a} 或 {b}) 且 {c} 的记录。", "NA NB|NC", "NA NB C"),
    ("分子计数，{a}、{b} 中任一成立的记录不计。", "NA NB", "NA|NB"),
    ("分子计数，满足 {a} 或 {b} 的记录，不计入。", "NA NB", "A|B"),
    ("分子只计 {a} 或 {b} 但 {c} 除外。", "A NC|B NC", "A|B NC"),
    ("分子计数，排除 {a}，但 {b} 除外。", "NA|B", "NA NB"),
    ("分子计数，排除 ({a} 或 {b})，但 {c} 除外。", "NA NB|C", "NA NB NC"),
    ("分子只计 ({a} 或 {b}) 但 {c} 除外。", "A NC|B NC", "A|B NC"),
    ("分子仅计 {a} 或非{b}。", "A|NB", "A|B"),
])
def test_explicit_scope_in_a_subject_or_an_exception(case, source, good, bad):
    text = source.format(**vars(case))
    for spec, expected in ((bad, False), (good, True)):
        expr = [[getattr(case, n) for n in row.split()] for row in spec.split("|")]
        review, _ = check(case, text, expr)
        assert (not review.gaps) == expected, (text, expr, review.gaps)


def test_a_repeated_prior_atom_does_not_authorize_guessing_an_edit_location(case):
    c = case
    text = f"分子只计 ({c.a} 且 {c.c}) 或 ({c.b} 且 {c.c})。"
    result, plan = check(c, text, [[c.A, c.C], [c.B, c.C]])
    assert not result.gaps
    saved = dict(proposal=plan, progress={}, question="")
    result.memory.save(saved, result)
    new = atom(c.z, "ge", c.k + 1)
    for expr in ([[c.A, new], [c.B, c.C]], [[c.A, new], [c.B, new]]):
        current, _ = check(c, text, expr, earlier=deepcopy(saved), answer=f"分子改为 {c.z}>={c.k+1}")
        assert current.gaps or current.memory.pending()


def test_single_source_occurrence_distributed_over_two_branches_can_be_revised(case):
    c = case
    text = f"分子只计 ({c.a} 或 {c.b}) 且 {c.c}。"
    result, plan = check(c, text, [[c.A, c.C], [c.B, c.C]])
    assert not result.gaps
    saved = dict(proposal=plan, progress={}, question="")
    result.memory.save(saved, result)
    new = atom(c.z, "ge", c.k + 1)
    kwargs = dict(earlier=saved, answer=f"分子改为 {c.z}>={c.k+1}")
    revised, _ = check(c, text, [[new, c.B], [new, c.A]], **deepcopy(kwargs))
    assert not revised.gaps
    assert revised.claims[0]["conditions"][-1]["branch"] == [0, 1]
    change, = revised.claims[0]["corrections"]
    assert revised.book.read(change["prior"]["ref"]) == c.c
    assert revised.book.read(change["source"]["ref"]) == f"{c.z}>={c.k+1}"
    assert check(c, text, [[new, c.A], [c.B, c.C]], **deepcopy(kwargs))[0].gaps


def test_reversed_range_preserves_exact_occurrences_and_both_endpoints(case):
    c = case
    upper = atom(c.z, "lt", c.k+3)
    for text in (f"分子仅计 {c.k} <= {c.z} < {c.k+3}。", f"分子仅计 {c.k+3} > {c.z} ≥ {c.k}。"):
        review, _ = check(c, text, [[upper, c.C]])
        assert not review.gaps, review.gaps
        spans = [review.book.read(n["ref"]) for n in review.claims[0]["conditions"]]
        assert len(set(spans)) == 2 and all(c.z in span for span in spans)
        assert check(c, text, [[upper]])[0].gaps
        assert check(c, text, [[upper, atom(c.z, "gt", c.k)]])[0].gaps
    assert check(c, f"分子仅计 {c.c} 且 <{c.k+3} 或 {c.a}。", [[c.C], [c.A]])[0].gaps


def test_approved_definition_supplies_the_unchanged_branch_when_quote_is_short(case):
    c = case
    text = "计算记录数。分子计数。"
    prior = proposal(text, [[c.A, c.C], [c.B, c.NC]])
    prior["rule"], = prior.pop("variants")
    saved = dict(previous="approved", base=prior)
    update = atom(c.z, "ge", c.k + 1)
    answer = f"分子改为 {c.z}>={c.k+1}"
    good, prop = check(c, text, [[c.B, c.NC], [update, c.A]], earlier=saved, answer=answer)
    assert good.memory.new["state"] == "correction"
    assert not good.memory.protect(prop)
    assert not good.gaps
    for expr in ([[update]], [[update, c.A]], [[c.A, c.NC], [update, c.B]], [[c.B, c.NC], [c.A, c.C]]):
        assert check(c, text, expr, earlier=saved, answer=answer)[0].gaps
