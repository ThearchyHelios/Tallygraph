"""Study retries, historical reads and structured grounding. No live providers."""
from copy import deepcopy

import pytest
from sqlalchemy import select

from app.db.base import SessionLocal, new_id
from app.db.models_tally import TallyDraft, TallyEvent
from app.tally.contracts import Refusal, digest
from app.tally.host import governance, learn_protocol, learning, trials
from tests.test_tally_r4_guard_models import wire  # noqa: F401
from tests.test_tally_r5_flow import example  # noqa: F401


async def test_draft_intent_survives_session_boundary(example):
    p, item, transport, _, _ = await example([("AA", "J"), ("BB", "K")], values=False)
    uid = item["id"]
    body = trials.Decision(revision=item["revision"], request_id=new_id(), independent=True,
                           index=0, basis="当期核对独立来源及完整关联")
    async with SessionLocal() as s:
        assert (await trials.decide(s, p, uid, body, preview=True))["risk"] == "new"
        key, intent = governance.submission(p, ["study", uid], body)
        assert await s.get(TallyEvent, key) is None
        row = await trials.decide(s, p, uid, body)
        first, fingerprint = row.id, row.fingerprint
    async with SessionLocal() as s:
        retry = await trials.decide(s, p, uid, body)
        assert (retry.id, retry.fingerprint) == (first, fingerprint)
        assert not await governance.reviews(s, first)
        receipt = await s.get(TallyEvent, key)
        assert receipt.details == dict(intent=intent, draft=first, fingerprint=fingerprint)
        for change in (dict(basis="新依据"), dict(independent=False), dict(revision=body.revision + 1)):
            with pytest.raises(Refusal) as e:
                await trials.decide(s, p, uid, body.model_copy(update=change))
            assert e.value.status == 409 and e.value.code == "request_conflict"
        assert list(await s.scalars(select(TallyDraft.id).where(TallyDraft.fingerprint == fingerprint))) == [first]
        ids = {first}
        for key in (new_id(), None, None):
            other = await trials.decide(s, p, uid, body.model_copy(update=dict(request_id=key)))
            assert other.id not in ids and not await governance.reviews(s, other.id)
            ids.add(other.id)
        assert len(ids) == 4 and len(transport.requests) == 1
        with pytest.raises(Refusal):
            await trials.decide(s, p, uid, body.model_copy(update=dict(request_id=new_id(), independent=False)))


def test_grounded_receipt_tracks_exact_interpretation():
    state = {"knowledge": {"events": [], "scope": "s", "revision": 1},
             "tables": {"t": "v1"}, "materials": "A B", "proposal": {"op": "count"}}
    ledger = state["knowledge"]
    value = dict(version=1, rule=digest(state["proposal"]), material=digest(state["materials"]),
                 claims=[{"ref": [0, 1]}], duties=[])
    event = dict(scope="s", source=digest([state["tables"], None]), revision=1, kind="grounding", value=value)
    ledger["events"].append(dict(event, id=digest(event)))
    assert learn_protocol.applicable(state)
    for key in ("materials", "tables", "proposal", "zone"):
        assert not learn_protocol.applicable({**state, key: "changed"})
    broken = deepcopy(state)
    broken["knowledge"]["events"][0]["value"]["claims"][0]["ref"] = [2, 3]
    assert not learn_protocol.applicable(broken)


