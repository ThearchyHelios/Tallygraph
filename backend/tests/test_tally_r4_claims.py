"""Synthetic, model-free state transitions. All proposals use the normalized TSM wire."""
from __future__ import annotations

from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from app.tally.contracts import Refusal
from app.tally.host.learn_knowledge import Knowledge
from app.tally.host.learn_review import Review, differing, effects
from app.tally.host.learn_sources import Sources


LOW = "分母应按 level>=4 还是 level>4 待定"
HIGH = "分母应按 level<=9 还是 level<9 待定"
FIRST = "分子是否排除 tag=A 待定"
SECOND = "分子是否排除 tag=B 待定"


def state(text):
    columns = dict(level="INTEGER", tag="TEXT", zone="TEXT", asset="TEXT", day="DATE")
    return dict(object="sample", materials=text, zone="UTC", tables={
        name: dict(table=name, columns=columns.copy(), snapshot_id="v1") for name in ("A", "B", "C")})


def atom(field, op, value):
    return dict(field=field, op=op, values=[value])


def rule(where, meaning="候选"):
    return dict(left=dict(op="count", field=None, where=[]), right=dict(op="count", field=None, where=where),
                population=[], quote="分母", meaning=meaning)


def program(*variants):
    link = dict(day="day", keys=["asset"])
    return dict(name="合格率", fact=dict(table="A", **link), roster=dict(table="B", **link),
                unit="%", axes={}, types={}, variants=list(variants), question="", unresolved=[])


def limits(lower="ge", upper="le", value=4):
    return rule([[atom("level", lower, value), atom("level", upper, 9)]], lower + upper)


def turn(data, response=None, *, target="", kind="decision", scope="", discover=False):
    data = deepcopy(data)
    incoming = {}
    if response:
        incoming = dict(response=response, answer_kind=kind, scope=scope, issue_id=target)
        data["materials"] += "\n业务方补充或纠正（最新）：" + response
    attempt = SimpleNamespace(uid="u", actor="editor", incoming=incoming,
                              revision=1 + data.get("knowledge", {}).get("revision", 0))
    book = Sources(data)
    memory = Knowledge(data, attempt, book)
    review = Review(book, memory)
    if discover:
        review.discover([])
    return data, memory, review


def save(data, mem, review, prop=None):
    data.pop("proposal", None)
    if prop:
        data["proposal"] = prop
    ask = next((i for i in mem.issues if i["asked"] and i["asked"][-1]["revision"] == mem.rev), None)
    data["question"] = ask["question"] if ask else ""
    data["progress"] = {"issue_id": ask["id"] if ask else ""}
    mem.save(data, review)
    return json.loads(json.dumps(data))


def offer(mem, prop, text, *, source=None, slot="right.level"):
    plans = effects(prop)
    return mem.issue(slot, "decision", text, refs=[mem.book.cite(source)] if source else [],
                     paths=differing(plans), options=plans)


def test_distinct_comparisons_share_position_but_not_decision_or_interview_budget():
    data, mem, review = turn(state(LOW+"。"+HIGH+"。"), discover=True)
    low = program(limits(), limits(lower="gt"))
    high = program(limits(), limits(upper="lt"))
    one = offer(mem, low, "分母下界是否计入？")
    two = offer(mem, high, "分母上界是否计入？")
    assert len(mem.pending()) == 2
    assert one["id"] != two["id"]
    mem.asked(one, one["question"])
    assert offer(mem, program(*reversed(low["variants"])), "是否含下界？") is one
    with pytest.raises(Refusal):
        mem.asked(one, one["question"])
    first = save(data, mem, review, low)
    data, mem, review = turn(first, "选择第二项", target=one["id"], discover=True)
    assert mem.new["state"] == "decision"
    assert [item["id"] for item in mem.pending()] == [two["id"]]
    assert mem.protect(program(limits()))
    assert not mem.protect(program(limits(lower="gt")))
    assert sum(e["kind"] == "asked" for e in mem.ledger["events"]) == 1


