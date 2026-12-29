"""Synthetic, model-free state transitions. All proposals use the normalized TSM wire."""
from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.tally.contracts import Refusal
from app.tally.host import agent, learn_registration as registry, learning, learning_checks, learning_events
from app.tally.tsm import predicates
from app.tally.tsm.graph import compile_rule
from tests.tally_claim_samples import (
    changed, contrasts, freeze, issue, items, measured, projection, question_key, reply as supplement, visible,
)
from tests.tally_logic_samples import claim, distinguish


LOW = "分母应按 level>=4 还是 level>4 待定"
HIGH = "分母应按 level<=9 还是 level<9 待定"
FIRST = "分子是否排除 tag=A 待定"
SECOND = "分子是否排除 tag=B 待定"


def state(text):
    columns = dict(level="INTEGER", tag="TEXT", zone="TEXT", asset="TEXT", day="DATE")
    return dict(object="sample", materials=text, zone="UTC", tables={
        name: dict(table=name, name=name, source_id="synthetic", columns=columns.copy(),
                   column_order=list(columns), snapshot_id="v1") for name in ("A", "B", "C")})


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


LOWER = "right.any[0].all[0]"
UPPER = "right.any[0].all[1]"
TAG = "left.any[0].all[0]"
OTHER_TAG = "left.any[0].all[1]"


def tags(*values):
    draft = limits()
    if values:
        draft["left"]["where"] = [[atom("tag", "ne", value) for value in values]]
    return draft


def tag_questions(text=None, *, question=""):
    data = state(text or FIRST + "。" + SECOND + "。")
    questions = [issue(FIRST, "left.tag", "分子是否排除 tag=A？"),
                 issue(SECOND, "left.tag", "分子是否排除 tag=B？")]
    return freeze(data, program(tags("A", "B"), tags("A"), tags("B"), tags()),
                  question=question or "分子是否排除这些记录？", issues=questions)


def bounds(text=LOW + "。", *, question="分母下界是否计入？"):
    return freeze(state(text), program(limits(), limits("gt")), question=question)


def test_distinct_comparisons_share_position_but_not_decision_or_interview_budget():
    text = LOW + "。" + HIGH + "。"
    low = bounds(text)
    high = freeze(state(text), program(limits(), limits(upper="lt")), question="分母上界是否计入？")
    one, two = contrasts(low)[LOWER], contrasts(high)[UPPER]
    assert one["id"] != two["id"]
    key = question_key(low, one)
    assert key != question_key(high, two)
    # Place the upper bound at exactly the same execution path as the lower contrast.
    reordered = [limits(), limits(upper="lt")]
    for variant in reordered:
        variant["right"]["where"][0].reverse()
    upper_first = freeze(state(text), program(*reordered), question="分母上界是否计入？")
    same_path = contrasts(upper_first)[LOWER]
    assert same_path["position"] == one["position"] and same_path["id"] != one["id"]
    assert question_key(upper_first, same_path) != key
    reversed_low = freeze(state(text), program(limits("gt"), limits()), question="是否含下界？")
    same = contrasts(reversed_low)[LOWER]
    assert same["id"] == one["id"] and question_key(reversed_low, same) == key
    answer = supplement(low, "选择第二项", target=one["id"])
    assert changed(answer, low, 0, 1) == {LOWER}
    assert items(answer, 1)[LOWER]["value"] == atom("level", "gt", 4)
    assert contrasts(high)[UPPER]["id"] == two["id"]
    assert len(answer["answers"]) == 1 and len(visible(answer)["options"]) == 2


