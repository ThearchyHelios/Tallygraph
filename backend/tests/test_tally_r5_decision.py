"""Policy statements are grounded in a question, a source occurrence and an actor."""
from __future__ import annotations

from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from app.tally.contracts import Refusal
from app.tally.host.learn_knowledge import Knowledge, offered_choices
from app.tally.host.learn_review import Review, differing, effects
from app.tally.host.learn_sources import Sources


DOMAINS = [("机房温控", "heat", 27), ("图书流转", "days", 12)]


def start(name="机器利用率"):
    columns = {"heat": "INTEGER", "days": "INTEGER", "band": "TEXT", "mark": "TEXT",
               "date": "DATE", "unit_id": "TEXT"}
    return dict(object=name, materials="", zone="UTC", tables={
        k: dict(table=k, snapshot_id="one", columns=columns.copy()) for k in ("items", "register")})


def resume(data, text="", *, issue="", kind="decision", scope="", actor="editor", discover=False):
    data = deepcopy(data)
    incoming = {}
    if text:
        data["materials"] += "\n业务方补充或纠正（最新）：" + text
        incoming = dict(response=text, issue_id=issue, answer_kind=kind, scope=scope)
    turn = SimpleNamespace(uid="task", actor=actor, incoming=incoming,
                           revision=data.get("knowledge", {}).get("revision", 0)+1)
    source = Sources(data)
    memory = Knowledge(data, turn, source)
    review = Review(source, memory)
    if discover:
        review.discover([])
    return data, memory, review


def store(data, memory, review, proposal=None):
    data.pop("proposal", None)
    if proposal:
        data["proposal"] = proposal
    question = next((i for i in memory.issues if i["asked"] and i["asked"][-1]["revision"] == memory.rev), None)
    data["progress"] = {"issue_id": question["id"] if question else ""}
    data["question"] = question["question"] if question else ""
    memory.save(data, review)
    return json.loads(json.dumps(data, ensure_ascii=False))


def predicate(field, op, value):
    return dict(field=field, op=op, values=[value])




def draft(*variants):
    link = dict(day="date", keys=["unit_id"])
    return dict(name="占比", fact=dict(table="items", **link), roster=dict(table="register", **link),
                unit="%", types={}, axes={}, variants=list(variants), question="", unresolved=[])


def rule(where, meaning, quote):
    return dict(left=dict(op="count", field=None, where=[]), right=dict(op="count", field=None, where=[where]),
                population=[], meaning=meaning, quote=quote)


def ask(name="机房温控", field="heat", value=27):
    data = start(name)
    line = f"分母按 {field}>={value} 还是 {field}>{value} 待定"
    data["materials"] = "单位 %。" + line + "。"
    data, mem, review = resume(data, discover=True)
    prop = draft(*(rule([predicate(field, op, value)], meaning, line)
                   for op, meaning in (("ge", "含起点"), ("gt", "严格超出"))))
    plans = effects(prop)
    row = mem.issue("right."+field, "decision", f"分母 {field} 的下界如何处理？", refs=[mem.book.cite(line)],
                    paths=differing(plans), options=plans)
    mem.asked(row, row["question"])
    return store(data, mem, review, prop), row["id"], prop


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("reply", [
    "我反对第二项，分母 {f}>{v}", "我不同意分母 {f}>{v}", "第二项，分母 {f}>{v}，我持反对意见",
    "第二项是指分母 {f}>{v}", "对方选择第二项，分母 {f}>{v}", "记录写着“我决定选第二项，分母 {f}>{v}”",
    "如获同意，我选择第二项，分母 {f}>{v}", "我选第二项，前提是分母 {f}>{v}",
    "我没有选择第二项，分母 {f}>{v}", "严格超出，我不赞成", "本轮暂缓，分母 {f}>{v}",
    "请解释第二项，分母 {f}>{v}", "我不反对分母 {f}>{v}", "两种方案都不接受，分母 {f}>{v}",
])
def test_no_choice_from_a_referenced_proposition(domain, reply):
    data, key, _ = ask(*domain)
    _, mem, _ = resume(data, reply.format(f=domain[1], v=domain[2]), issue=key, discover=True)
    assert mem.new["state"] != "decision"
    assert [r["id"] for r in mem.pending()] == [key]
    assert not mem.new["applies"] and not mem.ledger["excluded"]
    assert not mem.summary()


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("reply", [
    "第二项", "我同意第二种方案。", "我选择第二项，因为需要一致的标准。",
    "我不选第一项，我明确选择第二项。", "经过讨论，我们决定采用第二个方案。",
    "正式采用分母 {f}>{v}。", "分母按 {f}>{v} 执行。", "选择第二项，也就是分母 {f}>{v}。",
    "严格超出", "我的决定是第二项。",
])
def test_explicit_answers_apply_only_to_the_original_order(domain, reply):
    data, key, prop = ask(*domain)
    events = deepcopy(data["knowledge"]["events"])
    data["proposal"]["variants"].reverse()
    data, mem, rev = resume(data, reply.format(f=domain[1], v=domain[2]), issue=key, discover=True)
    assert mem.new["state"] == "decision", mem.new
    assert mem.new["choice"] == 1 and mem.new["actor"] == "editor"
    assert not mem.pending()
    assert not mem.protect(draft(prop["variants"][1]))
    assert mem.protect(draft(prop["variants"][0]))
    result = store(data, mem, rev, draft(prop["variants"][1]))
    assert result["knowledge"]["events"][:len(events)] == events
    assert sum(e["kind"] == "asked" for e in result["knowledge"]["events"]) == 1
    _, restored, _ = resume(result, discover=True)
    assert not restored.pending() and restored.protect(draft(prop["variants"][0]))


