"""Technical comparisons on new local inputs, with the host turn supplied by a test double."""
import hashlib
import json
import sqlite3
from copy import deepcopy
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.api.deps import Principal
from app.db.base import SessionLocal, new_id, utcnow
from app.db.models import DataSource, SourceSnapshot
from app.tally.contracts import Period, Refusal, digest
from app.tally.host import learning, trials
from app.tally.tsm.graph import compile_rule
from app.tally.tsm.knowledge import Proposal


class Turn:
    uid = "technical_trial"
    revision = 1

    def __init__(self):
        self.keys = []

    async def evidence(self, kind, key, read):
        assert kind == "trial"
        self.keys.append(json.loads(json.dumps(key)))
        return json.loads(json.dumps(await read(), allow_nan=False))


def variant(field="a", code=None, divisor=None, *, test="eq", population=False):
    where = [[dict(field="code", op=test, values=[code])]] if code else []
    return dict(meaning="条件输入", quote="核对两个输入", population=where if population else [],
                left=dict(op="sum", field=field, where=[] if population else where),
                right=dict(op="sum", field=divisor) if divisor else None)


def proposal(*variants, pending=False, roster=True):
    return Proposal(name="求值", unit="u", axes={}, fact=dict(table="T1", day="d", keys=["i"]),
                    roster=dict(table="T2", day="d", keys=["i"]) if roster else None,
                    variants=variants, unresolved=["待核对"] if pending else [],
                    question="采用哪种计入方式？" if len(variants) > 1 else "").wire()