def test_original_display_survives_reorder_failed_attempt_and_mutation_of_views():
    first = bounds(question="分母采用哪种下界？")
    view = visible(first)
    key = view["issue_id"]
    original_events = deepcopy(first["learning_events"])
    second = supplement(first, "暂缓", target=key, prop=program(limits("gt"), limits()), question="规则怎样确定？")
    failed = supplement(second, "先核对证据", target=key, kind="need_evidence", empty=True)
    assert "proposal" not in failed
    view["options"].reverse()
    view["options"][0]["execution"]["right"]["where"].clear()
    assert [r["label"] for r in visible(first)["options"]] == ["gele", "gtle"]
    assert [r["label"] for r in visible(second)["options"]] == ["gtle", "gele"]
    assert contrasts(first)[LOWER]["id"] == contrasts(second)[LOWER]["id"]
    last = supplement(failed, "第二项", target=key, prop=program(limits(), limits("gt")))
    assert last["learning_events"][:1] == original_events
    assert changed(first, second, 1, 0) == set() and changed(first, last, 1, 0) == {LOWER}
    assert last["answers"][-1]["issue_id"] == key != visible(last)["issue_id"]
    tampered = deepcopy(original_events)
    tampered[0]["payload"]["question"] = "伪造"
    with pytest.raises(ValueError):
        learning_events.project(tampered)


@pytest.mark.parametrize("response", ["分子排除 tag=B", "分子采用 tag=C", "暂不决定", "分子排除 tag=A，稍后再确认"])
def test_wrong_same_field_response_or_deferment_cannot_discharge(response):
    first = tag_questions()
    answer = supplement(first, response, target=items(first)[TAG]["id"])
    assert [q["quote"] for q in answer["notices"]] == [FIRST, SECOND]
    assert answer["proposal"] == first["proposal"] and not changed(first, answer)
    assert all(d["status"] == "unknown" for d in contrasts(answer, observe=False).values())
    assert len(visible(answer)["options"]) == 4 and answer["answers"][-1]["kind"] == "supplement"


def test_two_same_field_questions_and_a_targeted_withdrawal():
    initial = tag_questions()
    a, b = [items(initial)[path]["id"] for path in (TAG, OTHER_TAG)]
    assert a != b
    one = supplement(initial, "是", target=a)
    both = supplement(one, "是", target=b)
    correction = supplement(both, "撤回原决定", target=a, kind="correction")
    assert [r["issue_id"] for r in correction["answers"]] == [a, b, a]
    assert [r["answer_kind"] for r in correction["answers"]] == ["decision", "decision", "correction"]
    assert correction["answers"][1] == both["answers"][1] and items(correction)[OTHER_TAG]["id"] == b
    assert [q["quote"] for q in correction["notices"]] == [FIRST, SECOND]
    remaining = freeze(correction, program(tags("B")))
    assert items(remaining)[TAG]["value"] == atom("tag", "ne", "B")
    assert measured(remaining)["results"][0]["inputs"]["left"]["support"] == 48
    stale = supplement(correction, "是", target=a)
    assert stale["answers"][-1]["kind"] == "supplement" and not changed(initial, stale)


def test_correction_preserves_same_field_upper_limit_and_survives_a_failed_attempt():
    first = freeze(state("分母按 level>=4 且 level<=9。"), program(limits()))
    failed = supplement(first, "分母改为 level>=6", kind="correction", scope="right.level", empty=True)
    assert "proposal" not in failed and failed["answers"][0]["scope"] == "right.level"
    good = freeze(failed, program(limits(value=6)))
    assert changed(first, good) == {LOWER}
    assert items(good)[UPPER] == items(first)[UPPER]
    assert measured(good)["results"][0]["inputs"]["right"]["support"] == 36
    for wrong in (limits(upper="lt", value=6), rule([[atom("level", "ge", 6)]]), limits(value=5)):
        bad = freeze(failed, program(wrong))
        distinguish(good, bad, path="variants[0].right")
        assert changed(good, bad)
        assert measured(bad)["results"][0]["inputs"]["right"]["support"] != 36