@pytest.mark.parametrize("reply", ["没有撤回原决定", "我否认撤回原决定", "别人说我撤回原决定", "“撤回原决定”只是引文",
                                    "即使撤回原决定，也得先说明原因", "我没有撤销上次的选择，仍按原决定执行。"])
def test_only_an_actual_retraction_can_remove_an_existing_decision(reply):
    data, key, prop = ask()
    data, mem, rev = resume(data, "第一项", issue=key)
    accepted = store(data, mem, rev, draft(prop["variants"][0]))
    _, later, _ = resume(accepted, reply, issue=key, kind="correction", discover=True)
    assert later.answers[0]["state"] == "decision"
    assert later.issues[0]["state"] == "decided"
    assert later.ledger["excluded"][0]["current"] and not later.pending()
    assert later.protect(draft(prop["variants"][1]))


@pytest.mark.parametrize("kind", ["decision", "correction"])
@pytest.mark.parametrize("reply", ["我改选第二项。", "我撤回上次的选择，改选第二项。"])
def test_revision_replaces_only_the_selected_effect_and_keeps_its_origin(kind, reply):
    data, key, prop = ask()
    data, mem, rev = resume(data, "第一项", issue=key)
    accepted = store(data, mem, rev, draft(prop["variants"][0]))
    data, later, rev = resume(accepted, reply, issue=key, kind=kind, discover=True)
    assert later.new["state"] == "decision" and later.new["choice"] == 1
    assert later.answers[0]["state"] == "superseded"
    assert later.new["interview"] == later.answers[0]["interview"]
    assert [p["current"] for p in later.ledger["excluded"]] == [False, True]
    assert not later.pending() and not later.protect(draft(prop["variants"][1]))
    assert later.protect(draft(prop["variants"][0]))
    saved = store(data, later, rev, draft(prop["variants"][1]))
    assert sum(e["kind"] == "asked" for e in saved["knowledge"]["events"]) == 1