def test_original_display_survives_reorder_failed_attempt_and_mutation_of_views():
    data, mem, review = turn(state(LOW+"。"), discover=True)
    first = program(limits(), limits("gt"))
    row = offer(mem, first, "分母采用哪种下界？", source=LOW)
    mem.asked(row, row["question"])
    key = row["id"]
    saved = save(data, mem, review, first)
    original_events = deepcopy(saved["knowledge"]["events"])
    data, mem, review = turn(saved, "暂缓", target=key)
    second = program(*reversed(first["variants"]))
    assert offer(mem, second, "规则怎样确定？", source=LOW)["id"] == key
    data = save(data, mem, review, second)
    data, mem, review = turn(data, "先核对证据", target=key, kind="need_evidence")
    data = save(data, mem, review)
    data["knowledge"]["issues"][0]["asked"] = []
    data, mem, review = turn(data, "第二项", target=key)
    assert mem.new["state"] == "decision"
    assert mem.protect(program(limits()))
    assert not mem.protect(program(limits("gt")))
    assert mem.ledger["events"][:len(original_events)] == original_events
    tampered = deepcopy(saved)
    tampered["knowledge"]["events"][0]["value"]["question"] = "伪造"
    with pytest.raises(Refusal):
        turn(tampered)


@pytest.mark.parametrize("response", ["分子排除 tag=B", "分子采用 tag=C", "暂不决定", "分子排除 tag=A，稍后再确认"])
def test_wrong_same_field_response_or_deferment_cannot_discharge(response):
    data, mem, review = turn(state(FIRST+"。"+SECOND+"。"), discover=True)
    row = mem.issue("left.tag", "decision", "分子是否排除 tag=A？", refs=[mem.book.cite(FIRST)])
    mem.asked(row, row["question"])
    data, mem, review = turn(save(data, mem, review), response, target=row["id"], discover=True)
    assert mem.new["state"] != "decision"
    assert len(mem.pending()) == 2
    assert all(i["state"] != "decided" for i in mem.issues)


def test_two_same_field_questions_and_a_targeted_withdrawal():
    data, mem, review = turn(state(FIRST+"。"+SECOND+"。"), discover=True)
    a = mem.issue("left.tag", "decision", "分子是否排除 tag=A？", refs=[mem.book.cite(FIRST)])
    b = mem.issue("left.tag", "decision", "分子是否排除 tag=B？", refs=[mem.book.cite(SECOND)])
    mem.asked(a, a["question"])
    data, mem, review = turn(save(data, mem, review), "是", target=a["id"], discover=True)
    assert mem.new["state"] == "decision"
    next_item, = mem.pending()
    assert next_item["id"] == b["id"]
    mem.asked(next_item, next_item["question"])
    data, mem, review = turn(save(data, mem, review), "是", target=b["id"], discover=True)
    assert not mem.pending()
    data, mem, review = turn(save(data, mem, review), "撤回原决定", target=a["id"], kind="correction", discover=True)
    assert [i["id"] for i in mem.pending()] == [a["id"]]
    assert [a["state"] for a in mem.answers] == ["withdrawn", "decision", "withdrawal"]
    assert len(mem.summary()) == 1
    stale = save(data, mem, review)
    _, later, _ = turn(stale, "是", target=a["id"])
    assert later.new["state"] != "decision"


def test_correction_preserves_same_field_upper_limit_and_survives_a_failed_attempt():
    data, mem, review = turn(state("分母按 level>=4 且 level<=9。"))
    first = save(data, mem, review, program(limits()))
    data, mem, review = turn(first, "分母改为 level>=6", kind="correction", scope="right.level")
    tests = [n for n in review.needs if n.kind == "test"]
    assert [n.op for n in tests if mem.superseded(n)] == ["ge"]
    failed = save(data, mem, review)
    data, mem, review = turn(failed)
    assert not mem.protect(program(limits(value=6)))
    assert mem.protect(program(limits(upper="lt", value=6)))
    assert mem.protect(program(rule([[atom("level", "ge", 6)]])))
    assert mem.protect(program(limits(value=5)))


def test_no_blanket_edit_of_disjunction_or_aggregate():
    a, b = atom("zone", "eq", "A"), atom("zone", "eq", "B")
    low, high = atom("level", "ge", 4), atom("level", "lt", 9)
    new = atom("level", "gt", 5)
    data, mem, review = turn(state("分母按 level>=4 或 level<9。"))
    prior = save(data, mem, review, program(rule([[a, low], [b, high]])))
    _, mem, _ = turn(prior, "分母改为 level>5", kind="correction")
    good = program(rule([[a, new], [b, high]]))
    assert not mem.protect(good)
    assert mem.protect(program(rule([[b, new], [a, high]])))
    good["variants"][0]["right"].update(op="sum", field="level")
    assert mem.protect(good)


