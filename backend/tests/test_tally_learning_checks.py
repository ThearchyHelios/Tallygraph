"""Fresh, local projection exercises. No candidate, model or external data required."""
import json
import sqlite3

import pytest
from pydantic import ValidationError

from app.api.deps import Principal
from app.db.base import SessionLocal
from app.tally.contracts import Refusal
from app.tally.host import agent, learning, learning_checks


class Turn:
    def __init__(self, share=True):
        self.share_values = share
        self.calls = []

    async def evidence(self, kind, key, read):
        assert kind == "probe"
        self.calls.append(key)
        return json.loads(json.dumps(await read(), allow_nan=False))


@pytest.fixture
async def checks(tmp_path, scratch_source):
    path = tmp_path / "logic.sqlite"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE cells (d TEXT, band TEXT, slot INTEGER, tag TEXT, n INTEGER, hidden TEXT);
            INSERT INTO cells VALUES
                ('2031-06-01', '001', 1, 'x', 0, 'private'),
                ('2031-06-01', '001', 2, 'y', 1, 'private'),
                ('2031-06-01', '1', 1, 'x', 2, 'private'),
                ('2031-06-02', '001', 1, 'x', NULL, 'private');
            CREATE TABLE grid (stamp TEXT, stripe TEXT, pos INTEGER);
            INSERT INTO grid VALUES
                ('2031-06-01', '001', 1),
                ('2031-06-01', '001', 2),
                ('2031-06-01', '1', 3),
                ('2031-06-02', '001', 1);
            CREATE TABLE gaps (k TEXT, v TEXT);
            INSERT INTO gaps VALUES (NULL, 'b'), (' ', 'q'), ('a', 'w'), ('a', NULL);
            CREATE TABLE blank (k TEXT);
        """)
    db.close()
    sid = await scratch_source("generic_grid_check", path, schema=True, options={"mask_columns": ["hidden"]})
    p = Principal(username=None, via="off")
    async with SessionLocal() as s:
        state = {"tables": await learning.tables(s, [
            learning.Source(source_id=sid, table=k) for k in ("cells", "grid", "gaps", "blank")], p)}
        turn = Turn()
        tools = learning_checks.make_tools(s, p, state, turn)
        assert all(t.description and t.get_input_schema().model_json_schema()["additionalProperties"] is False
                   for t in tools)
        yield state, turn, {t.name: t for t in tools}


async def test_profile_and_composite_dependencies(checks):
    state, turn, tools = checks
    profile = await tools["profile"].ainvoke({"table": "T1", "columns": ["band", "n"]})
    assert profile["summary"]["band"]["common"] == [["001", 3], ["1", 1]]
    assert profile["summary"]["n"]["nulls"] == 1
    args = {"table": "T1", "keys": ["band"], "day": "d", "dependent": "tag"}
    coarse = (await tools["check_identity"].ainvoke(args))["summary"]
    assert coarse["uniqueness"] == coarse["dependency"] == "counterexample"
    assert coarse["duplicate_keys"] == coarse["conflicts"] == 1
    assert coarse["conflict_examples"] == [["2031-06-01", "001"]]
    assert set(coarse["conflicting_values"][0]) == {"x", "y"}
    fine = await tools["check_identity"].ainvoke({**args, "keys": ["band", "slot"]})
    assert fine["summary"]["uniqueness"] == fine["summary"]["dependency"] == "no_counterexample"
    assert fine["summary"]["distinct"] == 4 and "完整性" in fine["limit"]
    assert len(turn.calls) == len(state["probes"]) == 3 and "proposal" not in state
    for record in state["probes"]:
        assert record["receipts"][0]["truncated"] is False and record["vector"]
        assert "private" not in json.dumps(record)


async def test_bidirectional_check_keeps_identity_and_missing_evidence_separate(checks):
    _, _, tools = checks
    both = await tools["check_correspondence"].ainvoke(dict(
        table="T1", keys=["band", "slot"], day="d", other_table="T2", other_keys=["stripe", "pos"], other_day="stamp"))
    result = both["summary"]
    assert result["matched"] == 3 and result["key_sets"] == "counterexample"
    assert result["one_to_one"] == "counterexample"
    assert result["left_to_right"] == result["right_to_left"] == {
        "containment": "counterexample", "target_unique": "no_counterexample",
        "no_inflation": "no_counterexample", "matched_rows": 3, "unmatched_nonnull_rows": 1,
        "inner_rows": 3, "excess_rows": 0,
    }
    assert result["left_examples"] == [["2031-06-01", "1", "1"]]
    assert result["right_examples"] == [["2031-06-01", "1", "3"]]
    gaps = await tools["check_correspondence"].ainvoke(dict(table="T3", keys=["k"], other_table="T4", other_keys=["k"]))
    assert gaps["summary"]["key_sets"] == "insufficient"
    assert gaps["summary"]["left_to_right"]["containment"] == "insufficient"
    assert gaps["summary"]["left"]["incomplete"] == 2 and gaps["summary"]["right"]["rows"] == 0
    ambiguity = await tools["check_identity"].ainvoke(dict(table="T3", keys=["k"], dependent="v"))
    assert ambiguity["summary"]["uniqueness"] == "counterexample"
    assert ambiguity["summary"]["dependency"] == "insufficient"


async def test_directed_join_rejects_multiplication_of_only_some_keys(checks):
    state, _, tools = checks
    args = dict(table="T1", keys=["band"], other_table="T2", other_keys=["stripe"])
    summary = (await tools["check_correspondence"].ainvoke(args))["summary"]
    forward = summary["left_to_right"]
    assert forward["containment"] == "no_counterexample"
    assert forward["no_inflation"] == forward["target_unique"] == "counterexample"
    assert (forward["matched_rows"], forward["inner_rows"], forward["excess_rows"]) == (4, 10, 6)
    assert "proposal" not in state and "mandate" not in state


def test_lost_and_multiplied_records_do_not_cancel_out():
    from collections import Counter
    def pair(*keys):
        return Counter(keys), {"duplicate_keys": len(set(keys)) != len(keys), "incomplete": 0}
    a, b = pair("x", "y"), pair("x", "x")
    forward = learning_checks._direction(a, b, True)
    assert forward["inner_rows"] == 2 and forward["unmatched_nonnull_rows"] == forward["excess_rows"] == 1
    assert forward["containment"] == forward["no_inflation"] == "counterexample"
    reverse = learning_checks._direction(b, a, True)
    assert reverse["containment"] == reverse["target_unique"] == reverse["no_inflation"] == "no_counterexample"
    separate = learning_checks._direction(a, b, False)
    assert separate["inner_rows"] is None and separate["target_unique"] == "incomparable"


@pytest.mark.parametrize("unknown", [False, True])
async def test_timeout_defers_check_and_preserves_unresolved_dispatch(checks, monkeypatch, unknown):
    state, turn, tools = checks
    turn.usage = {"reads": [{"status": "unknown" if unknown else "refused"}]}

    async def timeout(*_):
        raise Refusal("read_timeout", "test")

    monkeypatch.setattr(turn, "evidence", timeout)
    args = dict(table="T1", keys=["band"], other_table="T2", other_keys=["stripe"])
    if unknown:
        with pytest.raises(Refusal) as exc:
            await tools["check_correspondence"].ainvoke(args)
        assert exc.value.code == "read_timeout"
    else:
        result = await tools["check_correspondence"].ainvoke(args)
        assert result["status"] == "deferred" and "summary" not in result
    assert state["probes"][-1]["status"] == "deferred"
    assert "receipts" not in state["probes"][-1]
    assert "proposal" not in state


async def test_conditional_contrast_uses_three_valued_predicates(checks):
    _, turn, tools = checks
    args = dict(table="T1", columns=["slot", "tag"], where={"all": [
        {"field": "n", "op": "ge", "values": [1]}, {"not": {"field": "band", "op": "eq", "values": ["1"]}}]},
        against={"field": "tag", "op": "eq", "values": ["x"]})
    result = (await tools["check_distribution"].ainvoke(args))["summary"]
    assert result["matched"] == result["unknown"] == 1
    assert result["common"] == [[["2", "y"], 1]]
    assert result["contrast"] == {"both": 0, "neither": 0, "where_only": 1, "against_only": 2, "unknown": 1}
    assert result["witness_columns"] == ["slot", "tag", "band", "n"]
    assert result["examples"]["where_only"] == [["2", "y", "001", "1"]]
    assert turn.calls[0]["args"]["against"] == args["against"]


async def test_null_samples_and_nonmatching_distribution_remain_distinct(checks):
    _, _, tools = checks
    distribution = tools["check_distribution"]
    result = await distribution.ainvoke(dict(table="T1", columns=["n"], where={"field": "tag", "op": "present"},
                                            against={"field": "tag", "op": "is_null"}))
    assert result["summary"]["contrast"]["where_only"] == 4
    assert len(result["summary"]["examples"]["where_only"]) == 3
    empty = await distribution.ainvoke(dict(table="T4", columns=["k"]))
    assert empty["summary"]["common"] == [] and "完整性" in empty["limit"]


async def test_standard_harness_injects_only_tool_result(checks):
    from agentlab_harness.agent import AgentProfile
    from agentlab_harness.agent.structured import run_structured
    from langchain_core.messages import AIMessage

    _, turn, tools = checks
    replies = iter([{"tool": "profile", "args": {"table": "T1", "columns": ["hidden"]}},
                    {"tool": "check_identity", "args": {"table": "T1", "keys": ["slot"]}},
                    {"done": True}])
    trace = []

    class Scripted:
        async def ainvoke(self, messages):
            assert all("private" not in m.content and "receipts" not in m.content for m in messages)
            return AIMessage(content=json.dumps(next(replies)))

    async def finish(obj):
        return obj

    output = await run_structured(AgentProfile("semantic", system_prompt="", max_steps=3), Scripted(), {},
                                  list(tools.values()), finish, trace)
    assert output == {"done": True} and len(turn.calls) == 1
    assert [event["action"] for event in trace] == ["repair", "check_identity", "submit"]


async def test_no_model_data_and_no_dispatch_without_consent(checks):
    state, turn, tools = checks
    turn.share_values = False
    for name, args in (("profile", dict(columns=["n"])), ("check_identity", dict(keys=["band"])),
                       ("check_correspondence", dict(keys=["band"], other_table="T2", other_keys=["stripe"])),
                       ("check_distribution", dict(columns=["band"]))):
        value = await tools[name].ainvoke({"table": "T1", **args})
        assert value["status"] == "permission" and "summary" not in value
    assert not turn.calls and all(p["status"] == "permission" for p in state["probes"])


async def test_rejects_bad_scope_before_reads(checks):
    state, turn, tools = checks
    assert "hidden" not in state["tables"]["T1"]["columns"]
    for name, args in (
        ("profile", dict(table="T1", columns=["hidden"])),
        ("profile", dict(table="cells", columns=["n"])),
        ("profile", dict(table="T1", columns=["n"], actor="intruder")),
        ("check_identity", dict(table="T1", keys=["band", "band"])),
        ("check_correspondence", dict(table="T1", keys=["band"], other_table="T2", other_keys=["stripe"], day="d")),
        ("check_correspondence", dict(table="T1", keys=["band"], other_table="T1", other_keys=["slot"])),
        ("check_distribution", dict(table="T1", columns=["n"], where={"field": "hidden", "op": "present"})),
        ("check_distribution", dict(table="T1", columns=["n"], where={"sql": "forbidden"})),
        ("check_distribution", dict(table="T1", columns=["n"], types={"hidden": "text"})),
    ):
        with pytest.raises((agent.Repair, ValidationError)):
            await tools[name].ainvoke(args)
    assert not turn.calls


async def test_scope_revocation_cannot_be_ignored(checks, monkeypatch):
    state, turn, tools = checks

    async def deny(kind, key, read):
        raise Refusal("scope_changed", "权限已变化", status=403)

    monkeypatch.setattr(turn, "evidence", deny)
    with pytest.raises(Refusal) as failure:
        await tools["profile"].ainvoke(dict(table="T1", columns=["n"]))
    assert failure.value.status == 403
    assert state["probes"][-1]["status"] == "refused" and "summary" not in state["probes"][-1]


async def test_driver_diagnostics_never_reach_probe_trace(checks, monkeypatch):
    state, turn, tools = checks

    async def broken(*_):
        raise OSError("private file path")

    monkeypatch.setattr(learning, "read_trial", broken)
    with pytest.raises(Refusal) as failure:
        await tools["profile"].ainvoke(dict(table="T1", columns=["n"]))
    assert failure.value.code == "trial_read_failed" and len(turn.calls) == 1
    assert "private" not in json.dumps([state["probes"], failure.value.wire()])


async def test_snapshot_membership_uses_the_whole_dated_key_and_declared_types(checks):
    state, _, tools = checks
    summary = (await tools["check_distribution"].ainvoke(dict(
        table="T1", columns=["d", "band", "slot"],
        types={"d": "date", "band": "identity", "slot": "identity"})))["summary"]
    assert summary["unknown"] == summary["excluded"] == 0
    assert summary["matched"] == summary["distinct"] == len(summary["common"]) == 4
    assert {tuple(values) for values, n in summary["common"] if n == 1} == {
        ("2031-06-01", "001", "1"), ("2031-06-01", "001", "2"),
        ("2031-06-01", "1", "1"), ("2031-06-02", "001", "1")}
    probe, = state["probes"]
    assert probe["receipts"][0]["truncated"] is False and probe["vector"]
    assert "private" not in json.dumps(probe)