def test_no_blanket_edit_of_disjunction_or_aggregate():
    a, b = atom("zone", "eq", "A"), atom("zone", "eq", "B")
    low, high = atom("level", "ge", 4), atom("level", "lt", 9)
    new = atom("level", "gt", 5)
    prior = freeze(state("分母按 level>=4 或 level<9。"), program(rule([[a, low], [b, high]])))
    good = program(rule([[a, new], [b, high]]))
    corrected = supplement(prior, "分母改为 level>5", kind="correction", prop=good)
    assert changed(prior, corrected) == {"right.any[0].all[1]"}
    swapped = freeze(prior, program(rule([[b, new], [a, high]])))
    assert changed(corrected, swapped) == {"right.any[0].all[0]", "right.any[1].all[0]"}
    alternate = deepcopy(good)
    alternate["variants"][0]["right"].update(op="sum", field="level")
    summed = freeze(prior, alternate)
    assert changed(corrected, summed) == {"right"}
    for bad in (swapped, summed):
        distinguish(corrected, bad, path="variants[0].right")
    pair = freeze(prior, program(good["variants"][0], swapped["proposal"]["variants"][0]))
    assert measured(pair)["comparisons"][0]["different"] > 0
    assert measured(summed)["results"][0]["value"] != measured(corrected)["results"][0]["value"]


def test_partial_deferment_distingishes_two_codes_at_one_position():
    original = tag_questions()
    a, b = items(original)[TAG], items(original)[OTHER_TAG]
    assert a["id"] != b["id"]
    text = "分子排除 tag=A，分子排除 tag=B 暂缓"
    result = supplement(original, text, target=a["id"])
    assert result["answers"][-1]["response"] == text
    assert result["notices"][1]["quote"] == SECOND and items(result)[OTHER_TAG] == b
    # A draft limited to A can keep the B decision open without using the deferred clause as a fact.
    narrowed = freeze(result, program(tags("A"), tags("A", "B")), issues=[original["notices"][1]])
    assert len(narrowed["notices"]) == 1 and narrowed["notices"][0]["quote"] == SECOND
    assert all(items(narrowed, i)[TAG] == a for i in range(2))
    assert OTHER_TAG not in items(narrowed) and items(narrowed, 1)[OTHER_TAG] == b
    assert contrasts(narrowed)[OTHER_TAG]["status"] == "necessary"


def test_only_the_asked_contrast_is_bound_by_an_ordinal():
    first, second = limits(), limits(lower="gt")
    second["left"]["where"] = [[atom("tag", "ne", "A")]]
    target = issue(LOW, "right.level", "分母采用哪种下界？")
    pending = issue(FIRST, "left.tag", "分子是否排除 tag=A？")
    offered = freeze(state(LOW + "。" + FIRST + "。"), program(first, second),
                     question=target["question"], issues=[target, pending])
    data = supplement(offered, "第二项", target=visible(offered)["issue_id"])
    assert data["notices"] == [target, pending] and len(visible(data)["options"]) == 2
    decisions = contrasts(data)
    assert decisions.keys() == {LOWER, TAG}
    assert all(d["missing"] and d["status"] == "unknown" for d in decisions.values())
    projected = freeze(data, program(limits("gt")), issues=[pending])
    assert changed(offered, projected) == {LOWER}
    assert items(projected)[LOWER] == items(offered, 1)[LOWER] and TAG not in items(projected)
    assert projected["notices"] == [pending]


def test_fact_requires_operator_value_and_role_from_the_same_report():
    text = "分母的实测要求待核。"
    questions = [issue(text[:-1], "right.level", q, "fact")
                 for q in ("分母记录 level>=4 吗？", "分母记录 level<=9 吗？")]
    first = freeze(state(text), program(limits()), issues=questions)
    key = items(first)[LOWER]["id"]
    for report in ("分母记录 level>=4", "分母记录 level<=9"):
        answer = supplement(first, report, kind="fact", target=key)
        assert answer["notices"] == questions and answer["materials"] == text
        assert answer["answers"][-1]["response"] == report
    # Verify literal, role, operator and value together on the separate report's own coordinates.
    report = "分母记录 level>=4"
    declaration = claim(report, atom("level", "ge", 4), "level>=4", role="right")
    valid = freeze(state(report), program(limits()), references=[declaration])
    assert items(valid)[LOWER]["value"] == atom("level", "ge", 4)
    for wrong in (limits("gt"), limits(value=5)):
        with pytest.raises(agent.Repair):
            freeze(state(report), program(wrong), references=[declaration])
    with pytest.raises(agent.Repair):
        freeze(state(report), program(limits()), references=[dict(declaration, slot="left.level")])
    with pytest.raises(agent.Repair):
        freeze(state("分母记录 level<=9"), program(limits()), references=[declaration])


