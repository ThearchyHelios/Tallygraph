"""Coverage grades describe evidence. They cannot grant submission or publication."""
from __future__ import annotations

from pydantic import Field
from ..tsm.binding import DayBinding, TableRef
from ..tsm import predicates

from ..contracts import Contract, Member, digest, require
from . import learn_registration


class Batch(Contract):
    # The operator selects columns in another approved snapshot, never a supplied count.
    table: Member
    day: Member
    count: Member


class Observation(Contract):
    version: Member
    option_id: Member
    item_ids: list[Member] = Field(min_length=1, max_length=4096)
    batch: Batch | None = None


def record(state, turn, request, grant):
    """An authenticated operator confirms one interpretation and period, before any read."""
    choice = request.observation
    m = state.get("mandate")
    require(grant and m and request.period and request.request_id and choice.version == m["version"]
            and m["actor"] == turn.actor and m["task_id"] == turn.uid and m["status"] == "open"
            and m["scope"] == learn_registration.scope_of(state) and m["material"] == digest(state["materials"])
            and m["answers"] == digest(state.get("answers", [])) and state["proposal"] == m["original"]
            and not m["original"]["roster"] and not m["original"]["unresolved"]
            and not m["original"]["question"] and not state.get("notices"),
            "observation_scope", "探索必须绑定授权、原提议、明确期间和已核对的单表范围。")
    opt, *others = list(learn_registration.options(m))
    require(not others and choice.option_id == opt["id"]
            and choice.item_ids == [i["id"] for i in opt["items"]],
            "observation_items", "请核对本版唯一解释的全部登记项。")
    entry = dict(kind="observation", revision=turn.revision, action=turn.action_id,
                 actor=turn.actor, period=request.period.wire(), scope=m["scope"], authority=grant,
                 decision=choice.wire())
    state["observation"] = entry
    turn.usage["observation"] = digest(entry)


def batch_link(state):
    decision = (state.get("observation") or {}).get("decision", {})
    fields = decision.get("batch")
    if not fields:
        return None
    table, day, count = fields["table"], fields["day"], fields["count"]
    control = state["tables"].get(table)
    data = state["tables"][state["proposal"]["fact"]["table"]]
    require(control and control["source_id"] != data["source_id"] and control["snapshot_id"]
            and control["snapshot_id"] != data["snapshot_id"] and day != count
            and {day, count} <= control["columns"].keys(),
            "batch_scope", "批次核对需要另一份可访问的控制表，每日一条控制数。")
    types = control["columns"]
    for name, kind in ((day, "date"), (count, "number")):
        predicates.domain(types[name], kind)
    link = DayBinding(**{k: control[k] for k in TableRef.model_fields},
                      date_column=day, fields={"total": count})
    link._physical = {name: types[name] for name in (day, count)}
    return link


def levels(task, report):
    """Ignore display flags. A superseded or partial receipt cannot be a control total."""
    state = task.state
    trial = state.get("trial") or {}
    feedback = trial.get("feedback", {})
    results = feedback.get("results", [])
    if not getattr(task, "learning_head", None) or getattr(task, "in_flight", False):
        return []
    if report["ready"]:
        return ["L3"]  # assess() already proved exactly one result with independent day keys.
    output = ["L1" if value.get("value") is not None and not value.get("issue") else None for value in results]
    observation = state.get("observation")
    if not observation or output != ["L1"] or not getattr(task, "observation_verified", False):
        return output
    proof = results[0]["proof"]
    batch = observation["decision"].get("batch")
    if (batch and proof.get("batch", {}).get("matched") is True
            and feedback["period"] == observation["period"] and proof["complete"] is False
            and proof.get("observed_keys")):
        return ["L2"]
    return output
