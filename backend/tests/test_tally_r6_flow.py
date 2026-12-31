"""Historical study receipts and typed grounding on isolated synthetic snapshots."""
from copy import deepcopy

import pytest

from app.db.base import new_id
from app.tally.contracts import Refusal
from app.tally.host import active_learning, agent, learning, learning_events, learning_turn, trials
from tests.m6_interviews import interview, wire  # noqa: F401
from tests.m6_studies import conflict, example, field_case, manual, reload_study, supplement  # noqa: F401


async def test_draft_intent_survives_session_boundary(example, interview):
    # The unsigned begin request has its own durable identity. A draft submission
    # requires an independent authority and is kept separately in the test ledger.
    first = await example([("AA", "J"), ("BB", "K")], values=False)
    body = interview.body
    calls = len(interview.transport.requests)
    async with interview.sessions() as session:
        retry = await learning.begin(session, interview.actor, body)
        assert retry == first.view
        for change in (dict(materials=body.materials + "新依据。"), dict(share_values=True), dict(zone="Asia/Shanghai")):
            with pytest.raises(Refusal) as error:
                await learning.begin(session, interview.actor, body.model_copy(update=change))
            assert (error.value.status, error.value.code) == (409, "intent_changed")
        actions = await learning_turn.actions(session, interview.actor)
        assert [a["action"] for a in actions] == [first.event["action_id"]]
    assert len(interview.transport.requests) == calls
    ids = {first.view["id"]}
    for _ in range(3):
        interview.script(interview.plan)
        request = body.model_copy(update={"request_id": new_id()})
        async with interview.sessions() as session:
            with active_learning.without_hints():
                view = await learning.begin(session, interview.actor, request)
        other = await reload_study(interview, view)
        assert other.view["id"] not in ids
        assert other.results == first.results
        ids.add(other.view["id"])
    assert len(ids) == 4


async def test_grounded_receipt_tracks_exact_interpretation(interview):
    first = await field_case(interview, ("滤片", "shade", "backing"), [("AA", "J"), ("BB", "K")])
    assert learning_events.project(first.events)["current"] == first.state
    a, b = first.state["locations"][0]
    claim = first.state["grounding"]["claims"][-1]
    assert first.state["materials"][a:b] == claim["quote"]
    assert (claim["slot"], claim["op"], claim["values"]) == ("left.shade", "eq", ["AA"])
    for key in ("materials", "tables", "proposal", "zone", "grounding", "locations", "revision"):
        changed = deepcopy(first.events)
        payload = changed[0]["payload"]
        if key == "tables":
            payload["tables"]["T1"]["snapshot_id"] = "v2"
        elif key == "proposal":
            payload[key]["variants"][0]["left"]["where"][0][0]["values"] = ["BB"]
        elif key == "grounding":
            payload[key]["claims"][-1]["quote"] = "BB"
        elif key == "locations":
            payload[key][0] = [2, 3]
        elif key == "revision":
            changed[0]["revision"] += 1
        else:
            payload[key] = "changed"
        with pytest.raises(ValueError, match="event"):
            learning_events.project(changed)
    await reload_study(interview, first.view)


async def test_earlier_manual_request_returns_the_original_receipt_without_renewing_it(example, interview, monkeypatch):
    from tests.m6_metering import intent_keys, isolated_replay, reopen, watch

    physical = watch(monkeypatch)
    study = await example([("AA", "J"), ("BB", "K")])
    await reopen(interview, study.view, physical, reads=1, hits=0, queries=1, rows=4)
    request = trials.Trial(revision=study.view["revision"], request_id=new_id())
    calls = len(interview.transport.requests)
    saved = await manual(interview, study, request_id=request.request_id)
    await reopen(interview, saved.view, physical, reads=2, hits=0, queries=2, rows=8)
    latest = await manual(interview, saved)
    await reopen(interview, latest.view, physical, reads=2, hits=1, queries=2, rows=8, origin=saved)
    assert latest.view["revision"] > saved.view["revision"]
    assert saved.results == latest.results == study.results
    uid = study.view["id"]
    async with interview.sessions() as session:
        original = await trials.trial(session, interview.actor, uid, request)
        for key in ("id", "revision", "trial", "resources", "grounding", "inventory"):
            assert original[key] == saved.view[key]
        assert not original["progress"]["can_submit"] and original["historical"]
        assert not original["progress"]["issue_id"] and "registration" not in original["progress"]
        assert learning.view(await learning.study(session, interview.actor, uid)) == latest.view
        with pytest.raises(Refusal) as changed:
            await trials.trial(session, interview.actor, uid,
                               request.model_copy(update={"revision": latest.view["revision"]}))
        assert changed.value.code == "intent_changed"
        with pytest.raises(Refusal) as stale:
            await learning.study(session, interview.actor, uid, saved.view["revision"])
        assert (stale.value.status, stale.value.code) == (409, "stale_study")
    assert len(interview.transport.requests) == calls
    other = await isolated_replay(interview, latest, saved, request, physical)
    intent_keys(interview.actor, other, uid, saved.view["revision"])
    assert calls == len(interview.transport.requests) and len(physical) == 2


