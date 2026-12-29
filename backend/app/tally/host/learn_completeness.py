"""Coverage grades describe evidence. They cannot grant submission or publication."""
from __future__ import annotations

from pydantic import Field
from ..tsm.binding import DayBinding, TableRef
from ..tsm import predicates

from ..contracts import Contract, Member, Period, Refusal, digest, require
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
    retained: list[Member] = Field(default_factory=list, max_length=12)


def observation_scope(state):
    """Conditional exploration never discharges a question or a missing proof."""
    m = state.get("mandate")
    if not m or m["status"] != "open":
        return None
    original = m["original"]
    if (original["roster"] or original["question"] or state.get("question") or state.get("notices")
            or len(original["variants"]) != 1 or state["proposal"] != original):
        return None
    if original["unresolved"] and state.get("observed_only") is not True:
        return None
    # Index the occurrence, including identical comments, against this exact offer.
    return [dict(id=digest([m["version"], "unresolved", index, value]), text=value)
            for index, value in enumerate(original["unresolved"])]


def record(state, turn, request, grant):
    """An authenticated operator confirms one interpretation and period, before any read."""
    choice = request.observation
    m = state.get("mandate")
    require(grant and m and request.period and request.request_id and choice.version == m["version"]
            and m["actor"] == turn.actor and m["task_id"] == turn.uid and m["status"] == "open"
            and m["scope"] == learn_registration.scope_of(state) and m["material"] == digest(state["materials"])
            and m["answers"] == digest(state.get("answers", [])) and state["proposal"] == m["original"]
            and (pending := observation_scope(state)) is not None,
            "observation_scope", "探索必须绑定授权、原提议、明确期间和已核对的单表范围。")
    require(choice.retained == [u["id"] for u in pending]
            and (not pending or choice.batch is None),
            "observation_unresolved", "逐项保留未决前提。存在未决前提时只可做最低等级的条件试算。")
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


def _matched_control(state, observation, feedback, proof):
    """A true flag alone cannot identify the daily control that was compared."""
    try:
        batch = batch_link(state)
        if not batch:
            return False
        period = Period.model_validate(observation["period"])
        control = proof["batch"]
        return (feedback["period"] == observation["period"] and proof["complete"] is False
                and bool(proof["observed_keys"]) and control["matched"] is True
                and control["snapshot"] == batch.snapshot_id and control["table"] == batch.table
                and control["day"] == batch.date_column and control["count"] == batch.fields["total"]
                and type(control["days"]) is int and type(control["received"]) is int
                and control["received"] == control["days"] == period.days and bool(control["control"]))
    except (KeyError, TypeError, ValueError, AttributeError, Refusal):
        return False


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
    if _matched_control(state, observation, feedback, results[0].get("proof")):
        return ["L2"]
    return output