def test_source_change_must_not_enable_a_choice_hidden_from_the_respondent():
    data, key, _ = ask()
    data["tables"]["items"]["snapshot_id"] = "two"
    with pytest.raises(Refusal):
        resume(data, "第二项", issue=key, actor="another")
    _, mem, _ = resume(data, "第二项", issue=key)
    assert mem.new["state"] != "decision"
    assert mem.pending() and not mem.ledger["excluded"]


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("template,choice", [
    ("我决定采用第二项，不含边界。", 1),
    ("我正式选择第一项，边界也计入。", 0),
    ("选择第二项，即分母 {f}>{v}。", 1),
    ("我赞成第一项，分母按 {f}>={v}。", 0),
    ("我反对第二项，不含边界。", None),
    ("不同意第一项，分母按 {f}>={v}。", None),
    ("我选择第一项，不含边界。", None),
    ("我选择第一项，分母按 {f}>{v}。", None),
])
def test_explanation_must_agree_with_the_source_and_display_at_review(domain, template, choice):
    data, key, prop = ask(*domain)
    response = template.format(f=domain[1], v=domain[2])
    data, mem, review = resume(data, response, issue=key, discover=True)
    assert sum(e["kind"] == "asked" for e in mem.ledger["events"]) == 1
    if choice is None:
        assert mem.new["state"] != "decision"
        assert mem.pending() and not mem.ledger["excluded"]
        return
    assert mem.new["choice"] == choice
    proposal = draft(prop["variants"][choice])
    loc = mem.book.cite(proposal["variants"][0]["quote"])
    assert not review.check({"proposal": proposal, "locations": [loc[:2]]}, {})
    assert not mem.pending()
    saved = store(data, mem, review, proposal)
    _, later, _ = resume(saved, discover=True)
    assert later.issues[0]["answer"] == 2 and not later.pending()


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("template,choice", [
    ("说明：分母 {f}>{v}。", None),
    ("复核第二项", None),
    ("举例说明，分母 {f}>{v}。", None),
    ("我选择第二项（分母 {f}>={v}）。", None),
    ("我选择第二项（分母 {f}>{v}）。", 1),
    ("我采用第一项：分母 {f}>={v}。", 0),
    ("我选择第二项，因为分母 {f}>{v}。", 1),
    ("我选择第二项，因为分母 {f}>={v}。", None),
    ("我选择第一项，理由是第二项。", None),
    ("我不选第二项，也就是分母 {f}>{v}。", None),
    ("我反对第一项。", None),
    ("我采用第二项，理由是边界不计入。", 1),
    ("我采用第二项，理由是边界计入。", None),
])
def test_explanation_is_neither_an_independent_choice_nor_an_override(domain, template, choice):
    data, key, prop = ask(*domain)
    text = template.format(f=domain[1], v=domain[2])
    _, mem, review = resume(data, text, issue=key, discover=True)
    if choice is None:
        assert mem.new["state"] != "decision"
        assert mem.pending() and not mem.ledger["excluded"]
    else:
        assert mem.new.get("choice") == choice
        assert not mem.protect(draft(prop["variants"][choice]))
        assert mem.protect(draft(prop["variants"][1-choice]))
        rule = prop["variants"][choice]
        loc = mem.book.cite(rule["quote"])
        assert not review.check({"proposal": draft(rule), "locations": [loc[:2]]}, {})


@pytest.mark.parametrize("reply", ["撤回第二项", "撤回他人上次的决定", "撤回外部组先前的意见"])
def test_retraction_object_must_match_the_previous_decision(reply):
    data, key, prop = ask()
    data, mem, rev = resume(data, "第一项", issue=key)
    accepted = store(data, mem, rev, draft(prop["variants"][0]))
    _, later, _ = resume(accepted, reply, issue=key, kind="correction", discover=True)
    assert later.answers[0]["state"] == "decision"
    assert later.ledger["excluded"][0]["current"]


def test_interview_and_original_choice_survive_an_unrelated_relogin_and_implicit_reselection():
    data, key, prop = ask()
    data, mem, rev = resume(data, "第一项", issue=key)
    accepted = store(data, mem, rev, draft(prop["variants"][0]))
    restored = store(*resume(accepted))
    _, later, _ = resume(restored, "我改选第二项。", kind="correction", discover=True)
    assert later.new.get("choice") == 1
    assert later.new["interview"] == later.answers[0]["interview"]
    assert not later.protect(draft(prop["variants"][1]))
    assert later.protect(draft(prop["variants"][0]))


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("reply,choice", [("分子计数", 0), ("我同意分子按 {field} 求和", 1),
                                            ("分子不同意计数", None), ("分子反对按 {field} 求和", None)])
def test_an_aggregation_mention_is_not_an_instruction(domain, reply, choice):
    from app.tally.host.learn_knowledge import choose

    name, field, _ = domain
    data = start(name)
    one = rule([], "按记录", "分子计数")
    two = deepcopy(one)
    two.update(meaning="按总量", left=dict(op="sum", field=field, where=[]))
    assert choose(reply.format(field=field), draft(one, two), ["left"], Sources(data)) == choice
