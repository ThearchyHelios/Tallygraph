"""Cross-layer regressions on disposable, independently uploaded technical data."""
from copy import deepcopy

import pytest

from app.db.base import SessionLocal
from app.tally.host import learn_eligibility as gate, learn_path, learning, trials
from tests.test_tally_r4_guard_models import wire  # noqa: F401
from tests.test_tally_r5_flow import example  # noqa: F401


async def test_projection_and_receipt_replay_are_read_only(example):
    actor, study, transport, _, _ = await example([("AA", "XX"), ("BB", "AA")], mapping=True)
    async with SessionLocal() as session:
        row = await learning.study(session, actor, study["id"])
        before, calls = deepcopy(row.state), len(transport.requests)
        report = learning.view(row)["progress"]["verification"]
        assert report == study["progress"]["verification"]
        assert report["submit"] and report["trial_basis"] and not report["gaps"]
        assert report["support"] and report["period"] == before["trial"]["feedback"]["period"]
        assert row.state == before and "verification" not in row.state["progress"]
        assert before["knowledge"]["relation"]["independence"]
        assert len(transport.requests) == calls
        assert not gate.blocked(before, task=row)
        assert row.state == before


@pytest.mark.parametrize("attribute", [
    "independence", "claim", "head", "lost_probe", "probe_change", "reference", "snapshot", "receipt",
    "log_actor", "version", "support", "other_study",
])
async def test_resealing_a_stale_claim_or_self_consistent_digest_is_insufficient(example, attribute):
    _, study, *_ = await example([("AA", "XX"), ("BB", "AA")], mapping=True)
    assert study["progress"]["can_submit"]
    state = deepcopy(study)
    ledger = state["knowledge"]
    trial = state["trial"]
    # Negative controls use a private in-memory copy, never write the database.
    if attribute == "independence":
        ledger["relation"]["independence"] = [ledger["goal_ref"]]
    elif attribute == "claim":
        ledger["claims"][0]["effect"] = "different"
    elif attribute == "head":
        ledger["head"] = ledger["events"][0]["id"]
    elif attribute == "lost_probe":
        state["probes"].clear()
    elif attribute == "probe_change":
        state["probes"][0]["table"] = "T2"
    elif attribute == "reference":
        state["source_log"][0]["end"] -= 1
    elif attribute == "log_actor":
        state["source_log"][0]["actor"] = "another"
    elif attribute == "version":
        ledger.pop("version")
    elif attribute == "support":
        ledger["claims"][0]["support"] = {}
    elif attribute == "snapshot":
        for record in trial["receipts"]:
            record["snapshot"] = "other"
        for source in trial["vector"].values():
            source["snapshot"] = "other"
    elif attribute == "receipt":
        trial["receipts"][0]["truncated"] = True
    from types import SimpleNamespace
    task = SimpleNamespace(id=study["id"], revision=study["revision"], state=state)
    if attribute == "other_study":
        task.id = "another"
    trial["binding"] = trials._binding(task, trial)
    state["review_basis"] = gate.material_basis(state)
    assert gate.blocked(state, task=task)
    assert not gate.current(task)
    assert not learning.view(task)["progress"]["verification"]["submit"]


async def test_irrelevant_or_partial_profile_cannot_replace_present_observation(example):
    _, study, *_ = await example([("AA", "XX"), ("BB", "AA")], mapping=True)
    sample = next(e for e in study["probes"] if e.get("tool") == "profile")
    fields, tables = set(sample["summary"]), {sample["table"]}
    assert list(learn_path.profiles(study, fields, tables)) == [sample]
    for change in ("row", "missing", "snapshot", "permission", "subset"):
        stale = deepcopy(sample)
        if change == "row":
            stale["receipts"][0]["row_count"] += 1
        elif change == "missing":
            stale["receipts"].clear()
        elif change == "snapshot":
            stale["receipts"][0]["snapshot"] = "outdated"
        elif change == "permission":
            stale["status"] = "permission"
        else:
            stale["args"]["where"] = {}
        for order in ([stale, sample], [sample, stale]):
            assert list(learn_path.profiles(dict(study, probes=order), fields, tables)) == [sample]
