"""Physical citations and scoped two-sided measurements for the public R7 studies."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from app.db.base import new_id
from app.db.models import DataSource
from app.tally.contracts import Refusal, digest
from app.tally.host import (
    active_learning, agent, learn_coverage, learn_eligibility, learn_inventory, learn_signing, learning, learning_events,
)
from tests.m6_interviews import Revision, reply
from tests.m6_studies import snapshot


def coordinates(revision, quote, start=None):
    """Check the submitted literal against a host-enumerated line and original version."""
    state = revision.state
    text = state["materials"]
    start = text.index(quote) if start is None else start
    end = start + len(quote)
    inputs = learn_inventory._inputs(revision.view["id"], state)
    plan = learn_coverage.inventory(**inputs)
    assert plan["version"] == state["inventory"]["version"]
    unit, = [u for u in plan["units"] if u["source_id"] == "original"
             and u["position"]["start"] <= start < end <= u["position"]["end"]]
    citation = dict(source_id="original", unit_id=unit["id"], version=unit["version"],
                    item_id="literal", position=dict(start=start, end=end), value=quote)
    report = learn_coverage.check(**inputs, citations=[citation])
    assert not report["rejected"] and len(report["partial"] + report["matched"]) == 1
    assert report["semantic_coverage"] == "unknown" and report["registry"] is None
    assert text[start:end] == quote
    return inputs, citation


def rejected(inputs, citation, reason, **changes):
    result = learn_coverage.check(**inputs, citations=[dict(citation, **changes)])
    assert result["rejected"] == [dict(index=0, reason=reason)]


def damaged(revision, edit):
    entry = revision.event.entry
    row = SimpleNamespace(**entry, id=entry["event_id"], study_id=entry["task_id"], delta=entry["payload"],
                          parent_digest=revision.events[-2]["head"] if len(revision.events) > 1 else "")
    payload = deepcopy(revision.state)
    assert learning_events.project_row(row, payload)["head"] == entry["head"]
    edit(payload)
    with pytest.raises(Refusal) as error:
        learning_events.project_row(row, payload)
    assert error.value.code == "invalid_history"


def invalid(revision, plan, *, message=None):
    with active_learning.without_hints(), pytest.raises(agent.Repair, match=message):
        active_learning.candidate(revision.state, plan)


def no_independent_basis(revision):
    assert revision.view["progress"]["can_submit"] is False
    assert revision.view["progress"]["verification"]["submit"] is False
    assert any(g["reason"] == "current_independent_basis_required" for g in revision.state["inquiry"]["gaps"])
    assert revision.view["resources"]["used"]["registration_actions"] == 0
    assert revision.view["progress"]["verification"]["inventory"]["semantic_coverage"] == "unknown"


async def run(flow, text, plan, *, groups=None, labels=(), tools=()):
    """Each group of synthetic tables belongs to one disposable, pinned upload."""
    if groups is None:
        choices = flow.body.sources
    else:
        choices = []
        for group in groups:
            choices.extend(await snapshot(flow, group))
        if labels:
            async with flow.sessions() as session:
                for choice, name in zip(choices, labels, strict=True):
                    row = await session.get(DataSource, choice.source_id)
                    row.name = name
                await session.commit()
    flow.body = learning.Begin(materials=text, zone="UTC", sources=choices, consent=flow.consent,
                               share_values=bool(tools), request_id=new_id())
    flow.plan = deepcopy(plan)
    flow.script(plan)
    flow.transport.responses[:0] = [reply(json.dumps(t, ensure_ascii=False)) for t in tools]
    async with flow.sessions() as session:
        with active_learning.without_hints():
            view = await learning.begin(session, flow.actor, flow.body)
    assert not view["progress"]["can_submit"] and not flow.transport.responses
    async with flow.sessions() as session:
        row = await learning.study(session, flow.actor, view["id"], view["revision"])
        assert row.learning_head == learn_signing.projection(row)["head"] and not learn_eligibility.current(row)
        with active_learning.without_hints():
            assert learning.view(row) == view and not learn_eligibility.current(row)
        result = Revision(view, row.state["learning_events"])
    assert result.state["materials"] == text and result.event["kind"] == "propose"
    assert not result.state["hint_receipt"]["enabled"]
    no_independent_basis(result)
    parsed = active_learning.candidate(result.state, plan)
    for name in ("proposal", "locations", "grounding"):
        assert parsed.get(name) == result.state.get(name)
    if trial := result.state.get("trial"):
        assert learn_eligibility.receipts_match(trial)
        expected = {(view["tables"][plan[role]["table"]]["source_id"],
                     view["tables"][plan[role]["table"]]["snapshot_id"]) for role in ("fact", "roster")}
        assert {(r["source_id"], r["snapshot"]) for r in trial["receipts"]} == expected
        assert learn_inventory.audit(view["id"], result.state)["rejected"] == 0
        assert trial["rule"] == digest(result.state["proposal"])
    return result


def source(slot, table, quote, **position):
    return dict(kind="source", slot=slot, table=table, quote=quote, **position)


def identity(table, field, quote, *, day=False, **position):
    return dict(kind="identity", slot="time" if day else "identity", table=table,
                field=field, quote=quote, **position)


def endpoints(title, day, keys, *, right=None, claims=(), quote=None, **notes):
    quote = quote or title + "计数"
    if claims:
        notes["grounding"] = dict(version=1, claims=list(claims))
    return dict(name=title, unit="", axes={}, fact=dict(table="T1", day=day, keys=list(keys)),
                roster=dict(table="T2", day=day, keys=list(right or keys)),
                variants=[dict(meaning=quote, quote=quote, left=dict(op="count"))], **notes)