def test_partial_deferment_distingishes_two_codes_at_one_position():
    data, mem, review = turn(state(FIRST+"。"+SECOND+"。"), discover=True)
    a = mem.issue("left.tag", "decision", "分子是否排除 tag=A？", refs=[mem.book.cite(FIRST)])
    b = mem.issue("left.tag", "decision", "分子是否排除 tag=B？", refs=[mem.book.cite(SECOND)])
    mem.asked(a, a["question"])
    reply = "分子排除 tag=A，分子排除 tag=B 暂缓"
    data, mem, review = turn(save(data, mem, review), reply, target=a["id"], discover=True)
    assert mem.new["state"] == "decision" and mem.new["partial"]
    assert [r["id"] for r in mem.pending()] == [b["id"]]
    assert "tag=B" not in str(mem.summary())
    assert mem.unusable(mem.book.cite("分子排除 tag=B 暂缓"))


def test_only_the_asked_contrast_is_bound_by_an_ordinal():
    data, mem, review = turn(state(LOW+"。"+FIRST+"。"), discover=True)
    first, second = limits(), limits(lower="gt")
    second["left"]["where"] = [[atom("tag", "ne", "A")]]
    both = program(first, second)
    target = offer(mem, both, "分母采用哪种下界？", source=LOW)
    assert target["paths"] == ["right.level"]
    assert len(mem.pending()) == 2
    mem.asked(target, target["question"])
    _, mem, _ = turn(save(data, mem, review, both), "第二项", target=target["id"], discover=True)
    assert mem.new["applies"] == ["right.level"]
    other, = mem.pending()
    assert other["slot"] == "left.tag"
    assert not mem.protect(program(limits("gt")))


def test_fact_requires_operator_value_and_role_from_the_same_report():
    data, mem, review = turn(state("分母的实测要求待核。"))
    ref = mem.book.cite("分母的实测要求待核")
    one = mem.issue("right.level", "fact", "分母记录 level>=4 吗？", refs=[ref])
    two = mem.issue("right.level", "fact", "分母记录 level<=9 吗？", refs=[ref])
    first = save(data, mem, review)
    _, mem, _ = turn(first, "分母记录 level>=4", target=one["id"], kind="fact")
    mem.check_reports(program(limits("gt")))
    assert len(mem.pending()) == 2
    mem.check_reports(program(limits()))
    assert [row["id"] for row in mem.pending()] == [two["id"]]
    _, mem, _ = turn(first, "分母记录 level<=9", target=one["id"], kind="fact")
    mem.check_reports(program(limits()))
    assert len(mem.pending()) == 2


def test_data_invalidation_is_scoped_to_dependencies():
    data, mem, review = turn(state("仅按已知资料计算。"))
    mem.exclude("counterexample", "local", "vector", "重复键")
    first = save(data, mem, review, program(limits()))
    first["tables"]["C"]["snapshot_id"] = "another"
    data, mem, review = turn(first)
    assert mem.ledger["excluded"][0]["current"]
    second = save(data, mem, review)
    second["tables"]["A"]["snapshot_id"] = "replaced"
    _, mem, _ = turn(second)
    assert not mem.ledger["excluded"][0]["current"]


def test_unrelated_claim_version_survives_correction_and_model_failure():
    text = "分母按 level>=4。分母按 level<=9。"
    data, mem, review = turn(state(text), discover=True)
    prop = program(limits())
    prop["variants"][0]["quote"] = text
    review.check({"proposal": prop, "locations": [[0, len(text)]]}, {})
    first = save(data, mem, review, prop)
    older = first["knowledge"]["bindings"]
    assert len(older) == 2
    data, mem, review = turn(first, "分母改为 level>=6", kind="correction", discover=True)
    failed = save(data, mem, review)
    current = failed["knowledge"]["bindings"]
    assert len(current) == 1
    key, = current
    assert current[key] == older[key]
    assert "<=9" in mem.book.read(current[key]["ref"])


