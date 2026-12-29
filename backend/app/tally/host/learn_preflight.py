"""Read-only learning input checks. No principal, model, session or eligibility token."""
from __future__ import annotations

from contextlib import nullcontext
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from ..contracts import Period, Refusal, digest, require
from ..editions import LEARNING_METHOD
from ..tsm.binding import Calendar
from . import agent, learn_coverage, learn_inventory
from .learning import Source

VERSION = "tally.learning.preflight/1"


class Request(BaseModel):
    """All submitted data is untrusted, including supposed prior decisions.

    Pass original text, typed tables or existing immutable references. Request and
    scope are opaque user input. No claim about authorship follows from a digest.
    """
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    version: Literal["tally.learning.preflight/1"]
    purpose: str | None = Field(default=None, max_length=128)
    scope: JsonValue = None
    request: JsonValue = None
    materials: str | None = Field(default=None, max_length=24000)
    zone: str | None = Field(default=None, max_length=80)
    period: dict[str, JsonValue] | None = None
    sources: list[Source] | None = Field(default=None, max_length=12)
    originals: list[dict[str, JsonValue]] = Field(default_factory=list, max_length=64)
    citations: list[dict[str, JsonValue]] = Field(default_factory=list, max_length=8192)
    decisions: JsonValue = None
    evidence: JsonValue = None
    proposal: dict[str, JsonValue] | None = None


def calendar(zone):
    try:
        return Calendar(zone=zone)
    except ValueError:
        raise Refusal("unknown_zone", "请选择业务日历使用的 IANA 时区。") from None


def distinct(choices):
    require(len({(c.source_id, c.table) for c in choices}) == len(choices),
            "duplicate_table", "同一张表只能选择一次。")


def originals(text, additional, scope):
    """Content addresses depend on originals and scope, never on supplied citations."""
    sources = list(additional)
    if text is not None:
        require(len(text.strip()) >= 5, "short_material", "材料须有至少五个有效字符。")
        sources.insert(0, learn_inventory.original(text))
    key = digest(["input", scope])
    try:
        return learn_coverage.inventory(task_id=key, scope=scope, sources=sources)
    except ValueError:
        raise Refusal("coverage_missing", "原件范围、位置、版本或内容不完整。") from None


def start(request):
    """Before any external read, enforce the same input rules as the public preflight."""
    clock = calendar(request.zone)
    distinct(request.sources)
    metrics = getattr(request, "published_metrics", None)
    require(request.sources or metrics, "missing_source", "请选择授权表或已发布指标。")
    scope = [clock.zone, [s.wire() for s in request.sources]]
    if metrics:
        scope.append(request.wire()["published_metrics"])
    originals(request.materials, [], digest(scope))
    return clock


def _citations(plan, rows, inputs):
    # Resolve raw coordinates by exact position. Never choose a duplicate, a
    # different version, or a whole row on behalf of an incomplete reference.
    units = {(u["source_id"], u["version"], digest(u["position"])): u for u in plan["units"]}
    lines = {}
    for unit in plan["units"]:
        if unit["kind"] == "text":
            lines.setdefault((unit["source_id"], unit["version"]), []).append(unit)
    result = []
    for index, item in enumerate(rows):
        ref = dict(item)
        if "unit_id" not in ref:
            position = ref.get("position")
            key = ref.get("source_id"), ref.get("version")
            unit = units.get((*key, digest(position)))
            if (not unit and isinstance(position, dict) and set(position) == {"start", "end"}
                    and all(type(n) is int for n in position.values())):
                unit = next((u for u in lines.get(key, ())
                             if u["position"]["start"] <= position["start"] < position["end"]
                             <= u["position"]["end"]), None)
            if unit:
                ref["unit_id"] = unit["id"]
        ref.setdefault("item_id", str(index))
        result.append(ref)
    return learn_coverage.check(**inputs, citations=result)


def inspect(request: Request, *, disable_hints=False):
    """One operation. Unverified input is never forwarded as a trusted registration."""
    from . import active_learning

    with active_learning.without_hints() if disable_hints else nullcontext():
        return _inspect(request, active_learning)


