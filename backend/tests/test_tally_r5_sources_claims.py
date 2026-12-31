"""Coordinate and dependency checks with no decision or approved state."""
from copy import deepcopy

import pytest

from app.api.deps import Principal
from app.db.base import SessionLocal
from app.tally.contracts import Refusal, digest
from app.tally.host import active_learning, agent, learning_turn
from tests.tally_source_controls import audit, role_check, span
from tests.test_tally_learning_checks import checks  # noqa: F401


def test_a_correction_binds_its_own_location_without_using_an_old_or_adjacent_operand():
    old, fixed, other = "分子仅计 grade>=7", "分子仅计 grade>=9", "分子仅计 grade>=6"
    text = "。".join([old, fixed, other])+"。"
    state = dict(materials=text, tables={"Q": dict(table="visits",
                                                  columns=dict(grade="INTEGER", tag="TEXT", day="DATE"))})
    term = dict(op="count", where=dict(field="grade", op="ge", values=[9]))
    claim = dict(slot="left.grade", kind="condition", op="ge", values=[9],
                 quote=fixed, start=span(text, fixed)["start"])
    proposal = dict(name="次数", unit="次", fact=dict(table="Q", day="day", keys=["tag"]),
                    axes={}, variants=[dict(meaning="次数", quote=fixed, left=term)],
                    grounding=dict(version=1, claims=[claim]))
    result = active_learning.candidate(state, proposal)
    assert result["locations"] == [[claim["start"], claim["start"] + len(fixed)]]
    assert result["grounding"]["claims"][0]["start"] == claim["start"]
    rows = [("prior", "rule", False, old), ("current", "rule", True, fixed)]
    assert role_check(text, rows, [span(text, fixed)])["proofs"][0]["evidence"] == ["current"]
    for wrong in (old, other):
        updated = deepcopy(proposal)
        updated["grounding"]["claims"][0]["start"] = span(text, wrong)["start"]
        with pytest.raises(agent.Repair, match="原文"):
            active_learning.candidate(state, updated)
        assert audit(text, (span(text, wrong), fixed))["rejected"]
        check = role_check(text, rows, [span(text, wrong)])
        assert check["proofs"][0]["state"] == "unknown"
    assert not role_check(text, rows[:-1], [span(text, fixed)])["proofs"][0]["evidence"]


async def test_projection_receipt_tracks_both_sides_but_ignores_an_unrelated_catalog_change(checks, monkeypatch):
    state, turn, tools = checks
    request = dict(table="T1", keys=["band", "slot"], day="d",
                   other_table="T2", other_keys=["stripe", "pos"], other_day="stamp")
    tool = tools["check_correspondence"]
    await tool.ainvoke(request)
    receipt, = state["probes"][0]["receipts"]  # Same physical file, two branches.
    assert {tag: set(mapping) for tag, mapping in receipt["layout"].values()} == {
        "T1": {"d", "band", "slot"}, "T2": {"stamp", "stripe", "pos"}}
    assert not receipt["truncated"]
    original, = turn.calls
    tables = state["tables"]
    assert original["tables"] == digest({tag: tables[tag] for tag in ("T1", "T2")})
    # A probe identity is narrower than the authorized whole-study scope.
    # Observe the next requested identity *before* any read of a changed pin.
    proposed = []

    async def observe(kind, key, read):
        assert kind == "probe"
        proposed.append(key)
        raise Refusal("read_timeout", "停止在派发前")

    monkeypatch.setattr(turn, "evidence", observe)
    for tag in ("T3", "T2", "T1"):
        old = tables[tag]
        tables[tag] = dict(old, snapshot_id="replacement")
        try:
            assert (await tool.ainvoke(request))["status"] == "deferred"
            assert (original == proposed[-1]) is (tag == "T3")
        finally:
            tables[tag] = old
    async with SessionLocal() as db:
        p = Principal(username=None, via="off")
        vector, _ = await learning_turn.scope(db, p, dict(state, zone="UTC"))
        with pytest.raises(Refusal) as stale:
            await learning_turn.scope(db, p, dict(state, zone="Asia/Shanghai", resources=dict(scope=vector)))
        assert stale.value.code == "scope_changed"