@pytest.mark.parametrize("scope,response", [
    ("客户分母", "第二项"), ("right.zone", "第二项"), ("", "2029年分母采用 level>4"),
    ("", "仅本期第二项"), ("right.level", "分母采用 level>4 吗？"),
])
def test_restricted_or_unanswered_option_cannot_extend_the_scope(scope, response):
    data, mem, review = turn(state(LOW+"。"), discover=True)
    prop = program(limits(), limits("gt"))
    one = offer(mem, prop, "分母应采用哪个下界？", source=LOW)
    mem.asked(one, one["question"])
    _, mem, _ = turn(save(data, mem, review, prop), response, target=one["id"], scope=scope)
    assert mem.new["state"] != "decision"
    assert [i["id"] for i in mem.pending()] == [one["id"]]
    assert not mem.ledger["excluded"]


def test_refusing_a_filter_does_not_authorise_its_inverse_or_erase_its_sibling():
    data, mem, review = turn(state(FIRST+"。"+SECOND+"。"), discover=True)
    row = mem.issue("left.tag", "decision", "分子是否排除 tag=A？", refs=[mem.book.cite(FIRST)])
    mem.asked(row, row["question"])
    _, mem, _ = turn(save(data, mem, review), "否", target=row["id"], discover=True)
    assert mem.new["state"] == "decision"
    draft = program(limits())
    draft["variants"][0]["left"]["where"] = [[atom("tag", "ne", "B")]]
    assert not mem.protect(draft)
    draft["variants"][0]["left"]["where"][0].append(atom("tag", "eq", "A"))
    assert mem.protect(draft)
    assert len(mem.pending()) == 1


def test_repairing_an_identity_cannot_switch_sources_or_shift_a_day():
    data, mem, review = turn(state("唯一键 asset。"))
    prior = save(data, mem, review, program(limits()))
    _, mem, _ = turn(prior)
    for role, field, changed in [("fact", "table", "C"), ("roster", "table", "C"), ("roster", "day", "asset")]:
        proposal = program(limits())
        proposal[role][field] = changed
        assert mem.protect(proposal, {"identity", "roster"})


def test_duplicate_rephrased_offer_is_stable_even_with_a_generic_label():
    _, mem, _ = turn(state(LOW+"。"))
    prop = program(limits(), limits("gt"))
    first = offer(mem, prop, "分母等级下限的计入规则？")
    prop["variants"].reverse()
    assert offer(mem, prop, "如何计算？", slot="goal") is first
    assert len(mem.pending()) == 1


@pytest.mark.parametrize("reply", ["是", "否"])
def test_polar_answer_after_a_single_draft_preserves_another_filter_on_the_same_field(reply):
    data, mem, review = turn(state(FIRST+"。"), discover=True)
    row = mem.issue("left.tag", "decision", "分子是否排除 tag=A？", refs=[mem.book.cite(FIRST)])
    mem.asked(row, row["question"])
    first = program(limits())
    a, b = atom("tag", "ne", "A"), atom("tag", "ne", "B")
    first["variants"][0]["left"]["where"] = [[b] if reply == "是" else [a, b]]
    _, mem, _ = turn(save(data, mem, review, first), reply, target=row["id"])
    after = program(limits())
    after["variants"][0]["left"]["where"] = [[a, b] if reply == "是" else [b]]
    assert not mem.protect(after)
    after["variants"][0]["left"]["where"] = [[a]] if reply == "是" else []
    assert mem.protect(after)


def test_recall_reports_the_actual_order_not_the_latest_redraft():
    data, mem, review = turn(state(LOW+"。"))
    prop = program(limits(), limits("gt"))
    row = offer(mem, prop, "应采用哪个界限？", source=LOW)
    mem.asked(row, row["question"])
    data, mem, review = turn(save(data, mem, review, prop), "暂缓", target=row["id"])
    data, mem, _ = turn(save(data, mem, review, program(*reversed(prop["variants"]))))
    assert mem.snapshot(True)["近期访谈"][0]["当时选项顺序"] == ["gele", "gtle"]
    mem.ledger["shared_data"] = True
    assert "近期访谈" not in mem.snapshot(False)