@pytest.fixture
async def study(tmp_path, scratch_source):
    path = tmp_path / "trial.sqlite"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE inputs (d TEXT, i TEXT, code TEXT, a INTEGER, b INTEGER, zero INTEGER);
            INSERT INTO inputs VALUES
                ('2032-02-29', 'k1', 'u', 7, 5, 0),
                ('2032-02-29', 'k2', 'v', 7, 9, 0),
                ('2032-02-29', 'k3', 'u', 0, 0, 0);
            CREATE TABLE expected (d TEXT, i TEXT);
            INSERT INTO expected VALUES
                ('2032-02-29', 'k1'), ('2032-02-29', 'k2'), ('2032-02-29', 'k3');
            CREATE TABLE missing (d TEXT, i TEXT);
            INSERT INTO missing VALUES ('2032-02-29', 'k1'), ('2032-02-29', 'k4');
            CREATE TABLE blank (d TEXT, i TEXT);
            CREATE TABLE blocks (d TEXT, i TEXT, code TEXT, a INTEGER);
            CREATE TABLE positions (d TEXT, i TEXT);
        """)
        keys = [str(i) for i in range(12)] + ["A" * 180, "B" * 180]
        db.executemany("INSERT INTO blocks VALUES ('2032-02-29', ?, ?, 1)",
                       [(key, "u" if i % 2 else "v") for i, key in enumerate(keys)])
        db.executemany("INSERT INTO positions VALUES ('2032-02-29', ?)", [(key,) for key in keys])
    db.close()
    sid = await scratch_source("generic_trial_check", path, schema=True)
    p = Principal(username=None, via="off")
    async with SessionLocal() as s:
        source = await s.get(DataSource, sid)
        snap = SourceSnapshot(id=new_id(), source_id=sid, schema_cache=source.schema_cache,
                              db_path=str(path), db_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        source.origin = "upload"
        source.current_snapshot_id = snap.id
        s.add(snap)
        await s.commit()
        tables = await learning.tables(s, [
            learning.Source(source_id=sid, table=t)
            for t in ("inputs", "expected", "missing", "blank", "blocks", "positions")], p)
        state = {"materials": "核对两个输入", "locations": [[0, 6]], "tables": tables,
                 "zone": "UTC", "object": "m_trial", "previous": None,
                 "proposal": proposal(variant())}
        turn = Turn()
        yield s, p, state, turn
        await s.delete(snap)
        await s.commit()


async def test_can_try_pending_and_compare_same_values_and_zero_members(study):
    s, p, state, turn = study
    state["proposal"] = proposal(variant(code="u"), variant(code="v"), variant(code="v", test="ne"),
                                 variant("zero"), pending=True)
    state["locations"] *= 4
    original = deepcopy(state)
    data = await trials.evaluate(s, p, state, turn)
    assert len(turn.keys) == len(data["receipts"]) == 1 and state == original
    f = data["feedback"]
    assert f["period"] == {"start": "2032-02-29", "end": "2032-03-01"}
    assert [r["value"] for r in f["results"]] == ["7", "7", "7", "0"]
    assert f["different"] == len(f["examples"]) == 3
    assert f["examples"][-1]["inclusion"][0]["values"] == {"left": "0"}
    first, second, third = f["comparisons"][:3]
    assert first["value"] == "same" and first["status"] == "different"
    assert first["eligibility_changed"] == 3 and first["added"] == 1 and first["removed"] == 2
    assert second["status"] == "same_observed" and second["logic"] == "unknown"
    assert third["value"] == "different" and third["inputs"]["left"] == ["7", "0"]
    assert data["rule"] == digest(state["proposal"])


async def test_same_totals_with_swapped_values_and_separate_population(study):
    s, p, state, turn = study
    state["proposal"] = proposal(variant(), variant("b"), variant(code="u"), variant(code="u", population=True))
    state["locations"] *= 4
    f = (await trials.evaluate(s, p, state, turn))["feedback"]
    assert f["results"][0]["value"] == f["results"][1]["value"] == "14"
    assert f["comparisons"][0]["values_changed"] == 2 and f["comparisons"][0]["added"] == 0
    assert f["comparisons"][0]["rule_changes"] == ["计算项的输入列或算法"]
    assert f["comparisons"][-1]["population_changed"] == 1
    assert f["comparisons"][-1]["eligibility_changed"] == 0


async def test_equal_ratios_still_show_input_differences(study):
    s, p, state, turn = study
    first = variant(code="u", divisor="a")
    first["right"]["where"] = first["left"]["where"]
    state["proposal"] = proposal(first, variant(divisor="a"))
    state["locations"] *= 2
    f = (await trials.evaluate(s, p, state, turn))["feedback"]
    assert [r["value"] for r in f["results"]] == ["1", "1"]
    pair = f["comparisons"][0]
    assert pair["status"] == "different" and pair["value"] == "same"
    assert pair["inputs"] == {"left": ["7", "14"], "right": ["7", "14"]}
    assert pair["eligibility_changed"] == pair["added"] == 1


async def test_witness_limit_never_limits_comparison(study):
    s, p, state, turn = study
    state["proposal"] = proposal(variant(code="u"), variant(code="v"))
    state["proposal"]["fact"]["table"] = "T5"
    state["proposal"]["roster"]["table"] = "T6"
    state["locations"] *= 2
    trial = await trials.evaluate(s, p, state, turn)
    f = trial["feedback"]
    assert len(f["examples"]) == 8 and f["different"] == 14
    assert f["comparisons"][0]["added"] == f["comparisons"][0]["removed"] == 7
    assert all(len(r["key"][-1]) < 128 for r in f["examples"])


async def test_incomplete_pair_never_counts_as_exclusion(study):
    s, p, state, turn = study
    state["proposal"] = proposal(variant(), variant(divisor="a"), variant(divisor="zero"), variant("b"))
    state["locations"] *= 4
    data = await trials.evaluate(s, p, state, turn)
    f = data["feedback"]
    assert f["results"][2]["issue"]["code"] == "denominator_domain"
    assert f["comparisons"][0]["status"] == "incomparable"
    assert f["comparisons"][1]["status"] == "missing_evidence"
    assert f["different"] == 2 and all(r["inclusion"][2] is None for r in f["examples"])
    assert trials.model_feedback(data, share=True)["results"][2]["issue"] == "denominator_domain"


async def test_missing_obligations_do_not_make_zero_or_counterexamples(study):
    s, p, state, turn = study
    state["proposal"] = proposal(variant(), variant("b"))
    state["locations"] *= 2
    state["proposal"]["roster"]["table"] = "T3"
    trial = await trials.evaluate(s, p, state, turn)
    f = trial["feedback"]
    assert not f["examples"] and f["comparisons"][0]["status"] == "missing_evidence"
    assert all("value" not in r and r["issue"]["code"] == "population_gap" for r in f["results"])
    shared = trials.model_feedback(trial, share=True)
    assert shared["results"][0]["gaps"] == {"missing": 1, "extra": 2}
    assert all(k not in json.dumps(shared) for k in ("k1", "k2", "k4", "receipts", "query_id", "snapshot"))
    state["proposal"]["roster"]["table"] = "T4"
    empty = (await trials.evaluate(s, p, state, turn))["feedback"]
    assert empty["period"] is None and empty["results"][0]["issue"]["code"] == "missing_period"
    state["proposal"] = proposal(variant(), roster=False)
    none = (await trials.evaluate(s, p, state, turn))["feedback"]
    assert none["results"][0]["issue"]["code"] == "no_control"


async def test_cross_revision_key_and_prior_mapping(study):
    # Synthetic read-only historical definition in the disposable fixture. No patched authorizer.
    from tests.test_tally_correction import publish as historical_fixture

    s, p, state, turn = study
    saved = await trials.evaluate(s, p, state, turn)
    old = compile_rule(SimpleNamespace(id=turn.uid, state=state, revision=turn.revision), 0, "本地")
    release = await historical_fixture(s, old)
    assert not release.row.verified
    turn.revision += 1
    state["materials"] += "。"
    again = await trials.evaluate(s, p, state, turn)
    assert turn.keys[0] == turn.keys[1] and again["binding"] != saved["binding"]
    state["previous"] = release.row.id
    state["proposal"] = proposal(variant("b"))
    compared = await trials.evaluate(s, p, state, turn)
    assert compared["feedback"]["prior"]["value"] == "14"
    assert compared["feedback"]["comparisons"][0]["b"] == "prior"
    assert compared["feedback"]["comparisons"][0]["values_changed"] == 2
    state["zone"] = "Asia/Shanghai"
    changed = await trials.evaluate(s, p, state, turn)
    assert changed["feedback"]["changed_batch_or_mapping"] and changed["feedback"]["prior"] is None
    assert changed["feedback"]["comparisons"][0]["status"] == "incomparable"
    await trials.evaluate(s, p, state, turn, Period(start="2032-02-29", end="2032-03-02"))
    assert len({digest(k) for k in turn.keys}) == 4
    release.head.paused = True
    await s.flush()
    with pytest.raises(Refusal) as stopped:
        await trials.evaluate(s, p, state, turn)
    assert stopped.value.code == "paused"


async def current_trial(study):
    s, p, state, _ = study
    view = await learning.save(s, p, None, deepcopy(state))
    current = await trials.trial(s, p, view["id"], trials.Trial(revision=view["revision"]))
    row = await learning.study(s, p, current["id"], current["revision"])
    assert current["trial"]["feedback"]["results"][0]["value"] == "14"
    assert current["trial"]["binding"] == trials._binding(row, current["trial"])
    assert current["progress"]["verification"]["trial_basis"] and not current["progress"]["can_submit"]
    return row, trials.Decision(revision=row.revision, index=0, basis="核对输入", independent=True)


async def test_decision_rechecks_progress_materials_and_current_vector(study):
    from app.tally.host import learn_eligibility, learn_signing
    from app.tally.tse import reader

    s, p, _, _ = study
    row, body = await current_trial(study)
    uid = row.id
    _, links, _ = await trials._plan(s, p, row)
    baseline = (await reader.describe_sources(s, links, p))["vector"]
    assert baseline == row.state["trial"]["vector"]

    async def refusal(request, reason):
        with pytest.raises(Refusal) as blocked:
            await trials.decide(s, p, uid, request, preview=True)
        assert blocked.value.code == reason

    await refusal(body, "pending_knowledge")
    await refusal(body.model_copy(update=dict(revision=body.revision+1)), "stale_study")
    original = deepcopy(row.state)
    for value in ({"can_submit": False, "status": "interview"}, {}, {"can_submit": True}):
        detached = SimpleNamespace(id=uid, actor_id=row.actor_id, revision=row.revision,
                                   state=dict(original, progress=value))
        await learn_signing.authenticate(s, detached, p)
        assert detached.learning_head == original["review_basis"]
        assert not learn_eligibility.current(detached)
    wrong = deepcopy(original["trial"])
    wrong["feedback"]["results"][0]["value"] = "0"
    unbound = deepcopy(original["trial"])
    unbound.pop("binding")
    for patch in (dict(materials="已变更"), dict(zone="Asia/Shanghai"), dict(proposal=proposal(variant("b"))),
                  dict(trial=wrong), dict(trial={**original["trial"], "method": "old"}), dict(trial=unbound)):
        detached = SimpleNamespace(id=uid, actor_id=row.actor_id, revision=row.revision,
                                   state={**original, **patch})
        await learn_signing.authenticate(s, detached, p)
        assert detached.learning_gap == "invalid_history" and detached.learning_head is None
        assert not learn_eligibility.current(detached) and learning.view(detached)["progress"]["trial_readonly"]
    snap = await s.get(SourceSnapshot, original["tables"]["T1"]["snapshot_id"])
    snap.db_sha256 = "f" * 64
    await s.flush()
    assert (await reader.describe_sources(s, links, p))["vector"] != baseline
    await refusal(body, "scope_changed")


async def test_expired_snapshot_and_changed_authority_block_a_valid_trial(study):
    s, p, _, _ = study
    row, body = await current_trial(study)
    uid, asset = row.id, row.state["tables"]["T1"]
    src = await s.get(DataSource, asset["source_id"])
    previous = src.options
    src.options = {"mask_columns": ["a"]}
    await s.flush()
    with pytest.raises(Refusal) as masked:
        await trials.decide(s, p, uid, body, preview=True)
    assert masked.value.code == "scope_changed"
    src.options = previous
    await s.flush()
    assert (await learning.study(s, p, uid)).learning_head
    snap = await s.get(SourceSnapshot, asset["snapshot_id"])
    snap.retired_at = utcnow()
    await s.flush()
    with pytest.raises(Refusal) as expired:
        await trials.decide(s, p, uid, body, preview=True)
    assert expired.value.code == "snapshot_expired"


def test_no_unauthorized_disclosure_or_forwarding_raw_error():
    trial = {"feedback": {"results": [{"issue": {"code": "opaque", "message": "PRIVATE",
                        "examples": ["PRIVATE"]}}, {"value": "PRIVATE"}],
                         "comparisons": [{"a": 0, "b": 1, "status": "different", "value": "PRIVATE"}]}}
    assert trials.model_feedback(trial, share=False) == trials.model_feedback({}, share=False) == {"status": "local_only"}
    assert "PRIVATE" not in json.dumps(trials.model_feedback(trial, share=True))


def test_manual_identifiers_are_optional_and_bounded():
    body = trials.Trial(revision=1)
    assert body.request_id == body.acknowledge_action == ""
    for name, width in (("request_id", 128), ("acknowledge_action", 32)):
        assert trials.Trial(revision=1, **{name: "x" * width}).wire()[name] == "x" * width
        with pytest.raises(ValidationError):
            trials.Trial(revision=1, **{name: "x" * (width + 1)})


async def test_manual_trial_only_delegates_to_host(monkeypatch):
    seen = []

    async def manual(s, p, uid, body, evaluate):
        seen.append((s, p, uid, body, evaluate))
        return {"revision": 4}

    monkeypatch.setattr(learning, "manual_trial", manual, raising=False)
    body = trials.Trial(revision=3)
    assert await trials.trial("s", "p", "id", body) == {"revision": 4}
    assert seen == [("s", "p", "id", body, trials.evaluate)]