def test_data_invalidation_is_scoped_to_dependencies():
    data = state("仅按已知资料计算。")
    first = freeze(data, program(limits()))

    def sources(current):
        task = SimpleNamespace(state=current, id="u", revision=1)
        return compile_rule(task, 0, "fixture").program.sources

    rows = [dict(row=dict(day="2026-05-17", asset=key)) for key in ("one", "two", "one")]
    domains = dict(day=predicates.domain("DATE"), asset=predicates.domain("TEXT", "identity"))
    duplicate = learning_checks._identity(rows, ["day", "asset"], domains, None)
    assert duplicate["duplicate_keys"] == 1 and duplicate["uniqueness"] == "counterexample"
    clean = learning_checks._identity(rows[:2], ["day", "asset"], domains, None)
    assert clean["duplicate_keys"] == 0 and clean["uniqueness"] == "no_counterexample"

    assert sources(first).keys() == {"A", "B"}
    data["tables"]["C"]["snapshot_id"] = "another"
    second = freeze(data, program(limits()))
    assert sources(first) == sources(second) and registry.scope_of(first) != registry.scope_of(second)
    data["tables"]["A"]["snapshot_id"] = "replaced"
    last = freeze(data, program(limits()))
    assert sources(last)["A"] != sources(second)["A"] and sources(last)["B"] == sources(second)["B"]
    assert visible(first)["version"] != visible(second)["version"] != visible(last)["version"]
    assert not registry.coverage(last)


def test_unrelated_claim_version_survives_correction_and_model_failure():
    text = "分母按 level>=4。分母按 level<=9。"
    lower = claim(text, atom("level", "ge", 4), "level>=4", role="right")
    upper = claim(text, atom("level", "le", 9), "level<=9", role="right")
    prior = freeze(state(text), program(limits()), references=[lower, upper])
    assert len(prior["grounding"]["claims"]) == 2
    failed = supplement(prior, "分母改为 level>=6", kind="correction", empty=True)
    assert "proposal" not in failed and "grounding" not in failed
    recovered = freeze(failed, program(limits(value=6)), references=[upper])
    current, = recovered["grounding"]["claims"]
    assert current == prior["grounding"]["claims"][1] and current["quote"] == "level<=9"
    assert changed(prior, recovered) == {LOWER} and items(prior)[UPPER] == items(recovered)[UPPER]
    assert recovered["learning_events"][0] == prior["learning_events"][0]
    with pytest.raises(agent.Repair):
        freeze(failed, program(limits(value=6)), references=[lower, upper])


@pytest.mark.parametrize("scope,response", [
    ("客户分母", "第二项"), ("right.zone", "第二项"), ("", "2029年分母采用 level>4"),
    ("", "仅本期第二项"), ("right.level", "分母采用 level>4 吗？"),
])
def test_restricted_or_unanswered_option_cannot_extend_the_scope(scope, response):
    first = bounds(question="分母应采用哪个下界？")
    answer = supplement(first, response, target=visible(first)["issue_id"], scope=scope)
    assert answer["answers"][-1]["scope"] == scope and answer["answers"][-1]["response"] == response
    assert registry.scope_of(first) == registry.scope_of(answer)
    assert first["proposal"] == answer["proposal"] and len(visible(answer)["options"]) == 2
    assert first["question"] == answer["question"] and contrasts(answer)[LOWER]["status"] == "necessary"
    assert not registry.coverage(answer)