@pytest.mark.parametrize("reply", ["分子排除 tag=A", "分子排除 tag=A，分子排除 tag=B 暂缓"])
def test_answering_half_a_compound_question_preserves_the_other_obligation_on_resubmission(reply):
    data, mem, review = turn(state(FIRST+"。"+SECOND+"。"))
    question = "分子是否排除 tag=A，分子是否排除 tag=B？"
    row = mem.issue("left.tag", "decision", question, refs=[mem.book.cite(FIRST), mem.book.cite(SECOND)])
    mem.asked(row, question)
    data, mem, review = turn(save(data, mem, review), reply, target=row["id"], discover=True)
    assert mem.new["state"] == "decision" and mem.new["partial"]
    pending, = mem.pending()
    assert pending["id"] != row["id"] and pending["refs"] == [mem.book.cite(SECOND)]
    data, mem, _ = turn(save(data, mem, review), discover=True)
    next_item = mem.issue("left.tag", "decision", "分子应排除 tag=B 吗？", refs=[mem.book.cite(SECOND)])
    assert next_item["id"] == pending["id"] and mem.pending() == [next_item]


def test_unrelated_change_to_common_bound_preserves_the_question_id():
    data, mem, review = turn(state(LOW+"。"+HIGH+"。"), discover=True)
    lower = program(limits(), limits("gt"))
    upper = program(limits(), limits(upper="lt"))
    a = offer(mem, lower, "分母下界是否计入？")
    b = offer(mem, upper, "分母上界是否计入？")
    mem.asked(a, a["question"])
    data, mem, review = turn(save(data, mem, review, lower), "第二项", target=a["id"], discover=True)
    revised = program(limits("gt"), limits("gt", "lt"))
    row = offer(mem, revised, "上限是否包含边界？")
    assert row["id"] == b["id"] and mem.pending() == [row]
    mem.asked(row, row["question"])
    data, mem, review = turn(save(data, mem, review, revised), "第二项", target=b["id"], discover=True)
    assert not mem.pending()
    assert not mem.protect(program(limits("gt", "lt")))
    assert mem.protect(program(limits("gt", "le")))
    data, mem, review = turn(save(data, mem, review, program(limits("gt", "lt"))),
                             "撤回原决定", kind="correction", target=a["id"], discover=True)
    assert [i["id"] for i in mem.pending()] == [a["id"]]
    assert not mem.protect(program(limits("ge", "lt")))
    assert mem.protect(program(limits("gt", "le")))
    assert [p["current"] for p in mem.ledger["excluded"]] == [False, True]


def test_withdrawal_role_must_agree_with_the_addressed_decision():
    data, mem, review = turn(state(LOW+"。"), discover=True)
    prop = program(limits(), limits("gt"))
    row = offer(mem, prop, "分母下界是否计入？", source=LOW)
    mem.asked(row, row["question"])
    data, mem, review = turn(save(data, mem, review, prop), "第一项", target=row["id"])
    data, mem, _ = turn(save(data, mem, review, program(limits())), "撤回分子先前的决定",
                        kind="correction", target=row["id"])
    assert mem.new["state"] == "unbound"
    assert mem.issues[0]["state"] == "decided"
    assert mem.ledger["excluded"][0]["current"]


def test_choice_between_the_same_atoms_in_different_branches_survives_a_third_option():
    data, mem, review = turn(state(LOW+"。"))
    a, b = atom("level", "ge", 4), atom("tag", "eq", "B")
    disjunction, conjunction = rule([[a], [b]], "分别"), rule([[a, b]], "同时")
    third = rule([[atom("level", "gt", 4), b]], "另一项")
    prop = program(disjunction, conjunction, third)
    row = offer(mem, prop, "分母采用哪种条件组合？")
    mem.asked(row, row["question"])
    _, mem, _ = turn(save(data, mem, review, prop), "第二项", target=row["id"])
    assert not mem.protect(program(conjunction))
    assert mem.protect(program(disjunction))
    assert mem.protect(program(third))


