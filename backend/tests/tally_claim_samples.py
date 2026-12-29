"""Synthetic offer projections and measured contrasts. No selection, signature or model call."""
from copy import deepcopy
from fractions import Fraction
from itertools import product
import json
from types import SimpleNamespace

import pytest

from app.tally.contracts import Period, Refusal, digest
from app.tally.host import (
    active_learning, learn_consequences, learn_inquiry, learn_inventory, learn_reextract,
    learn_registration as registry, learn_signing, learning_events, learning_turn, trials,
)
from app.tally.tsm.graph import compile_rule
from tests.tally_logic_samples import cite, members, tree, unsigned


def issue(quote, slot, question, kind="decision"):
    return dict(quote=quote, slot=slot, question=question, kind=kind, impact="")


def projection(data, *, actor="editor"):
    task = SimpleNamespace(state=data, id="u", revision=len(data["learning_events"]), actor_id=actor)
    return learn_signing.projection(task)


def visible(data):
    event = projection(data)
    state = event["current"]
    view = registry.present(state, event, allowed=False)
    assert view and view["status"] == "open" and view["confirmed_option"] is None
    assert not view["actions"] and not view["receipt"]["registration_id"]
    assert learn_signing.issue_of(event) == view["issue_id"]
    return view


def freeze(data, prop, *, question="", issues=(), references=None):
    """Freeze only an open proposal. Empty iterations retain original materials and earlier events."""
    source = {k: deepcopy(data[k]) for k in ("object", "zone", "tables", "materials", "answers") if k in data}
    text = source["materials"]
    if prop:
        raw = deepcopy(prop)
        raw["question"] = question or ("采用哪项执行条件？" if len(prop["variants"]) > 1 else "")
        for variant in raw["variants"]:
            # Bind each complete sample, including the original wording of unresolved questions.
            variant.update(quote=text, population=tree(variant["population"]))
            for slot in ("left", "right"):
                if variant[slot]:
                    variant[slot]["where"] = tree(variant[slot]["where"])
        raw["grounding"] = dict(version=1, claims=references or [
            dict(kind="requirement", slot="goal", start=0, quote=text)])
        source.update(active_learning.candidate(source, dict(raw, issues=list(issues))))
        for index in range(len(prop["variants"])):
            assert registry.execution(source["proposal"], index) == registry.execution(prop, index)
        for item in issues:
            assert cite(text, [(text.index(item["quote"]), item["quote"])]) == [item["quote"]]
    elif question:
        source.update(active_learning.candidate(source, dict(question=question, issues=list(issues))))
    chain = data.get("learning_events", [])
    revision = len(chain) + 1
    learn_inventory.pin("u", source)
    registry.propose(source, "u", revision, "editor")
    history = learning_events.append(chain, task_id="u", actor_id="editor", revision=revision,
                                     action_id=f"draft-{revision}", kind="propose", payload=source)
    result = json.loads(json.dumps(dict(source, learning_events=history)))
    assert projection(result)["current"] == source
    assert history[:-1] == chain and all(e["kind"] == "propose" for e in history)
    unsigned(result)
    if prop:
        assert visible(result)["status"] == "open"
    else:
        assert "mandate" not in result
    return result


def reply(data, response, *, target="", kind="decision", scope="", prop=None, question="", issues=(), empty=False):
    """Attach ordinary text only. Never convert a reply, including an ordinal, into an option selection."""
    prior = projection(data)
    original = deepcopy(prior["current"])
    action = f"draft-{prior['revision'] + 1}"
    inputs = dict(response=response, answer_kind=kind, scope=scope, issue_id=target)
    pending = SimpleNamespace(kind="answer", body=SimpleNamespace(selection=None), revision=prior["revision"] + 1,
                              actor="editor", uid="u", action_id=action, usage={},
                              answers_hash=digest(original.get("answers", [])), incoming=inputs)
    current = deepcopy(data)
    learning_turn.Turn.attach_answer(pending, current, prior)
    entry = current["answers"][-1]
    assert entry == dict(inputs, kind="supplement", action=action, actor="editor",
                         revision=pending.revision, prior_head=prior["head"])
    assert pending.usage["supplement"] == digest(entry)
    with pytest.raises(Refusal) as stale:
        learning_turn.Turn.attach_answer(pending, deepcopy(data), prior)
    assert stale.value.code == "stale_issue"
    assert current.get("proposal") == original.get("proposal") and current["materials"] == original["materials"]
    assert projection(data)["current"] == original
    assert learn_reextract._withheld(current) == list(range(len(current["answers"])))
    if prop is None and not empty:
        prop = original.get("proposal")
        question = question or original.get("question", "")
        issues = issues or original.get("notices", [])
    result = freeze(current, prop, question=question, issues=issues)
    assert result["inventory"]["version"] != data["inventory"]["version"]
    if data.get("mandate") and result.get("mandate"):
        assert visible(result)["issue_id"] != visible(data)["issue_id"]
        assert not {o["id"] for o in visible(data)["options"]} & {o["id"] for o in visible(result)["options"]}
    return result


