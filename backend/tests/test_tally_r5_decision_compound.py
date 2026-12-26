"""Compound statements and rephrased questions keep per-assertion authority."""
import pytest

from app.tally.contracts import Refusal
from app.tally.host.learn_knowledge import offered_choices
from tests.test_tally_r5_decision import resume, start, store


def compound(*, both=False):
    data = start("检修覆盖率")
    lines = ["分子是否排除 mark=R 待定", "分子是否排除 mark=S 待定"]
    data["materials"] = "。".join(lines) + "。"
    data, mem, review = resume(data)
    refs = [mem.book.cite(line) for line in lines]
    questions = [line.removesuffix(" 待定") for line in lines]
    if both:
        row = mem.issue("left.mark", "decision", "，".join(questions)+"？", refs=refs)
    else:
        row, _ = [mem.issue("left.mark", "decision", q+"？", refs=[p]) for q, p in zip(questions, refs)]
    mem.asked(row, row["question"])
    return store(data, mem, review), row["id"]


@pytest.mark.parametrize("both", [True, False])
def test_two_explicit_answers_are_independent_on_replay_and_withdrawal(both):
    first, key = compound(both=both)
    data, mem, rev = resume(first, "分子排除 mark=R；分子排除 mark=S。", issue=key, discover=True)
    assert not mem.pending(), mem.issues
    assert len(mem.issues) == 2 and all(r["state"] == "decided" for r in mem.issues)
    assert sum(len(r["asked"]) for r in mem.issues) == 1
    assert len(mem.summary()) == 2
    original = store(data, mem, rev)
    data, mem, rev = resume(original, "撤回原决定", issue=key, kind="correction", discover=True)
    assert [r["id"] for r in mem.pending()] == [key]
    assert len(mem.summary()) == 1 and "mark=S" in mem.summary()[0]
    saved = store(data, mem, rev)
    _, later, _ = resume(saved, discover=True)
    assert later.summary() == mem.summary()
    assert [r["id"] for r in later.pending()] == [key]
    assert later.ledger["events"][:len(original["knowledge"]["events"])] == original["knowledge"]["events"]


@pytest.mark.parametrize("other", ["分子排除 mark=S 暂缓", "我反对分子排除 mark=S", "分子排除 mark=S 仅本期"])
def test_partial_scope_is_not_smeared_across_a_reply(other):
    first, key = compound(both=True)
    data, mem, rev = resume(first, "分子排除 mark=R；"+other, issue=key, discover=True)
    assert mem.new["state"] == "decision" and mem.new["partial"]
    pending, = mem.pending()
    assert pending["refs"] == [mem.book.cite("分子是否排除 mark=S 待定")]
    assert mem.unusable(mem.book.cite(other))
    assert "mark=S" not in str(mem.summary())
    saved = store(data, mem, rev)
    _, later, _ = resume(saved, discover=True)
    assert [r["id"] for r in later.pending()] == [pending["id"]]


def test_boundaries_with_the_same_quote_keep_independent_ids_across_rephrasing():
    data = start()
    data["materials"] = "分母 heat 的下限与上限是否包含端点待定。"
    data, mem, review = resume(data)
    pointer = mem.book.cite(data["materials"])
    item = mem.issue("right.heat", "decision", "分母 heat 的下限是否包含端点？", refs=[pointer])
    mem.asked(item, item["question"])
    saved = store(data, mem, review)
    _, mem, _ = resume(saved)
    again = mem.issue("right.heat", "decision", "分母 heat 恰好在下界时要计入吗？", refs=[pointer])
    assert again["id"] == item["id"]
    with pytest.raises(Refusal):
        mem.asked(again, again["question"])
    other = mem.issue("right.heat", "decision", "分母 heat 恰好在上界时要计入吗？", refs=[pointer])
    assert other["id"] != again["id"] and len(mem.pending()) == 2
    assert not offered_choices(saved, item["id"])


def test_unanswered_portion_of_compound_interview_accepts_a_later_explicit_reply_without_rebilling():
    first, key = compound(both=True)
    data, mem, review = resume(first, "分子排除 mark=R；分子排除 mark=S 暂缓。", issue=key, discover=True)
    pending, = mem.pending()
    first_event = next(e for e in mem.ledger["events"] if e["kind"] == "asked")
    assert pending["interview"] == first_event["id"]
    with pytest.raises(Refusal):
        mem.asked(pending, "分子是否排除 mark=S？")
    held = store(data, mem, review)
    _, ambiguous, _ = resume(held, "是", issue=pending["id"], discover=True)
    assert ambiguous.pending()
    data, answered, review = resume(held, "分子排除 mark=S", issue=pending["id"], discover=True)
    assert not answered.pending() and len(answered.summary()) == 2
    assert answered.new["interview"] == first_event["id"]
    saved = store(data, answered, review)
    assert [e for e in saved["knowledge"]["events"] if e["kind"] == "asked"] == [first_event]