def test_refusing_a_filter_does_not_authorise_its_inverse_or_erase_its_sibling():
    original = tag_questions()
    answer = supplement(original, "否", target=items(original)[TAG]["id"])
    other = original["notices"][1]
    draft = program(tags("B"))
    permitted = freeze(answer, draft, issues=[other])
    assert permitted["notices"] == [other] and items(permitted)[TAG]["value"] == atom("tag", "ne", "B")
    assert measured(permitted)["results"][0]["inputs"]["left"]["support"] == 48
    draft["variants"][0]["left"]["where"][0].append(atom("tag", "eq", "A"))
    inverted = freeze(answer, draft, issues=[other])
    dropped = freeze(answer, program(tags()), issues=[other])
    for wrong, expected in ((inverted, 24), (dropped, 72)):
        distinguish(permitted, wrong)
        assert measured(wrong)["results"][0]["inputs"]["left"]["support"] == expected
    assert answer["notices"] == original["notices"]


def test_repairing_an_identity_cannot_switch_sources_or_shift_a_day():
    text = "唯一键 asset。"
    ref = dict(kind="identity", slot="identity", field="asset", quote="asset", start=text.index("asset"))
    prior = freeze(state(text), program(limits()), references=[ref])
    assert [items(prior)[role]["value"]["table"] for role in ("fact", "roster")] == ["A", "B"]
    assert measured(prior)["results"][0]["proof"]["observed"] == 72
    for role, field, changed_to in [("fact", "table", "C"), ("roster", "table", "C"), ("roster", "day", "asset")]:
        proposal = program(limits())
        proposal[role][field] = changed_to
        if field == "day":
            with pytest.raises(ValidationError):
                freeze(prior, proposal, references=[ref])
        else:
            other = freeze(prior, proposal, references=[ref])
            distinguish(prior, other, path=role)
            assert changed(prior, other) == {role, "correspondence"}


def test_duplicate_rephrased_offer_is_stable_even_with_a_generic_label():
    first = bounds(question="分母等级下限的计入规则？")
    second = freeze(first, program(limits("gt"), limits()), question="如何计算？",
                    issues=[issue(LOW, "goal", "如何计算？")])
    assert second["notices"][0]["slot"] == "goal"
    original = contrasts(first)
    redraft = contrasts(second)
    assert original.keys() == redraft.keys() == {LOWER}
    assert original[LOWER]["id"] == redraft[LOWER]["id"]
    assert question_key(first, original[LOWER]) == question_key(second, redraft[LOWER])
    assert visible(first)["version"] != visible(second)["version"]


@pytest.mark.parametrize("reply", ["是", "否"])
def test_polar_answer_after_a_single_draft_preserves_another_filter_on_the_same_field(reply):
    target = issue(FIRST, "left.tag", "分子是否排除 tag=A？")
    before, after = (tags("B"), tags("A", "B")) if reply == "是" else (tags("A", "B"), tags("B"))
    original = freeze(state(FIRST + "。"), program(before), issues=[target])
    result = supplement(original, reply, target=visible(original)["issue_id"], prop=program(after), issues=[target])
    assert result["notices"] == [target] and result["answers"][-1]["response"] == reply
    sibling = atom("tag", "ne", "B")
    for offer in (original, result):
        assert sibling in visible(offer)["options"][0]["execution"]["left"]["where"][0]
    wrong = freeze(original, program(tags("A") if reply == "是" else tags()))
    distinguish(result, wrong)
    assert measured(result)["results"][0]["inputs"]["left"]["support"] == (24 if reply == "是" else 48)
    assert measured(wrong)["results"][0]["inputs"]["left"]["support"] == (48 if reply == "是" else 72)