def test_response_controls_show_only_the_actual_offer_and_expire_with_it():
    from app.tally.host.learn_knowledge import offered_choices
    data, mem, review = turn(state(LOW + "。"), discover=True)
    original = program(limits(), limits("gt"))
    row = offer(mem, original, "分母应采用哪个下界？", source=LOW)
    mem.asked(row, row["question"])
    logged = save(data, mem, review, original)
    logged["proposal"]["variants"].reverse()
    uid = row["id"]
    assert offered_choices(logged, uid)["variants"] == original["variants"]
    assert not offered_choices(logged, "wrong")
    for key, value in (("state", "decided"), ("reopened", 2), ("conflicts", [1])):
        changed = deepcopy(logged)
        next(r for r in changed["knowledge"]["issues"] if r["id"] == uid)[key] = value
        assert not offered_choices(changed, uid)
    next(e for e in logged["knowledge"]["events"] if e["kind"] == "options")["value"]["variants"].reverse()
    assert not offered_choices(logged, uid)


@pytest.mark.parametrize("ambiguous", [True, False])
def test_correct_implicit_role_only_with_one_prior_occurrence_and_matching_operator(ambiguous):
    data, mem, review = turn(state("只按 level>=4 且 tag=U 取数。"))
    prop = program(limits())
    old = prop["variants"][0]
    old["right"] = None
    lower = atom("level", "ge", 4)
    old["left"]["where"] = [[lower, atom("tag", "eq", "U")]]
    if ambiguous:
        old["population"] = [[lower]]
    _, revised, _ = turn(save(data, mem, review, prop), "改为 level>=6", kind="correction")
    if ambiguous:
        assert revised.new["state"] == "partial"
    else:
        assert revised.new["state"] == "correction"
        assert revised.new["applies"] == ["left.level"]
        proposed = deepcopy(prop)
        proposed["variants"][0]["left"]["where"][0][0]["values"] = [6]
        assert revised.protect(proposed) == []
        proposed["variants"][0]["left"]["where"][0][1]["values"] = ["W"]
        assert revised.protect(proposed)


@pytest.mark.parametrize("other", ["right", "left"])
@pytest.mark.parametrize("defer", [False, True])
def test_choice_refers_to_exact_projection_not_a_whole_variant(other, defer):
    side = "分母" if other == "right" else "分子"
    pending = side + "是否排除 zone=P 待定"
    data, mem, review = turn(state(LOW+"。"+pending+"。"), discover=True)
    variants = []
    for op in ("ge", "gt"):
        for exclude in (False, True):
            branch = rule([[atom("level", op, 4)]], op+str(exclude))
            if exclude:
                branch[other]["where"] = [(branch[other]["where"] or [[]])[0]+[atom("zone", "ne", "P")]]
            variants.append(branch)
    prop = program(*variants)
    first = offer(mem, prop, "分母 level 应采用哪种下界？", source=LOW)
    mem.asked(first, first["question"])
    assert first["paths"] == ["right.level"]
    msg = "分母 level>4" + (("，"+side+"排除 zone=P 暂缓") if defer else "")
    data, mem, review = turn(save(data, mem, review, prop), msg, target=first["id"], discover=True)
    assert mem.new["state"] == "decision", mem.new
    assert mem.new["applies"] == ["right.level"]
    assert mem.new["matching_options"] == [2, 3] and "choice" not in mem.new
    assert mem.pending() and not mem.protect(program(*variants[2:]))
    assert mem.protect(program(*variants[:2]))
    data, mem, _ = turn(save(data, mem, review, program(*variants[2:])), discover=True)
    assert mem.pending() and not mem.protect(program(*reversed(variants[2:])))
    assert mem.protect(program(variants[0]))



@pytest.mark.parametrize("mutation", ["disjunction", "extra_bound", "no_contrast"])
def test_one_match_in_ambiguous_drafts_cannot_authorise_a_decision(mutation):
    from app.tally.host.learn_knowledge import choose

    selected = atom("level", "gt", 4)
    sibling = atom("zone", "ne", "P")
    variants = [rule([[selected]]), rule([[selected, sibling]]),
                rule([[atom("level", "ge", 4)]])]
    if mutation == "disjunction":
        variants[1]["right"]["where"] = [[selected], [sibling]]
    if mutation == "extra_bound":
        variants[1]["right"]["where"][0].append(atom("level", "lt", 9))
    if mutation == "no_contrast":
        variants.pop()
    assert choose("分母 level>4", program(*variants), ["right.level"], Sources(state(LOW))) is None