async def test_earlier_manual_request_returns_the_original_receipt_without_renewing_it(example):
    p, item, transport, _, _ = await example([("AA", "J"), ("BB", "K")])
    uid = item["id"]
    first = trials.Trial(revision=item["revision"], request_id=new_id())
    async with SessionLocal() as session:
        saved = await trials.trial(session, p, uid, first)
        assert saved["progress"]["can_submit"]
        latest = await trials.trial(session, p, uid, trials.Trial(
            revision=saved["revision"], request_id=new_id()))
        assert latest["revision"] > saved["revision"]
    async with SessionLocal() as session:
        original = await trials.trial(session, p, uid, first)
        for key in ("id", "revision", "trial", "resources", "knowledge"):
            assert original[key] == saved[key]
        assert not original["progress"]["can_submit"] and original["historical"]
        assert learning.view(await learning.study(session, p, uid)) == latest
        assert len(transport.requests) == 1
        with pytest.raises(Refusal) as changed:
            await trials.trial(session, p, uid, first.model_copy(update={"revision": latest["revision"]}))
        assert changed.value.code == "intent_changed"
        with pytest.raises(Refusal) as stale:
            await trials.decide(session, p, uid, trials.Decision(
                revision=saved["revision"], index=0, basis="复看", independent=True, request_id=new_id()))
        assert stale.value.status == 409


def test_original_comparison_never_uses_a_newer_or_ambiguous_trial():
    offer = dict(revision=1, execution=[dict(id="a"), dict(id="b")])
    event = dict(kind="trial", scope="s", source="v", revision=1, dependencies=["a", "b"],
                 value=dict(status="evaluated", period={"start": "2036-01-10", "end": "2036-01-11"},
                            effects=["a", "b"], results=["computed", "computed"], different=2))
    original = dict(event, id=digest(event))
    later = dict(event, revision=2, value={**event["value"], "different": 0})
    later["id"] = digest(later)
    ledger = dict(scope="s", source="v", events=[original, later])
    assert learning._original_comparison(ledger, offer)["different"] == 2
    assert learning._original_comparison(ledger, dict(offer, revision=2))["different"] == 0
    assert not learning._original_comparison(ledger, dict(offer, execution=offer["execution"][::-1]))
    assert not learning._original_comparison(dict(ledger, events=[original, original]), offer)
    original["value"]["different"] = 0
    assert not learning._original_comparison(ledger, offer)


async def test_prior_method_only_replays_its_trial_and_cannot_charge_a_fresh_one(example, monkeypatch):
    from app.tally.host import learning_turn

    p, study, transport, _, _ = await example([("AA", "J"), ("BB", "K")])
    uid = study["id"]
    initial = trials.Trial(revision=study["revision"], request_id=new_id())
    async with SessionLocal() as session:
        current = await trials.trial(session, p, uid, initial)
    monkeypatch.setattr(learning_turn, "implementation", lambda: "later")
    async with SessionLocal() as session:
        old = await trials.trial(session, p, uid, initial)
        assert old["progress"]["trial_readonly"] and not old["progress"]["can_submit"]
        assert old["resources"] == current["resources"] and old["trial"] == current["trial"]
        with pytest.raises(Refusal) as denied:
            await trials.trial(session, p, uid, trials.Trial(revision=old["revision"], request_id=new_id()))
        assert denied.value.code == "prior_method" and denied.value.status == 409
    async with SessionLocal() as session:
        assert learning.view(await learning.study(session, p, uid)) == old
        assert len(transport.requests) == 1


async def test_misleading_label_on_initial_proposal_is_not_a_change_to_a_previous_rule(example):
    import json
    from tests.test_tally_r4_guard_models import reply

    p, _, transport, body, plan = await example([("AA", "J"), ("BB", "K")])
    v = plan["variants"][0]
    v["meaning"] = "第一输入只计 " + v["left"]["where"]["field"] + "=BB。"
    transport.responses.clear()
    transport.responses.extend(reply(json.dumps(plan, ensure_ascii=False)) for _ in range(6))
    async with SessionLocal() as session:
        result = await learning.begin(session, p, body.model_copy(update={"request_id": new_id()}))
    assert not result["progress"]["can_submit"] and not result.get("trial")
    assert result["progress"]["checks"][-1]["rejected"] == "description"
    assert "说明" in result["progress"]["reason"]
    assert "未授权修改" not in result["progress"]["reason"]