def test_recall_reports_the_actual_order_not_the_latest_redraft():
    original = bounds(question="应采用哪个界限？")
    revised = supplement(original, "暂缓", target=visible(original)["issue_id"], prop=program(limits("gt"), limits()))
    assert [o["label"] for o in visible(original)["options"]] == ["gele", "gtle"]
    assert [o["label"] for o in visible(revised)["options"]] == ["gtle", "gele"]
    first = learning_events.project(revised["learning_events"][:1])
    assert [o["label"] for o in registry.options(first["current"]["mandate"])] == ["gele", "gtle"]
    public = learning._visible(revised)
    assert "learning_events" not in public and "mandate" not in public and "knowledge" not in public
    with pytest.raises(Refusal) as refused:
        projection(revised, actor="another")
    assert refused.value.code == "invalid_history"


@pytest.mark.parametrize("reply", ["分子排除 tag=A", "分子排除 tag=A，分子排除 tag=B 暂缓"])
def test_answering_half_a_compound_question_preserves_the_other_obligation_on_resubmission(reply):
    question = "分子是否排除 tag=A，分子是否排除 tag=B？"
    initial = tag_questions(question=question)
    result = supplement(initial, reply, target=visible(initial)["issue_id"])
    assert result["answers"][-1]["response"] == reply and len(result["notices"]) == 2
    remaining = issue(SECOND, "left.tag", "分子应排除 tag=B 吗？")
    narrowed = freeze(result, program(tags("A"), tags("A", "B")), issues=[remaining])
    repeat = freeze(narrowed, program(tags("A", "B"), tags("A")), issues=[remaining])
    for current in (narrowed, repeat):
        assert current["notices"] == [remaining]
        assert all(items(current, i)[TAG]["value"] == atom("tag", "ne", "A") for i in (0, 1))
        assert contrasts(current).keys() == {OTHER_TAG}
    assert contrasts(narrowed)[OTHER_TAG]["id"] == contrasts(repeat)[OTHER_TAG]["id"]
    assert items(narrowed, 1)[OTHER_TAG] == items(initial)[OTHER_TAG]


def test_unrelated_change_to_common_bound_preserves_the_question_id():
    text = LOW + "。" + HIGH + "。"
    lower = bounds(text)
    upper = freeze(state(text), program(limits(), limits(upper="lt")), question="分母上界是否计入？")
    a, b = contrasts(lower)[LOWER], contrasts(upper)[UPPER]
    revised = supplement(lower, "第二项", target=a["id"],
                         prop=program(limits("gt"), limits("gt", "lt")), question="上限是否包含边界？")
    pending = contrasts(revised)
    assert pending.keys() == {UPPER} and pending[UPPER]["id"] == b["id"]
    assert pending[UPPER]["status"] == "necessary"
    both = supplement(revised, "第二项", target=b["id"], prop=program(limits("gt", "lt")))
    assert changed(revised, both) == {UPPER} and changed(revised, both, 1) == set()
    corrected = supplement(both, "撤回原决定", kind="correction", target=a["id"],
                           prop=program(limits("ge", "lt"), limits("gt", "lt")))
    assert contrasts(corrected).keys() == {LOWER}
    assert contrasts(corrected)[LOWER]["id"] == a["id"]
    assert changed(both, corrected) == {LOWER}
    assert all(items(corrected, i)[UPPER] == items(both)[UPPER] for i in (0, 1))
    assert [r["issue_id"] for r in corrected["answers"]] == [a["id"], b["id"], a["id"]]
    assert changed(corrected, revised) == {LOWER, UPPER}


def test_withdrawal_role_must_agree_with_the_addressed_decision():
    initial = bounds()
    key = contrasts(initial)[LOWER]["id"]
    first = supplement(initial, "第一项", target=key)
    message = "撤回分子先前的决定"
    correction = supplement(first, message, kind="correction", target=key)
    assert correction["answers"][-1]["response"] == message
    assert correction["answers"][0] == first["answers"][0]
    assert not changed(first, correction) and correction["proposal"] == first["proposal"]
    assert contrasts(correction)[LOWER]["id"] == key
    predicate = atom("level", "ge", 4)
    text = initial["materials"]
    wrong_role = claim(text, predicate, "level>=4", role="left")
    with pytest.raises(agent.Repair):
        freeze(correction, program(limits()), references=[wrong_role])
    valid = freeze(correction, program(limits()), references=[claim(text, predicate, "level>=4", role="right")])
    assert items(valid)[LOWER]["value"] == predicate