def _inspect(body, learning):
    raw = body.model_dump(mode="json", exclude_unset=True)
    try:
        input_hash = digest(raw)
    except (TypeError, ValueError, RecursionError):
        raise Refusal("invalid_input", "原始请求无法按原精度标识。") from None
    # A time interval and a supplied scope are axes of the same request. Never
    # include a candidate, a citation or a self-reported decision in their identity.
    scope = digest([body.purpose, body.scope, body.zone, body.period,
                    [s.wire() for s in body.sources] if body.sources is not None else None])
    events = []
    refusal = None

    def add(stage, status, code, path=None, **result):
        nonlocal refusal
        record = dict(sequence=len(events), stage=stage, status=status, code=code,
                      position=path or stage, **result)
        events.append(record)
        if status == "conflict" and refusal is None:
            refusal = dict(record)

    if body.zone is None:
        add("zone", "unknown", "no_zone")
    else:
        try:
            clock = calendar(body.zone)
            add("zone", "satisfied", "valid_clock", basis=digest(clock.wire()))
        except Refusal as exc:
            add("zone", "conflict", exc.code)
    if body.period is None:
        add("period", "unknown", "no_period")
    else:
        try:
            interval = Period.model_validate(body.period)
            if body.period == interval.wire():
                add("period", "satisfied", "valid_window", basis=digest(interval.wire()), days=interval.days)
            else:
                add("period", "unknown", "noncanonical_window")
        except ValidationError:
            add("period", "conflict", "invalid_window")
    if body.sources:
        try:
            distinct(body.sources)
            add("sources", "satisfied", "distinct_request_references")
        except Refusal as exc:
            add("sources", "conflict", exc.code)
    else:
        add("sources", "unknown", "no_source_references")

    plan = None
    if body.materials is None and not body.originals:
        add("inventory", "unknown", "originals_missing")
    else:
        try:
            plan = originals(body.materials, body.originals, scope)
            add("inventory", "satisfied", "physical_coordinates", basis=plan["version"],
                units=len(plan["units"]))
        except Refusal as exc:
            add("inventory", "unknown", exc.code)
    if not body.citations:
        add("citations", "unknown", "no_citations")
    elif not plan:
        add("citations", "not_reached", "inventory_unavailable")
    else:
        given = list(body.originals)
        if body.materials is not None:
            given.insert(0, learn_inventory.original(body.materials))
        try:
            checked = _citations(plan, body.citations, dict(
                task_id=digest(["input", scope]), scope=scope, sources=given))
        except (ValueError, TypeError, KeyError):
            add("citations", "unknown", "invalid_coordinates")
        else:
            errors = {item["index"]: item["reason"] for item in checked["rejected"]}
            partial = {item["index"] for item in checked["partial"]}
            for i, row in enumerate(body.citations):
                reason = errors.get(i)
                status = ("conflict" if reason in {"wrong_value", "wrong_position", "source_changed"}
                          else "unknown" if reason else "satisfied")
                add("citations", status, reason or ("literal_part" if i in partial else "literal_match"),
                    f"citations[{i}]", basis=digest([plan["version"], row]))

    catalog = {o["source_id"]: {"columns": {c["name"]: c["type"] for c in o["columns"]}}
               for o in body.originals if o["kind"] == "catalog"} if plan else {}
    if body.proposal is None:
        add("proposal", "unknown", "not_supplied")
    elif body.materials is None or not catalog:
        add("proposal", "not_reached", "unbound_originals")
    else:
        try:
            parsed = learning.candidate({"materials": body.materials, "tables": catalog}, body.proposal)
        except (agent.Repair, Refusal, ValidationError, KeyError, ValueError, TypeError, IndexError):
            add("proposal", "unknown", "invalid_proposal")
        else:
            if "proposal" in parsed:
                add("proposal", "satisfied", "structural_only", basis=digest(parsed["proposal"]))
            else:
                add("proposal", "unknown", "no_executable_proposal")

    for stage in ("identity", "source_authority", "registration"):
        add(stage, "unknown", "requires_authenticated_records")
    for stage in ("obligations", "trial", "eligibility"):
        add(stage, "not_reached", "unverified_prerequisites")
    return dict(version=VERSION, method=LEARNING_METHOD, scope=scope, request_hash=input_hash,
                controls=dict(hints_enabled=learning.hints_enabled(), hints_used=False),
                events=events, first_conflict=refusal, qualifications=dict(submit=None, publish=None),
                usage=dict(model_requests=0, source_reads=0, writes=0))