async def test_original_comparison_never_uses_a_newer_or_ambiguous_trial(interview):
    before = await conflict(interview, "shelf", "format_id", "open", "audio")
    identical = deepcopy(interview.plan)
    identical["variants"][1]["population"]["op"] = "ne"
    latest = await supplement(interview, before, "对照更改后仍须保留原记录。", plan=identical)
    assert latest.results[0]["proof"]["membership"] == latest.results[1]["proof"]["membership"]
    assert latest.state["trial"]["feedback"]["comparisons"][0]["population_changed"] == 0
    async with interview.sessions() as session:
        original = await learning.begin(session, interview.actor, interview.body)
    assert original["historical"] and not original["progress"]["can_submit"]
    assert original["trial"] == before.state["trial"]
    assert original["trial"]["feedback"]["comparisons"][0]["population_changed"] == 4
    assert original["proposal"]["variants"] == before.state["proposal"]["variants"]
    with pytest.raises(ValueError, match="event"):
        learning_events.project(before.events * 2)
    for key in ("proposal", "trial"):
        damaged = deepcopy(latest.events)
        prior = damaged[0]["payload"]
        if key == "proposal":
            prior[key]["variants"].reverse()
        else:
            prior[key]["feedback"]["comparisons"][0]["population_changed"] = 0
        with pytest.raises(ValueError, match="event"):
            learning_events.project(damaged)
    await reload_study(interview, latest.view)


async def test_prior_method_only_replays_its_trial_and_cannot_charge_a_fresh_one(example, interview, monkeypatch):
    study = await example([("AA", "J"), ("BB", "K")])
    uid = study.view["id"]
    initial = trials.Trial(revision=study.view["revision"], request_id=new_id())
    calls = len(interview.transport.requests)
    current = await manual(interview, study, request_id=initial.request_id)
    monkeypatch.setattr(learning_turn, "implementation", lambda: "later")
    async with interview.sessions() as session:
        old = await trials.trial(session, interview.actor, uid, initial)
        assert old["progress"]["trial_readonly"] and not old["progress"]["can_submit"]
        assert old["resources"] == current.view["resources"] and old["trial"] == current.view["trial"]
        with pytest.raises(Refusal) as denied:
            await trials.trial(session, interview.actor, uid, trials.Trial(revision=old["revision"], request_id=new_id()))
        assert denied.value.code == "prior_method" and denied.value.status == 409
    async with interview.sessions() as session:
        assert learning.view(await learning.study(session, interview.actor, uid)) == old
        actions = await learning_turn.actions(session, interview.actor)
        assert {a["action"] for a in actions} == {study.event["action_id"], current.event["action_id"]}
    assert len(interview.transport.requests) == calls


async def test_misleading_label_on_initial_proposal_is_not_a_change_to_a_previous_rule(example, interview):
    control = await example([("AA", "J"), ("BB", "K")])
    plan = deepcopy(interview.plan)
    v = plan["variants"][0]
    v["meaning"] = "第一输入只计 " + v["left"]["where"]["field"] + "=BB。"
    interview.plan = plan
    interview.script(plan)
    async with interview.sessions() as session:
        with active_learning.without_hints():
            view = await learning.begin(session, interview.actor, interview.body.model_copy(update={"request_id": new_id()}))
    result = await reload_study(interview, view)
    assert len(result.events) == result.event["revision"] == 1 and not result.event["previous"]
    assert result.view["id"] != control.view["id"]
    assert result.options[0]["label"] == v["meaning"]
    assert result.options[0]["execution"] == control.options[0]["execution"]
    assert result.results[0]["proof"]["membership"] == control.results[0]["proof"]["membership"]
    assert result.state["grounding"]["claims"][-1]["values"] == ["AA"]
    assert "未授权修改" not in view["progress"]["reason"]
    wrong = deepcopy(plan)
    wrong["grounding"]["claims"][-1]["values"] = ["BB"]
    with pytest.raises(agent.Repair, match="引文声明"):
        active_learning.candidate(result.state, wrong)