def test_choice_between_the_same_atoms_in_different_branches_survives_a_third_option():
    a, b = atom("level", "ge", 4), atom("tag", "eq", "B")
    disjunction, conjunction = rule([[a], [b]], "分别"), rule([[a, b]], "同时")
    third = rule([[atom("level", "gt", 4), b]], "另一项")
    original = freeze(state(LOW + "。"), program(disjunction, conjunction, third),
                      question="分母采用哪种条件组合？")
    current = supplement(original, "第二项", target=visible(original)["issue_id"])
    assert [o["label"] for o in visible(current)["options"]] == ["分别", "同时", "另一项"]
    assert len({o["id"] for o in visible(current)["options"]}) == 3
    assert items(current, 0)["right.filter"]["value"] == {"any": 2}
    assert items(current, 1)["right.filter"]["value"] == {"any": 1}
    assert changed(current, current, 1, 2) == {LOWER}
    assert [r["inputs"]["right"]["support"] for r in measured(current)["results"]] == [66, 21, 18]
    proposed = freeze(current, program(conjunction))
    for wrong in (disjunction, third):
        distinguish(proposed, freeze(current, program(wrong)), path="variants[0].right")


def test_response_controls_show_only_the_actual_offer_and_expire_with_it():
    original = bounds(question="分母应采用哪个下界？")
    view = visible(original)
    assert [o["execution"] for o in view["options"]] == [registry.execution(original["proposal"], i) for i in (0, 1)]
    assert [o["index"] for o in view["options"]] == [0, 1]
    reordered = deepcopy(original)
    reordered["proposal"]["variants"].reverse()
    assert [o["label"] for o in registry.options(reordered["mandate"])] == ["gele", "gtle"]
    with pytest.raises(Refusal):
        projection(reordered)
    for key, value in (("status", "decided"), ("reopened", 2), ("conflicts", [1]), ("issue_id", "wrong")):
        stale = deepcopy(original)
        stale["mandate"][key] = value
        with pytest.raises(Refusal):
            projection(stale)
    expired = freeze(original, None)
    latest = projection(expired)
    assert registry.present(latest["current"], latest, allowed=False) is None
    modified = deepcopy(original["learning_events"])
    modified[0]["payload"]["mandate"]["original"]["variants"].reverse()
    with pytest.raises(ValueError):
        learning_events.project(modified)


@pytest.mark.parametrize("ambiguous", [True, False])
def test_correct_implicit_role_only_with_one_prior_occurrence_and_matching_operator(ambiguous):
    data = state("只按 level>=4 且 tag=U 取数。")
    prior = program(limits())
    old = prior["variants"][0]
    old["right"] = None
    lower = atom("level", "ge", 4)
    old["left"]["where"] = [[lower, atom("tag", "eq", "U")]]
    if ambiguous:
        old["population"] = [[deepcopy(lower)]]
    original = freeze(data, prior)
    current = supplement(original, "改为 level>=6", kind="correction")
    positions = [k for k, item in items(current).items() if item["value"] == lower]
    assert positions == (["population.any[0].all[0]", TAG] if ambiguous else [TAG])
    assert current["answers"][-1]["scope"] == "" and not changed(original, current)
    proposed = deepcopy(prior)
    proposed["variants"][0]["left"]["where"][0][0]["values"] = [6]
    corrected = freeze(current, proposed)
    assert changed(original, corrected) == {TAG}
    assert measured(corrected)["results"][0]["inputs"]["left"]["support"] == 15
    if ambiguous:
        alternative = deepcopy(prior)
        alternative["variants"][0]["population"][0][0]["values"] = [6]
        other = freeze(current, alternative)
        assert changed(original, other) == {"population.any[0].all[0]"}
        assert measured(other)["results"][0]["inputs"]["left"]["support"] == 15
        distinguish(corrected, other, path="variants[0].population")
    proposed["variants"][0]["left"]["where"][0][1]["values"] = ["W"]
    assert changed(corrected, freeze(current, proposed)) == {OTHER_TAG}
    changed_op = deepcopy(prior)
    changed_op["variants"][0]["left"]["where"][0][0] = atom("level", "gt", 6)
    distinguish(corrected, freeze(current, changed_op))


