"""Append-only study history. Only the host supplies authorized fact snapshots.

The envelope binds the owner, task, revision and action to *all* facts, including
their provenance, scope and prerequisites. The host owns the study CAS and
checks the projected revision/owner against the row and current permissions.
A digest alone cannot authenticate a writer or detect a truncated suffix.
"""
from __future__ import annotations

from typing import Any

from ..contracts import Json, digest

_KINDS = frozenset({"propose", "register", "withdraw", "restore", "defer", "trial"})
_FIELDS = {"task_id", "revision", "action_id", "actor_id", "kind", "previous", "payload", "head"}


def _copy(value: Any) -> Any:
    """Copy plain JSON without coercing keys, tuples, booleans or identifiers."""
    if value is None or type(value) in (str, int, float, bool):
        return value
    if type(value) is list:
        return [_copy(v) for v in value]
    if type(value) is dict and all(type(k) is str for k in value):
        return {k: _copy(v) for k, v in value.items()}
    raise ValueError("Expected plain JSON")


def _seal(task_id: str, revision: int, action_id: str, actor_id: str,
          kind: str, payload: Json, previous: str) -> Json:
    if any(type(v) is not str or not v.strip() for v in (task_id, action_id, actor_id)):
        raise ValueError("Missing study identity")
    if type(revision) is not int or revision < 1 or type(kind) is not str or kind not in _KINDS:
        raise ValueError("Invalid learning revision or action")
    if type(payload) is not dict:
        raise ValueError("Expected a fact snapshot")
    try:
        event = dict(task_id=task_id, revision=revision, action_id=action_id, actor_id=actor_id,
                     kind=kind, previous=previous, payload=_copy(payload))
        # The shared canonical encoder also rejects non-finite numbers.
        event["head"] = digest(["tally/learning-event/1", event])
    except RecursionError:
        raise ValueError("Invalid nested facts") from None
    return event


def _history(events: list[Json]) -> list[Json]:
    if type(events) is not list:
        raise ValueError("Expected an event list")
    history = []
    actions = set()
    previous = ""
    for revision, raw in enumerate(events, 1):
        if (type(raw) is not dict or raw.keys() != _FIELDS or any(type(k) is not str for k in raw)
                or type(raw["head"]) is not str or type(raw["previous"]) is not str or raw["previous"] != previous):
            raise ValueError("Invalid learning event chain")
        event = _seal(raw["task_id"], raw["revision"], raw["action_id"], raw["actor_id"],
                      raw["kind"], raw["payload"], previous)
        if event["head"] != raw["head"] or event["revision"] != revision or event["action_id"] in actions:
            raise ValueError("Invalid learning event or sequence")
        if history:
            _same_study(history[0], event)
        actions.add(event["action_id"])
        previous = event["head"]
        history.append(event)
    return history


def _same_study(first: Json, event: Json) -> None:
    if event["task_id"] != first["task_id"] or event["actor_id"] != first["actor_id"]:
        raise ValueError("Study or owner changed")


def append(events: list[Json], *, task_id: str, revision: int, action_id: str,
           actor_id: str, kind: str, payload: Json) -> list[Json]:
    """Return a detached chain. Exact retries never rewind a later revision."""
    history = _history(events)
    previous = history[-1]["head"] if history else ""
    retry = next((e for e in history if e["action_id"] == action_id), None)
    event = _seal(task_id, revision, action_id, actor_id, kind, payload,
                  retry["previous"] if retry else previous)
    if retry:
        # Python equality conflates e.g. True, 1 and 1.0. Compare canonical seals.
        if retry["head"] != event["head"]:
            raise ValueError("Learning action already used")
        return history
    if revision != len(history) + 1:
        raise ValueError("Stale or skipped learning revision")
    if history:
        _same_study(history[0], event)
    history.append(event)
    return history


def project(events: list[Json]) -> Json:
    """Replay every link, replacing all prior facts at each revision. No grants."""
    history = _history(events)
    if not history:
        return {}
    last = history[-1]
    return {**{k: last[k] for k in ("head", "revision", "task_id", "actor_id", "action_id", "kind")},
            "current": last["payload"]}
