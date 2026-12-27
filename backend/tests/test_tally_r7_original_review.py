"""Current original assertions through the ordinary Host review and interview."""
from copy import deepcopy

import pytest

from app.tally.host.learn_review import Review
from tests.test_tally_r5_decision import predicate, resume, store
from tests.test_tally_r5_decision_dispute import offered


def study(*lines):
    columns = dict(date="DATE", serial="TEXT", grade="TEXT", zone="TEXT", weight="INTEGER")
    tables = dict(items=dict(table="items", columns=columns, snapshot_id="synthetic"))
    return dict(materials="。".join(["统计记录数", *lines]) + "。", object="synthetic", zone="UTC", tables=tables)


def proposal(quote, *, left=None, right=None, population=None):
    def count(where):
        return dict(op="count", where=where, field=None)

    rule = dict(quote=quote, meaning="统计记录数", left=count(left or []), right=None if right is None else count(right),
                population=population or [])
    return dict(name="记录数", unit="", fact=dict(table="items", day="date", keys=["serial"]),
                axes={}, variants=[rule], question="")


def examine(data, plan):
    _, memory, review = resume(data, discover=True)
    review.check(dict(proposal=plan), {})
    return memory, review


def eq(field, value):
    return predicate(field, "eq", value)


@pytest.mark.parametrize("lines", [
    ["总体只计 weight>5", "总体只计 weight>8", "总体改为 weight>=9"],
    ["总体只计 weight>5", "总体改为 weight>8", "总体改为 weight>=9"],
])
def test_ambiguous_target_is_one_issue_not_one_per_clause(lines):
    kept = "分子只计 zone=E"
    data = study(lines[0], kept, *lines[1:])
    memory, review = examine(data, proposal(kept, left=[[eq("zone", "E")]]))
    book = memory.book
    assert all(not book.disposition(*book.cite(s)[:2])["active"] for s in lines)
    issue, = memory.pending()
    assert issue["slot"] == "population.weight" and issue["refs"] == [book.cite(s) for s in lines]
    assert {n.text(book) for n in review.conflicts} == set(lines)
    assert any(g["slot"] == issue["slot"] for g in review.gaps)
    assert not any(g["slot"] == "left.zone" for g in review.gaps)
    second = Review(book, memory)
    second.discover([])
    assert memory.pending() == [issue] and not issue["asked"]
    _, restored, _ = resume(store(data, memory, second), discover=True)
    assert [i["id"] for i in restored.pending()] == [issue["id"]]


def test_independent_unresolved_endpoints_share_a_field_but_not_an_issue():
    lower = ["分子只计 weight>5", "分子改为 weight>8", "分子改为 weight>=9"]
    upper = ["分子只计 weight<15", "分子改为 weight<12", "分子改为 weight<=11"]
    _, memory, _ = resume(study(*lower, *upper), discover=True)
    assert [[memory.book.read(r) for r in i["refs"]] for i in memory.pending()] == [lower, upper]


@pytest.mark.parametrize("index", [0, 1])
def test_active_pair_has_one_interview_and_only_the_selected_occurrence_survives(index):
    lines = ["总体只计 grade=A", "总体只计 grade=B"]
    data, memory, review = resume(study(*lines), discover=True)
    refs = [memory.book.cite(line) for line in lines]
    assert all(memory.book.disposition(*p[:2])["active"] for p in refs)
    assert [n.cite(memory.book) for n in review.conflicts] == refs
    issue, = memory.pending()
    plans = [proposal(line, population=[[eq("grade", code)]]) for line, code in zip(lines, "AB")]
    pair = dict(plans[0], variants=[p["variants"][0] for p in plans], question="总体按 grade 的哪种解释执行？")
    assert offered(memory, pair) is issue
    memory.asked(issue, pair["question"])
    saved = store(data, memory, review, pair)
    current, memory, review = resume(saved, ["选择第一项。", "选择第二项。"][index],
                                     issue=issue["id"], discover=True)
    assert not memory.pending() and not review.conflicts
    assert not review.check(dict(proposal=plans[index]), {})
    assert review.claims[0]["support"]["population.grade"] == [refs[index]]
    settled = store(current, memory, review, plans[index])
    reloaded, view = examine(settled, plans[1-index])
    assert not reloaded.pending() and not view.conflicts and view.gaps
    assert len(reloaded.issues) == sum(e["kind"] == "asked" for e in reloaded.ledger["events"]) == 1
    _, reopened, _ = resume(settled, "撤回之前的决定", kind="correction", issue=issue["id"], discover=True)
    assert [r["id"] for r in reopened.pending()] == [issue["id"]]