@pytest.mark.parametrize("same_question", [True, False])
def test_an_optional_condition_can_be_removed_on_withdrawal_only_at_its_own_position(same_question):
    from tests.test_tally_r5_decision import draft, predicate, rule
    first, key = compound(both=same_question)
    data, mem, review = resume(first, "分子排除 mark=S，分子排除 mark=R。", issue=key, discover=True)

    def result(*marks):
        v = rule([predicate("heat", "ge", 18)], "达标", "分子")
        v["left"]["where"] = [[predicate("mark", "ne", m) for m in marks]]
        return draft(v)
    assert not mem.protect(result("R", "S"))
    assert mem.protect(result("R"))
    assert mem.protect(result("S"))
    accepted = store(data, mem, review, result("R", "S"))
    _, current, _ = resume(accepted, "撤回原决定。", issue=key, kind="correction", discover=True)
    assert not current.protect(result("S"))
    assert current.protect(result("R"))
    assert current.protect(result("S", "Z"))


@pytest.mark.parametrize("field,other", [("days", 14), ("heat", 31)])
def test_distinct_roles_and_domains_in_one_explicit_answer(field, other):
    data = start("借阅" if field == "days" else "机房")
    questions = ["分子是否排除 band=Q", f"分母是否排除 {field}={other}"]
    data["materials"] = " 待定。".join(questions) + " 待定。"
    data, mem, review = resume(data, discover=True)
    rows = [mem.issue(slot, "decision", q+"？", refs=[mem.book.cite(q)])
            for slot, q in zip(["left.band", "right."+field], questions)]
    mem.asked(rows[0], rows[0]["question"])
    first = store(data, mem, review)
    reply = f"分子排除 band=Q，分母排除 {field}={other}。"
    data, decided, rev = resume(first, reply, issue=rows[0]["id"], discover=True)
    assert not decided.pending()
    assert decided.new["applies"] == ["left.band", "right."+field]
    assert len(list(decided.answer_parts())) == 2
    saved = store(data, decided, rev)
    _, restored, _ = resume(saved, discover=True)
    assert not restored.pending()
    for row in restored.issues:
        assert restored.answer_for(row)["applies"] == [row["slot"]]
    _, scoped, _ = resume(first, reply, issue=rows[0]["id"], scope="left.band", discover=True)
    assert [r["id"] for r in scoped.pending()] == [rows[1]["id"]]
    assert scoped.new["applies"] == ["left.band"]


@pytest.mark.parametrize("field,low,high", [("heat", 27, 34), ("days", 12, 26)])
def test_explaining_one_bound_of_a_range_keeps_the_independent_common_bound(field, low, high):
    from tests.test_tally_r5_decision import draft, predicate, rule
    from app.tally.host.learn_review import effects
    data = start()
    line = f"分母按 {field}>={low} 还是 {field}>{low} 待定"
    data["materials"] = f"单位 %。{line}。分母 {field}<={high}。"
    data, mem, review = resume(data, discover=True)
    upper = predicate(field, "le", high)
    prop = draft(*(rule([predicate(field, op, low), upper], op, line) for op in ("ge", "gt")))
    key = "right." + field
    row = mem.issue(key, "decision", f"分母 {field} 是否含下界？",
                    refs=[mem.book.cite(line)], paths=[key], options=effects(prop))
    mem.asked(row, row["question"])
    first = store(data, mem, review, prop)
    _, later, _ = resume(first, discover=True)
    same = later.issue(key, "decision", f"分母 {field} 的下限是否计入？")
    assert same["id"] == row["id"] and later.pending() == [same]
    other = later.issue(key, "decision", f"分母 {field} 的上限是否计入？")
    assert other["id"] != row["id"]
    for ordinal in ("我选择第二项，", ""):
        _, later, review = resume(first, ordinal+f"分母按 {field}>{low}", issue=row["id"], discover=True)
        assert not later.pending() and later.new["choice"] == 1
        assert len(later.issues[0]["support"]) == 1
        proposed = draft(prop["variants"][1])
        assert not later.protect(proposed)
        assert later.protect(draft(rule([predicate(field, "gt", low)], "删上界", line)))
        assert later.protect(draft(prop["variants"][0]))
        assert not review.check({"proposal": proposed, "locations": [later.book.cite(line)[:2]]}, {})
