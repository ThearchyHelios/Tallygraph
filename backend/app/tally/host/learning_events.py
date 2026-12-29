"""Append-only study history. Only the host supplies authorized fact snapshots.

The envelope binds the owner, task, revision and action to *all* facts, including
their provenance, scope and prerequisites. The host owns the study CAS and
checks the projected revision/owner against the row and current permissions.
A digest alone cannot authenticate a writer or detect a truncated suffix.
"""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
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
    if isinstance(events, Journal):
        return events.current
    history = _history(events)
    if not history:
        return {}
    last = history[-1]
    return {**{k: last[k] for k in ("head", "revision", "task_id", "actor_id", "action_id", "kind")},
            "current": last["payload"]}


class Journal(list):
    """Transient model-turn index. Only the head carries full facts. Never stored on the study."""
    def __init__(self, entries, current):
        super().__init__(entries)
        self.current = current


@dataclass(frozen=True)
class RevisionView(Mapping):
    """Identity includes the verified payload digest, independent of hydration."""
    entry: Json
    payload: Json = field(compare=False)

    def __getitem__(self, key):
        return self.payload if key == "payload" else self.entry[key]

    def __iter__(self):
        return iter(self.entry)

    def __len__(self):
        return len(self.entry)


class StudyState(dict):
    """Read-only event lookup for historical metering clients.

    Only the current payload is hydrated. Earlier revisions expose the bounded
    event projection. Neither serialization nor a write-side copy includes it.
    """
    def __init__(self, state, journal):
        super().__init__(state)
        self.journal = journal

    def __missing__(self, key):
        if key != "learning_events":
            raise KeyError(key)
        return [RevisionView(entry, self.journal.current["current"] if entry is self.journal[-1]
                             else entry["payload"]) for entry in self.journal]

    def __deepcopy__(self, memo):
        return deepcopy(dict(self), memo)


def compact(payload, action):
    """Constant-size references for consent, withholding, retries and effort reporting."""
    from .learn_reextract import draft_index

    resources = payload.get("resources", {})
    keys = ("action", "method", "scope", "share_trial", "share_values", "destination", "learning_output")
    result = {k: True for k in ("proposal", "question", "mandate", "inquiry", "trial", "notices",
                                "base", "independent_extraction", "proposal_failed") if payload.get(k)}
    result["resources"] = {k: resources[k] for k in keys if k in resources}
    result["origin"] = payload.get("origin")
    result["projection_version"] = 2
    result["draft_fragments"], result["draft_fragments_complete"] = draft_index(payload)
    result["extraction_digest"] = digest(payload.get("independent_extraction"))
    result["interview"] = bool(payload.get("interview_open"))
    result["supplement"] = next((digest(a) for a in payload.get("answers", []) if a["action"] == action), None)
    result["command"] = (payload.get("mandate") or {}).get("command")
    if payload.get("observation"):
        result["observation"] = digest(payload["observation"])
    result["input"] = digest([payload.get(k) for k in (
        "materials", "source_log", "answers", "zone", "tables", "observed_only")])
    return result


def head(row):
    return digest(["tally/learning-event/2", row.id, row.study_id, row.actor_id, row.action_id,
                   row.revision, row.kind, row.parent_digest, row.payload_digest, row.delta])


def project_row(row, payload):
    from ..contracts import require
    expected = compact(payload, row.action_id)
    if "projection_version" not in row.delta:
        # Both historical variants were unversioned. Authenticate the original
        # wire shape without migrating it or changing a link in the chain.
        expected.pop("projection_version", None)
        expected.pop("draft_fragments_complete", None)
        if "draft_fragments" not in row.delta:
            expected.pop("draft_fragments", None)
    require(row.payload_digest == digest(payload) and digest(row.delta) == digest(expected),
            "invalid_history", "本版事实与学习事件不一致。", status=409)
    return dict(task_id=row.study_id, revision=row.revision, actor_id=row.actor_id, action_id=row.action_id,
                kind=row.kind, current=payload, head=head(row), event_id=row.id)


async def load(session, task, payload):
    from sqlalchemy import select
    from app.db.models_tally import TallyLearningEvent as Event
    from ..contracts import require

    events = list(await session.scalars(select(Event).where(Event.study_id == task.id)
                                       .order_by(Event.revision).execution_options(populate_existing=True)))
    require(len(events) == task.revision and events, "invalid_history", "缺少学习事件。")
    previous, index = "", []
    for revision, row in enumerate(events, 1):
        require(row.revision == revision and row.actor_id == task.actor_id and row.parent_digest == previous,
                "invalid_history", "学习修订或授权主体不连续。")
        previous = head(row)
        index.append(dict(task_id=task.id, actor_id=task.actor_id, action_id=row.action_id, head=previous,
                          event_id=row.id, payload_digest=row.payload_digest,
                          revision=revision, kind=row.kind, payload=row.delta))
    return Journal(index, project_row(events[-1], payload))


async def extraction_history(session, task):
    """Resolve overflow only for a model turn. Never copy old facts into the study."""
    from sqlalchemy import select
    from app.db.models_tally import TallyEvent
    from ..contracts import Refusal
    from . import learn_reextract, learn_signing, learning

    journal = task.journal
    if not journal:
        return journal  # A stale retry may still resolve to its historical action.
    pending = {entry["revision"] for entry in journal
               if entry["payload"].get("draft_fragments_complete") is not True}
    if not pending:
        return journal
    entries = list(journal)
    state = task.state
    history = {}
    if min(pending) < task.revision:
        rows = await session.scalars(select(TallyEvent.details).where(
            TallyEvent.subject_id == task.id, TallyEvent.kind == "study_revision",
            TallyEvent.actor_id == task.actor_id))
        history = {r.get("revision"): r for r in rows}
    for revision in range(task.revision, min(pending) - 1, -1):
        entry = journal[revision - 1]
        try:
            if revision < task.revision:
                state = learning.restore_prior(state, history[revision])
            if state["review_basis"] != entry["head"] or digest(learn_signing.facts(state)) != entry["payload_digest"]:
                break
            if revision in pending:
                fragments = learn_reextract.full_fragments(state)
                projection = dict(entry["payload"], draft_fragments=fragments, draft_fragments_complete=True)
                entries[revision - 1] = dict(entry, payload=projection)
        except (KeyError, TypeError, AttributeError, ValueError, Refusal):
            # The untouched incomplete entries force withholding. Never assume
            # a missing reverse delta means the earlier draft was empty.
            break
    return Journal(entries, journal.current)