def test_independent_branches_survive_a_neighboring_replacement():
    source = "分子只计 (grade=A 且 zone=E) 或 (grade=B 且 zone=W)"
    old, current = "分母只计 grade=A", "分母改为 grade=C"
    state = study(old, source, current)
    left = [[eq("grade", x), eq("zone", y)] for x, y in zip("AB", "EW")]
    good = proposal(source, left=left, right=[[eq("grade", "C")]])
    memory, review = examine(state, good)
    assert not memory.pending() and not review.gaps and not review.conflicts
    assert [t["branch"] for t in review.claims[0]["conditions"] if t["slot"].startswith("left.")] == [
        [0], [0], [1], [1]]
    for role in ("left", "right"):
        mutated = deepcopy(good)
        rows = mutated["variants"][0][role]["where"]
        if role == "left":
            rows[0][1], rows[1][1] = rows[1][1], rows[0][1]
        else:
            rows[0][0] = eq("grade", "A")
        assert examine(state, mutated)[1].gaps


def test_reinstatement_needs_a_fresh_basis_and_leaves_the_old_reference_inactive():
    old, changed, withdrawn, restored = ("分子只计 grade=A", "分子改为 grade=B",
                                          "撤回分子 grade=B", "重新确认分子 grade=B")
    plan = proposal(changed, left=[[eq("grade", "B")]])
    initial = study(old, changed)
    assert not examine(initial, plan)[1].gaps
    invalidated = study(old, changed, withdrawn)
    assert examine(invalidated, plan)[1].gaps
    assert examine(invalidated, proposal(old, left=[[eq("grade", "A")]]))[1].gaps
    current = study(old, changed, withdrawn, restored)
    memory, review = examine(current, proposal(restored, left=[[eq("grade", "B")]]))
    assert not review.gaps and not memory.pending()
    assert review.claims[0]["support"]["left.grade"] == [memory.book.cite(restored)]
    assert examine(current, plan)[1].gaps


@pytest.mark.parametrize("prefix", ["", "现行", "现行规定"])
def test_repeated_change_is_one_effect_across_currency_annotations(prefix):
    old, first, repeat = prefix + "总体只计 weight>5", "总体改为 weight>=8", "总体改为 weight≥8"
    kept = "总体只计 weight<12"
    data = study(first, old, kept, repeat)
    lower = predicate("weight", "ge", 8)
    upper = predicate("weight", "lt", 12)
    memory, review = examine(data, proposal(first, population=[[lower, upper]]))
    assert not memory.pending() and not review.gaps
    old_status = memory.book.disposition(*memory.book.cite(old)[:2])
    assert old_status["currency"] == "retired" and not old_status["active"]
    assert old_status["opposition"] == [memory.book.cite(first), memory.book.cite(repeat)]
    assert examine(data, proposal(first, population=[[lower]]))[1].gaps


@pytest.mark.parametrize("aside", ["旧版分子改为 grade=B", "转述分子改为 grade=B", "假设分子改为 grade=B"])
def test_background_cannot_contest_a_live_condition(aside):
    old = "分子只计 grade=A"
    plan = proposal(old, left=[[eq("grade", "A")]])
    memory, review = examine(study(aside, old), plan)
    assert not review.gaps and not memory.pending() and not review.conflicts
    assert [n.value for n in review.operative if n.kind == "test"] == ["A"]


def test_qualified_report_stays_a_reference_even_without_a_neighbor():
    line = "转述分子改为 grade=B"
    data = study(line)
    data["materials"] = line + "。"
    memory, review = examine(data, proposal(line, left=[[eq("grade", "B")]]))
    assert not memory.book.disposition(*memory.book.cite(line)[:2])["active"]
    assert review.gaps


@pytest.mark.parametrize("index", [0, 1, 2])
def test_ambiguous_edit_resolved_once_against_actual_display(index):
    old, first, second = "总体只计 weight>5", "总体改为 weight>8", "总体改为 weight>=9"
    data, memory, review = resume(study(old, first, second), discover=True)
    issue, = memory.pending()
    plans = [proposal(text, population=[[predicate("weight", op, value)]])
             for text, op, value in ((old, "gt", 5), (first, "gt", 8), (second, "ge", 9))]
    display = dict(plans[0], question="总体按 weight 的哪种解释执行？",
                   variants=[plan["variants"][0] for plan in plans])
    assert offered(memory, display) is issue
    assert not review.check(dict(proposal=display), {})
    memory.asked(issue, display["question"])
    saved = store(data, memory, review, display)
    reply = ["选择第一项。", "选择第二项。", "选择第三项。"][index]
    current, memory, review = resume(saved, reply, issue=issue["id"], discover=True)
    assert not memory.pending() and not review.conflicts
    assert memory.new["choice"] == index and not memory.protect(plans[index])
    assert not review.check(dict(proposal=plans[index]), {})
    accepted = store(current, memory, review, plans[index])
    _, memory, review = resume(accepted, discover=True)
    assert not memory.pending() and not review.conflicts
    assert not review.check(dict(proposal=plans[index]), {})
    assert memory.protect(plans[(index+1) % len(plans)])
    assert len(memory.issues) == sum(e["kind"] == "asked" for e in memory.ledger["events"]) == 1