@pytest.mark.parametrize("other", ["right", "left"])
@pytest.mark.parametrize("defer", [False, True])
def test_choice_refers_to_exact_projection_not_a_whole_variant(other, defer):
    side = "分母" if other == "right" else "分子"
    pending = side + "是否排除 zone=P 待定"
    variants = []
    for op in ("ge", "gt"):
        for exclude in (False, True):
            branch = rule([[atom("level", op, 4)]], op + str(exclude))
            if exclude:
                branch[other]["where"] = [(branch[other]["where"] or [[]])[0] + [atom("zone", "ne", "P")]]
            variants.append(branch)
    followup = issue(pending, other + ".zone", side + "是否排除 zone=P？")
    original = freeze(state(LOW + "。" + pending + "。"), program(*variants),
                      question="分母 level 应采用哪种下界？", issues=[followup])
    measured_contrasts = contrasts(original)
    zone = UPPER if other == "right" else TAG
    assert measured_contrasts.keys() == {LOWER, zone}
    assert all(d["status"] == "necessary" and not d["missing"] for d in measured_contrasts.values())
    target = measured_contrasts[LOWER]
    assert {(r["a"], r["b"]) for r in target["comparisons"]} == {(0, 2), (1, 3)}
    msg = "分母 level>4" + (("，" + side + "排除 zone=P 暂缓") if defer else "")
    result = supplement(original, msg, target=target["id"])
    assert result["answers"][-1]["response"] == msg and len(visible(result)["options"]) == 4
    matching = [i for i in range(4) if items(result, i)[LOWER]["value"] == atom("level", "gt", 4)]
    assert matching == [2, 3] and "choice" not in result["answers"][-1]
    for pair in (variants[2:], list(reversed(variants[2:]))):
        proposed = freeze(result, program(*pair), issues=[followup])
        assert proposed["notices"] == [followup] and contrasts(proposed).keys() == {zone}
        assert contrasts(proposed)[zone]["id"] == measured_contrasts[zone]["id"]
        assert {items(proposed, i)[LOWER]["id"] for i in (0, 1)} == {items(result, 2)[LOWER]["id"]}
    wrong = freeze(result, program(*variants[:2]))
    assert all(items(wrong, i)[LOWER] != items(proposed, i)[LOWER] for i in (0, 1))
    assert changed(freeze(result, program(variants[0])), result, 0, 2) == {LOWER}



@pytest.mark.parametrize("mutation", ["disjunction", "extra_bound", "no_contrast"])
def test_one_match_in_ambiguous_drafts_cannot_authorise_a_decision(mutation):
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
    first = freeze(state(LOW), program(*variants))
    result = supplement(first, "分母 level>4", scope="right.level")
    assert items(result, 0)[LOWER] == items(result, 1)[LOWER]
    assert len(visible(result)["options"]) == len(variants) and "choice" not in result["answers"][-1]
    decisions = contrasts(result)
    if mutation == "no_contrast":
        assert LOWER not in decisions and decisions[UPPER]["status"] == "necessary"
    else:
        assert decisions[LOWER]["missing"] and len(decisions[LOWER]["comparisons"]) == 1
        if mutation == "disjunction":
            assert items(result, 1)["right.filter"]["value"] == {"any": 2}
        else:
            assert items(result, 1)["right.any[0].all[2]"]["value"] == atom("level", "lt", 9)
    assert not changed(first, result)
    assert measured(result)["results"][0]["value"] != measured(result)["results"][1]["value"]
