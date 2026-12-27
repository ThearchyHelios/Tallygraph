"""Unqualified source conditions and the actual position of a displayed choice."""
from copy import deepcopy

import pytest

from app.tally.host.learn_knowledge import offered_choices
from app.tally.host.learn_review import differing, effects
from tests.test_tally_r5_decision import draft, predicate, resume, start, store


DOMAINS = [("涂装件数", "finish", "matte", "gloss", "count"),
           ("潮汐流量", "reach", "inner", "outer", "sum")]


def present(domain, *, reverse=False, sibling=False):
    name, field, first, second, op = domain
    data = start(name)
    for table in data["tables"].values():
        table["columns"] = {field: "TEXT", "volume": "INTEGER", "lot": "TEXT",
                            "date": "DATE", "unit_id": "TEXT"}
    source = f"条件采用 {field}={first} 还是 {field}={second} 待定"
    other = "条件采用 lot=full 还是 lot=split 待定"
    data["materials"] = ("记录计数。" if op == "count" else "对 volume 求和。") + source + "。"
    if sibling:
        data["materials"] += other + "。"
    data, mem, review = resume(data, discover=True)
    question = f"条件 {field} 采用哪种解释？"
    variants = []
    for value in ((second, first) if reverse else (first, second)):
        atom = predicate(field, "eq", value)
        variants.append(dict(meaning=value+"类", quote=source, population=[], right=None, left=dict(
            op=op, field="volume" if op == "sum" else None, where=[[atom]])))
    proposal = dict(draft(*variants), unit="", name=name, question=question)
    plans = effects(proposal)
    item = mem.issue("left."+field, "decision", question, refs=[mem.book.cite(source)],
                     paths=differing(plans), options=plans)
    assert item["slot"] == "condition."+field, mem.issues
    assert item["paths"] == ["left."+field]
    assert len(mem.pending()) == (2 if sibling else 1), mem.issues
    mem.asked(item, question)
    state = store(data, mem, review, proposal)
    offer = offered_choices(state, item["id"])
    assert offer == {"question": question, "revision": 1, "variants": variants}
    return state, item["id"], proposal


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("reply,index", [
    ("第一输入采用第二项", 1),
    ("我选择第二项", 1),
    ("第一输入，我选第二项。", 1),
    ("第一输入我选择第二项。", 1),
    ("我选择第一输入的第二项。", 1),
    ("第一输入的 {f} 选第二项。", 1),
    ("第一输入条件采用第二项。", 1),
    ("我选第二项，用于第一输入。", 1),
    ("{f}：选择第一个。", 0),
    ("输入选第二项。", 1),
    ("第一输入采用第一项。", 0),
])
def test_one_input_choice_survives_retrieval(domain, reply, index):
    field = domain[1]
    state, key, proposal = present(domain)
    events = deepcopy(state["knowledge"]["events"])
    data, mem, review = resume(state, reply.format(f=field), issue=key, discover=True)
    assert mem.new.get("interview") == events[0]["id"]
    assert mem.new["state"] == "decision", mem.new
    assert mem.new["choice"] == index and mem.new["applies"] == ["left."+field]
    assert mem.book.read(mem.new["selector"]) and not mem.pending()
    selected = dict(proposal, variants=[proposal["variants"][index]], question="")
    assert not mem.protect(selected)
    assert mem.protect(dict(selected, variants=[proposal["variants"][1-index]]))
    path = mem.book.cite(selected["variants"][0]["quote"])
    assert not review.check({"proposal": selected, "locations": [path[:2]]}, {})
    saved = store(data, mem, review, selected)
    _, again, _ = resume(saved, discover=True)
    assert again.new is None and not again.pending()
    assert again.answers == mem.answers
    assert again.ledger["events"][:len(events)] == events
    assert sum(e["kind"] == "asked" for e in again.ledger["events"]) == 1


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("reply,scope", [
    ("我选第二项", "right.{f}"), ("我选第二项", "population"), ("第一输入选第二项", "分母"),
    ("第一输入选第二项", "left.lot"), ("第二输入选择第一项", ""), ("总体选择第二项", ""),
    ("我反对第一输入选第二项", ""), ("第一输入不同意第二项", ""),
    ("第一输入，别人选择第二项", ""), ("第一输入采用第二项，第一输入采用第一项", ""),
    ("第一输入选择第二项，即 {f}={first}", ""), ("第一输入还是第二输入，选择第二项", ""),
    ("先讨论第一输入，第二项", ""), ("我选择第一输入的第二项吗？", ""),
    ("第一输入的 lot 选第二项", ""), ("第一输入", ""), ("第一输入暂缓，选择第二项", ""),
])
def test_an_ordinal_needs_consent_and_an_unchanged_position(domain, reply, scope):
    state, key, _ = present(domain)
    data, mem, rev = resume(state, reply.format(f=domain[1], first=domain[2]), issue=key,
                            scope=scope.format(f=domain[1]), discover=True)
    stored = store(data, mem, rev)
    _, later, _ = resume(stored, discover=True)
    assert later.answers[-1]["state"] != "decision" and not later.answers[-1]["applies"]
    assert [r["id"] for r in later.pending()] == [key]
    assert not later.ledger["excluded"]


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("defer_first", [True, False])
def test_one_question_one_contrast_with_another_item_deferred(domain, reverse, defer_first):
    state, key, prop = present(domain, reverse=reverse, sibling=True)
    first = f"第一输入 {domain[1]} 选第二项"
    held = "lot 的条件暂缓"
    reply = "；".join([held, first] if defer_first else [first, held])
    state["proposal"]["variants"].reverse()
    data, mem, rev = resume(state, reply, issue=key, discover=True)
    assert mem.new["state"] == "decision" and mem.new["partial"], mem.new
    assert mem.new["choice"] == 1 and mem.new["applies"] == ["left."+domain[1]]
    assert mem.book.read(mem.new["selector"]) == "第二项"
    assert mem.book.read(mem.new["basis"]) == first
    assert mem.unusable(mem.book.cite(held))
    open_item, = mem.pending()
    assert open_item["slot"] == "condition.lot"
    assert not mem.protect(dict(prop, variants=[prop["variants"][1]]))
    assert mem.protect(dict(prop, variants=[prop["variants"][0]]))
    _, later, _ = resume(store(data, mem, rev), discover=True)
    assert later.answers == mem.answers and later.pending() == [open_item]
