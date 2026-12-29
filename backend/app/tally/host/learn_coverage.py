"""Mechanical coverage of authorized originals, without a semantic or eligibility verdict.

The Host supplies whole versioned projections and an optional, private lookup of
the currently authorized registration. Only citations may come from a model.
Hashes bind coordinates to data. They do not authenticate the supplying party.
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from typing import Any

from ..contracts import Json, digest

__all__ = ("inventory", "check")

_MAX_SOURCES = 64
_MAX_UNITS = 4096
_MAX_LINKS = 8192
_MAX_FIELD = 32
_PIN_KEY_LIMITS = {"dependencies": 96, "unit_map": 40}
_FORMAT = "tally/learning-coverage/1"
_SOURCE = {"source_id", "kind", "version", "shape", "complete"}
_METRIC_SOURCE = _SOURCE | {"metric_ref"}
_CITATION = {"item_id", "unit_id", "source_id", "version", "position", "value"}
_REGISTER = {"task_id", "scope", "version", "registration_id", "actor_id", "authority",
             "requirements", "dispositions"}
Lookup = Callable[[str, str, str], Json | None]
Pair = tuple[str, str]
Originals = dict[str, str | None]


def _require(condition: bool, code: str) -> None:
    if not condition:
        raise ValueError(code)


def _fields(obj: Any, fields: set[str]) -> bool:
    return type(obj) is dict and obj.keys() == fields


def _id(value: Any) -> bool:
    return type(value) is str and 0 < len(value) <= 256 and bool(value.strip())


def _bounded(data: Any, *, citation_units: dict[str, Json] | None = None) -> None:
    """Check each input before hashing or expanding. No prefix is ever accepted."""
    remaining = 4 * 1024 * 1024
    nodes = 131072

    def pin_field(row: Json) -> str | None:
        # Only metric sources and citations of their inventory units contain a pin.
        if citation_units is None:
            if row.get("kind") == "metric" and _fields(row, _METRIC_SOURCE):
                return "metric_ref"
        elif (_fields(row, _CITATION) and _id(row["unit_id"])
              and citation_units.get(row["unit_id"], {}).get("kind") == "metric"):
            return "value"
        return None

    def visit(value: Any, depth: int, *, pin: bool = False, key_limit: int = _MAX_FIELD) -> None:
        nonlocal remaining, nodes
        nodes -= 1
        _require(depth <= 6 and nodes >= 0, "coverage_limit")
        if type(value) is str:
            _require(len(value) <= 65536, "coverage_limit")
            remaining -= len(value.encode("utf-8"))
            _require(remaining >= 0, "coverage_limit")
        elif type(value) in (list, dict):
            _require(len(value) <= _MAX_LINKS, "coverage_limit")
            if type(value) is dict:
                field = pin_field(value) if depth == 1 and type(data) is list else None
                for key, child in value.items():
                    _require(type(key) is str and len(key) <= key_limit, "coverage_field")
                    # Only the immediate keys of these two maps carry object IDs or unit names.
                    limit = _PIN_KEY_LIMITS.get(key, _MAX_FIELD) if pin else _MAX_FIELD
                    visit(child, depth + 1, pin=key == field, key_limit=limit)
            else:
                for child in value:
                    visit(child, depth + 1)
        elif value is not None and type(value) is not bool:
            _require((type(value) is int and value.bit_length() <= 256)
                     or (type(value) is float and math.isfinite(value)), "coverage_scalar")

    visit(data, 0)


def _positions(source: Json, left: int) -> Iterator[tuple[Json, Any]]:
    kind, shape = source["kind"], source["shape"]
    _require(type(shape) is list and len(shape) == (2 if kind == "cells" else 1)
             and all(type(n) is int and n > 0 for n in shape), "coverage_shape")
    if kind == "text":
        text = source.get("text")
        _require(_fields(source, _SOURCE | {"text"}) and type(text) is str
                 and shape == [len(text)], "coverage_text")
        start = 0
        for line, physical in zip(text.splitlines(), text.splitlines(keepends=True), strict=True):
            if line:
                yield {"start": start, "end": start + len(line)}, line
            start += len(physical)
        return
    if kind == "metric":
        from ..tsm.knowledge import MetricRefProposal

        _require(_fields(source, _METRIC_SOURCE) and shape == [1], "coverage_metric")
        pin = MetricRefProposal.model_validate(source["metric_ref"])
        _require(pin.metric_tag == source["source_id"] and pin.wire() == source["metric_ref"], "coverage_metric")
        yield {"metric_tag": pin.metric_tag}, pin.wire()
        return

    table, columns = source.get("table"), source.get("columns")
    _require(kind in ("catalog", "cells") and _id(table) and type(columns) is list
             and len(columns) == shape[-1], "coverage_columns")
    _require(math.prod(shape) <= left, "coverage_limit")
    if kind == "catalog":
        _require(_fields(source, _SOURCE | {"table", "columns"}) and all(
            _fields(c, {"name", "type"}) and _id(c["name"]) and _id(c["type"]) for c in columns),
            "coverage_catalog")
        names = [c["name"] for c in columns]
    else:
        _require(_fields(source, _SOURCE | {"table", "columns", "rows"})
                 and all(_id(c) for c in columns), "coverage_cells")
        names = columns
    _require(len(set(names)) == len(names), "coverage_ambiguous_column")
    if kind == "catalog":
        for j, col in enumerate(columns):
            yield dict(table=table, column=j, name=names[j]), dict(col)
        return

    rows = source["rows"]
    _require(type(rows) is list and len(rows) == shape[0], "coverage_rows")
    for i, row in enumerate(rows):
        _require(type(row) is list and len(row) == len(names), "coverage_width")
        for j, value in enumerate(row):
            _require(type(value) not in (dict, list), "coverage_cell")
            yield dict(table=table, row=i, column=j, name=names[j]), value


def _enumerate(task_id: str, scope: str, sources: list[Json]) -> tuple[Json, Originals]:
    _require(_id(task_id) and _id(scope), "coverage_scope")
    _require(type(sources) is list and 0 < len(sources) <= _MAX_SOURCES, "coverage_sources")
    _bounded(sources)
    for src in sources:
        _require(type(src) is dict and _SOURCE <= src.keys() and _id(src["source_id"])
                 and _id(src["version"]) and src["complete"] is True, "coverage_source")
    _require(len({s["source_id"] for s in sources}) == len(sources), "coverage_ambiguous_source")

    units, values = [], {}
    for src in sorted(sources, key=lambda s: s["source_id"]):
        before = len(units)
        pin = digest([_FORMAT, task_id, scope, src])
        for position, value in _positions(src, _MAX_UNITS - before):
            _require(len(units) < _MAX_UNITS, "coverage_limit")
            content = digest([pin, position, value])
            uid = digest([_FORMAT, pin, position, content])
            units.append(dict(id=uid, kind=src["kind"], source_id=src["source_id"],
                              version=src["version"], position=position, content=content))
            # Many distinct items can cite one large cell. Hash its literal once.
            values[uid] = value if src["kind"] == "text" or value is None else digest(value)
        _require(len(units) > before, "coverage_empty_source")
    return dict(version=digest([_FORMAT, task_id, scope, units]), units=units), values


def inventory(*, task_id: str, scope: str, sources: list[Json]) -> Json:
    """Compile the reverse inventory before a proposal, disposition or quote exists."""
    return _enumerate(task_id, scope, sources)[0]


def _registration(lookup: Lookup | None, task_id: str, scope: str, version: str,
                  values: Originals) -> tuple[str | None, set[Pair], dict[str, Json]]:
    pairs, decisions = set(), {}
    if lookup is None:
        return None, pairs, decisions
    _require(callable(lookup), "coverage_lookup")
    record = lookup(task_id, scope, version)
    if record is None:
        return None, pairs, decisions
    _bounded(record)
    _require(_fields(record, _REGISTER) and record["task_id"] == task_id and record["scope"] == scope
             and record["version"] == version and all(_id(record[k]) for k in (
                 "actor_id", "authority", "registration_id")), "coverage_registration")
    requirements, dispositions = record["requirements"], record["dispositions"]
    _require(type(requirements) is list and 0 < len(requirements) <= _MAX_LINKS
             and type(dispositions) is list and len(dispositions) <= len(values), "coverage_checklist")
    items = set()
    for row in requirements:
        _require(_fields(row, {"item_id", "unit_ids"}) and _id(row["item_id"])
                 and row["item_id"] not in items and type(row["unit_ids"]) is list
                 and 0 < len(row["unit_ids"]) <= _MAX_UNITS, "coverage_requirement")
        item = row["item_id"]
        items.add(item)
        for uid in row["unit_ids"]:
            _require(_id(uid) and uid in values and (item, uid) not in pairs, "coverage_requirement_unit")
            _require(len(pairs) < _MAX_LINKS, "coverage_limit")
            pairs.add((item, uid))
    for row in dispositions:
        _require(_fields(row, {"unit_id", "action", "reason"}) and _id(row["unit_id"])
                 and row["unit_id"] in values and row["unit_id"] not in decisions
                 and row["action"] in ("reviewed", "not_applicable", "pending")
                 and type(row["reason"]) is str and len(row["reason"]) <= 500
                 and (row["action"] != "not_applicable" or bool(row["reason"].strip())),
                 "coverage_disposition")
        decisions[row["unit_id"]] = dict(action=row["action"], reason=row["reason"])
    return record["registration_id"], pairs, decisions


def _compare(ref: Json, unit: Json, original: str | None) -> str:
    if ref["source_id"] != unit["source_id"] or ref["version"] != unit["version"]:
        return "source_changed"
    position, expected = ref["position"], unit["position"]
    if unit["kind"] == "text":
        if not _fields(position, {"start", "end"}):
            return "wrong_position"
        start, end = position["start"], position["end"]
        base = expected["start"]
        if not (type(start) is int and type(end) is int and base <= start < end <= expected["end"]):
            return "wrong_position"
        quote = ref["value"]
        if (type(quote) is not str or len(quote) != end - start or original is None
                or not original.startswith(quote, start - base, end - base)):
            return "wrong_value"
        return "matched" if position == expected else "partial"

    # Canonical JSON distinguishes false, 0 and 0.0, including in coordinates.
    if digest(position) != digest(expected):
        return "wrong_position"
    if original is None:
        return "null_cell"
    return "matched" if digest(ref["value"]) == original else "wrong_value"


def _target(ref: Any) -> Pair | None:
    if type(ref) is dict and _id(ref.get("item_id")) and _id(ref.get("unit_id")):
        return ref["item_id"], ref["unit_id"]
    return None


def _matches(citations: list[Json], units: dict[str, Json],
             values: Originals) -> tuple[set[Pair], list[Json], list[Json]]:
    _require(type(citations) is list and len(citations) <= _MAX_LINKS, "coverage_citations")
    _bounded(citations, citation_units=units)
    counts = Counter(_target(c) for c in citations)
    matches, partial, rejected = set(), [], []
    for index, ref in enumerate(citations):
        target = _target(ref)
        if not target or not _fields(ref, _CITATION):
            reason = "invalid_citation"
        elif counts[target] != 1:
            reason = "ambiguous_citation"
        elif target[1] not in units:
            reason = "unknown_unit"
        else:
            item, uid = target
            reason = _compare(ref, units[uid], values[uid])
            if reason == "matched":
                matches.add(target)
                continue
            if reason == "partial":
                partial.append(dict(index=index, item_id=item, unit_id=uid, position=dict(ref["position"])))
                continue
        rejected.append(dict(index=index, reason=reason))
    return matches, partial, rejected


def _links(pairs: set[Pair]) -> list[Json]:
    return [dict(item_id=item, unit_id=uid) for item, uid in sorted(pairs)]


def _by_unit(pairs: set[Pair]) -> dict[str, set[str]]:
    index = defaultdict(set)
    for item, uid in pairs:
        index[uid].add(item)
    return index


def check(*, task_id: str, scope: str, sources: list[Json], citations: list[Json],
          lookup: Lookup | None = None) -> Json:
    """Compare exact item/coordinate pairs, never infer a fact from a match.

    The trusted lookup receives only (task_id, scope, inventory_version). None
    means unknown, not an empty authoritative checklist. Malformed or stale
    inputs raise ValueError. A disposition cannot change either comparison set.
    """
    plan, values = _enumerate(task_id, scope, sources)
    units = {u["id"]: u for u in plan["units"]}
    registry, required, decisions = _registration(lookup, task_id, scope, plan["version"], values)
    matched, partial, rejected = _matches(citations, units, values)
    cited, listed = _by_unit(matched), _by_unit(required)
    missing = [uid for uid in units if uid not in cited]
    common = [uid for uid in missing if uid not in listed]
    review, residual = [], []
    for uid, unit in units.items():
        disposition = decisions.get(uid, dict(action="pending", reason=""))
        candidates = cited.get(uid, set())
        registered = listed.get(uid, set())
        review.append(dict(unit_id=uid, candidate_items=sorted(candidates),
                           registry_items=sorted(registered) if registry else None, **disposition))

        # Even a fully cited, reviewed grid is still available for sampling.
        reasons = ["text_semantics_unknown" if unit["kind"] == "text" else "spot_check"]
        if not candidates:
            reasons.append("not_cited")
        if not registry:
            reasons.append("registry_unknown")
        elif not registered:
            reasons.append("unlisted")
        elif candidates != registered:
            reasons.append("item_mismatch")
        if disposition["action"] != "reviewed":
            reasons.append(disposition["action"])
        residual.append(dict(unit_id=uid, reasons=reasons))

    return dict(**plan, registry=registry, matched=_links(matched), partial=partial,
                rejected=rejected, missing=missing, review=review, residual=residual,
                semantic_coverage="unknown",
                intersection=_links(matched & required) if registry else None,
                candidate_only=_links(matched - required) if registry else None,
                registry_only=_links(required - matched) if registry else None,
                common_omissions=common if registry else None)