def items(data, index=0):
    rows = visible(data)["options"][index]["items"]
    result = {row["label"]: row for row in rows}
    assert len(rows) == len(result) == len({r["id"] for r in rows})
    return result


def changed(before, after, i=0, j=0):
    """Atom identities persist across open offers iff scope, path and value are unchanged."""
    assert registry.scope_of(before) == registry.scope_of(after)
    left, right = items(before, i), items(after, j)
    delta = set(left).symmetric_difference(right)
    for path in left.keys() & right.keys():
        same = left[path]["value"] == right[path]["value"]
        assert (left[path]["id"] == right[path]["id"]) == same
        if not same:
            delta.add(path)
    return delta


def measured(data):
    """Actual TSM and TSE outputs. Independent member sets and exact reductions for the full cross."""
    prop = data["proposal"]
    variants = prop["variants"]
    task = SimpleNamespace(state=data, id="u", revision=len(data["learning_events"]))
    defs = [compile_rule(task, i, "fixture") for i in range(len(variants))]
    period = Period(start="2026-05-17", end="2026-05-18")
    base, expected = [], []
    for i, (level, tag, zone) in enumerate(product(range(3, 11), "ABU", "ABP")):
        key = dict(day="2026-05-17", asset=str(i))
        base.append(dict(row=dict(key, level=level, zone=zone, tag=tag), index=i, query_id="actual"))
        expected.append(dict(row=key, index=i, query_id="expected"))
    inputs = dict(base=base, expected=expected)
    results, witnesses = zip(*(trials._result(d, inputs, period) for d in defs))
    columns = data["tables"][prop["fact"]["table"]]["columns"]
    rows = [item["row"] for item in base]
    for variant, result, witness in zip(variants, results, witnesses, strict=True):
        assert "issue" not in result and result["proof"]["complete"], result
        assert len(witness) == result["proof"]["observed"] == result["proof"]["expected"] == 72
        totals = {}
        for slot in ("left", "right"):
            term = variant[slot]
            if not term:
                continue
            keys = members(columns, rows, variant["population"], term["where"])
            assert {asset for (_, asset), values in witness.items() if values.get(slot)} == keys
            totals[slot] = len(keys) if term["op"] == "count" else sum(rows[int(k)][term["field"]] for k in keys)
            assert result["inputs"][slot]["value"] == str(totals[slot])
        assert result["value"] == str(Fraction(totals["left"], totals.get("right", 1)))
    feedback = trials._feedback(defs, None, results, witnesses, period)
    assert all(feedback["effects"]["complete"])
    return feedback


def contrasts(data, *, observe=True):
    prop = data["proposal"]
    decisions = learn_consequences.compare(
        prop["variants"], scope=registry.scope_of(data), fingerprint=digest(prop),
        feedback=measured(data) if observe else None)
    assert len({d["id"] for d in decisions}) == len(decisions)
    return {d["position"]: d for d in decisions}


def question_key(data, decision):
    """Pure no-consent interview planning. No interview is dispatched or charged."""
    assert decision["status"] == "necessary"
    turn = SimpleNamespace(consent=None, kind="answer", past=[], usage={})
    question, reason = learn_inquiry._interview(turn, [decision], registry.scope_of(data),
                                                dict(start="2026-05-17", end="2026-05-18"))
    assert (question, reason) == ("", "manual_only") and not turn.usage
    return decision["question_id"]
