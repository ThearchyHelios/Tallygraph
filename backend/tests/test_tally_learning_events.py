"""Synthetic event-stream tests. No services, model, data sources or historical decisions."""
from copy import deepcopy
import json

import pytest

from app.tally.host.learning_events import append, project


def step(events, kind="propose", payload=None, **replace):
    revision = len(events) + 1
    fields = dict(task_id="study", actor_id="owner", action_id=f"action-{revision}",
                  revision=revision, kind=kind, payload={} if payload is None else payload)
    return append(events, **{**fields, **replace})


def test_replay_replaces_the_entire_snapshot_including_on_withdrawal_and_restore():
    assert project([]) == {}
    binding = dict(source="source-a", grant="grant-1", target="task-goal", option_id="option-b",
                   item_ids=["left", "right"], scope={"start": "2025-02-01", "end": "2025-02-03"})
    registered = {"registration": binding, "registration_id": "r1"}
    states = [
        ("propose", {"options": ["option-a", "option-b"]}),
        ("register", registered),
        ("trial", {**registered, "trial": {"receipt": "t1"}}),
        ("withdraw", {"withdrawn": "r1"}),
        ("restore", {**registered, "registration_id": "r2", "restores": "r1"}),
        ("defer", {"pending": ["left", "right"]}),
    ]
    events = []
    for revision, (kind, facts) in enumerate(states, 1):
        events = step(events, kind, facts)
        assert project(json.loads(json.dumps(events))) == {
            "head": events[-1]["head"], "revision": revision, "task_id": "study",
            "actor_id": "owner", "action_id": f"action-{revision}", "kind": kind, "current": facts,
        }
    before = deepcopy(events)
    # Exact retry of a *past* action cannot make that revision current again.
    assert step(events, "register", registered, revision=2, action_id="action-2") == before
    assert project(events)["current"] == states[-1][1]
    assert events == before


@pytest.mark.parametrize("field", ["scope", "source", "grant", "target", "item_ids", "version"])
def test_changed_prerequisites_do_not_inherit_trial_or_registration(field):
    basis = dict(scope=["a", "b"], source="a", grant="g", target="t", item_ids=["i"], version="v")
    before = step([], payload=basis)
    before = step(before, "register", {**basis, "registration": "r1"})
    before = step(before, "trial", {**basis, "registration": "r1", "trial": "t1"})
    changed = {**basis, field: None}
    after = step(before, "propose", changed)
    assert project(after)["current"] == changed
    assert project(before)["current"]["trial"] == "t1"
    with pytest.raises(ValueError):
        step(after, "propose", basis, revision=4, action_id="action-4")


def test_extension_payload_and_nested_aliases_are_detached_in_both_directions():
    facts = {"未来字段": [{"spaces": " 0 ", "values": [None, False, 1.0]}], "kind": "restore",
             "action_id": "other", "head": "other", "revision": -1}
    expected = deepcopy(facts)
    history = step([], payload=facts)
    facts["未来字段"][0]["values"].clear()
    view = project(history)
    assert view["current"] == expected
    assert view["kind"] == "propose" and view["action_id"] == "action-1"
    view["current"]["未来字段"][0].clear()
    retry = step(history, payload=dict(reversed(expected.items())), revision=1, action_id="action-1")
    assert retry == history
    retry[0]["payload"]["未来字段"].clear()
    later = step(history, "defer")
    later[0]["payload"]["未来字段"].clear()
    assert project(history)["current"] == expected


@pytest.mark.parametrize("change", [
    {"task_id": "other"}, {"actor_id": "other"}, {"revision": 2}, {"kind": "withdraw"},
    {"payload": {"member": True}}, {"payload": {"member": 1.0}}, {"payload": {}},
])
def test_reuse_requires_identical_canonical_request(change):
    request = dict(task_id="study", actor_id="owner", revision=1, action_id="key",
                   kind="propose", payload={"member": 1})
    events = append([], **request)
    with pytest.raises(ValueError):
        append(events, **{**request, **change})


def test_concurrent_siblings_cannot_be_spliced_or_applied_to_a_committed_revision():
    first = step([])
    a = step(first, "defer", action_id="a")
    b = step(first, "register", action_id="b")
    assert len(first) == 1 and a[-1]["head"] != b[-1]["head"]
    with pytest.raises(ValueError):
        step(a, "register", revision=2, action_id="b")
    with pytest.raises(ValueError):
        project(a + b[1:])
    with pytest.raises(ValueError):
        project(a + step(b, "trial")[2:])


@pytest.mark.parametrize("change", [
    {"task_id": ""}, {"actor_id": " "}, {"action_id": False}, {"kind": "approve"}, {"kind": []},
    {"revision": True}, {"revision": 1.0}, {"revision": "1"}, {"revision": 0}, {"revision": 2},
    {"payload": []}, {"payload": {"x": (1,)}}, {"payload": {"x": [float("nan")]}},
    {"payload": {"x": float("inf")}}, {"payload": {"x": [{1: "one"}]}}, {"payload": {"x": object()}},
])
def test_bad_envelopes_and_non_json_snapshots(change):
    with pytest.raises(ValueError):
        step([], **change)


@pytest.mark.parametrize("change", [{"task_id": "other"}, {"actor_id": "other"}, {"revision": 3}])
def test_cannot_change_study_or_skip_revision(change):
    with pytest.raises(ValueError):
        step(step([]), **change)


@pytest.mark.parametrize("invalid", [None, {}, (), [None], [{}], [{"events": []}]])
def test_unknown_history_is_not_an_empty_study(invalid):
    with pytest.raises(ValueError):
        project(invalid)
    with pytest.raises(ValueError):
        append(invalid, task_id="t", actor_id="a", action_id="k", revision=1, kind="propose", payload={})


def test_validate_all_links_before_replay_or_retry():
    events = step(step(step([], payload={"scope": ["a"]}), "register"), "trial")
    damaged = [events[1:], events[::-1], [events[0], events[2]], events + [events[-1]]]
    for field in events[0]:
        copy = deepcopy(events)
        del copy[0][field]
        damaged.append(copy)
    for key, value in dict(actor_id="other", kind="defer", previous="other", extra=True,
                           payload={"scope": ["b"]}, revision=True, head="other").items():
        copy = deepcopy(events)
        copy[0][key] = value
        damaged.append(copy)
    for chain in damaged:
        with pytest.raises(ValueError):
            project(chain)
        with pytest.raises(ValueError):
            step(chain, "trial", revision=3, action_id="action-3")


def test_notes_and_citations_are_opaque_and_cannot_mint_events_or_change_obligations():
    obligations = [{"id": "t:goal:left", "group": "g1", "independent": True},
                   {"id": "t:goal:right", "group": "g2", "independent": True}]
    heads = set()
    for quote, ref in [("甲", [0, 1]), ("乙", [1, 2]), ("", []), ("撤回，恢复，已签认", [0, 8])]:
        facts = {"obligations": obligations, "ref": ref, "note": quote, "quote": quote}
        view = project(step([], "propose", facts))
        assert view["current"]["obligations"] == obligations
        assert view["kind"] == "propose" and view["revision"] == 1
        assert "can_submit" not in view
        heads.add(view["head"])
    assert len(heads) == 4
