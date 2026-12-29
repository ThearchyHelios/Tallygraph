"""Contract 6 (Phase 3 — R1-hardened v3): Cross-Metric DAG, Goal-Driven TAE Planning & Multi-Dim Discovery.

Strictly acyclic Tier-3 contract module (imports only `contracts`, `tsm.binding`, `tsm_ir`, `tse_plan`).
Preserves all Phase 1 (`tae.graph/2.0.0`) and Phase 2 (`tae.graph/2.2.0`) wire shapes & replay bytes.
"""
from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from itertools import pairwise
from math import prod
from typing import Any, Literal, Protocol, Self, runtime_checkable
from zoneinfo import ZoneInfo

from pydantic import Field, StrictBool, StrictInt, ValidationError, field_validator, model_validator

from ..contracts import Contract, Json, Key, Label, Member, Operation, Period, Refusal, digest, exact, number
from ..tsm.binding import Calendar
from .proofs import CompiledRuleSchedule, RuleWindowSlice
from .tse_plan import ExecutionResultV2, PushdownDecision
from .tsm_ir import (
    _ASSURANCE_RANK,
    AssuranceLevel,
    DefinitionGraph,
    LiteralStr,
    PredicateExpr,
    PredicateLeaf,
    ReleaseWrapperV2,
)

EDITION_V3 = "tae.graph/3.0.0"
AnalysisGoalKind = Literal["read", "compare", "locate_drivers", "formula_decompose", "multi_dim_discover", "restate"]
_MAX_METRIC_DAG_DEPTH = 16
_MAX_METRIC_RELEASES = 32
_MAX_DAG_EDGES = (_MAX_METRIC_RELEASES + 1) * 64
_VALID_SIDES = frozenset({"target", "reference", "trial"})
_VALID_PURPOSES = frozenset({"explore", "workflow", "monitor", "report", "investigation", "restate"})
_VALID_DIALECTS = frozenset({"sqlite", "postgres", "mysql", "oracle"})
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_ISO_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_STRICT_TZ_ISO_RE = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])$"
)
_SQLITE_RECEIPT_TZ_RE = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.([0-9]{1,9}))?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])$"
)
_NAIVE_ISO_RE = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?$"
)


def _parse_strict_tz_datetime(raw: Any, field_name: str) -> datetime:
    """Reject numeric/bool epochs, naive datetimes, malformed/lossy offsets, sub-microseconds & UTC overflow."""
    if isinstance(raw, (bool, int, float)):
        raise ValueError(f"{field_name} 不接受数值或布尔时间戳，请使用带时区的 ISO 8601 字符串。")
    if isinstance(raw, datetime):
        dt = raw
    elif isinstance(raw, str) and raw.strip():
        s = raw.strip()
        if s.endswith("-00:00") or not _STRICT_TZ_ISO_RE.fullmatch(s):
            raise ValueError(f"{field_name} 必须是规范的带整分钟时区偏移的 ISO 8601 时间戳（精确至微秒）。")
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"{field_name} 不是合法的 ISO 8601 时间戳。") from exc
    else:
        raise ValueError(f"{field_name} 必须是带时区偏移的 ISO 8601 时间戳。")
    offset = dt.utcoffset()
    if offset is None:
        raise ValueError(f"{field_name} 必须携带显式时区偏移。")
    if offset.microseconds != 0 or int(offset.total_seconds()) % 60 != 0:
        raise ValueError(f"{field_name} 的时区偏移必须为整分钟（禁止亚分钟损耗偏移）。")
    try:
        dt.astimezone(UTC)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"{field_name} 转换为 UTC 时溢出或超出合法范围。") from exc
    return dt


def _localize_wall_utc(wall: datetime, cal: Calendar, field_name: str) -> datetime:
    zone = ZoneInfo(cal.zone)
    local = wall.replace(tzinfo=zone, fold=0)
    try:
        utc = local.astimezone(UTC)
        roundtrip = utc.astimezone(zone).replace(tzinfo=None)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"{field_name} 超出合法 UTC 范围。") from exc
    if local.utcoffset() != local.replace(fold=1).utcoffset() or roundtrip != wall:
        raise ValueError(f"{field_name} 存在跳时或重复本地时刻。")
    return utc


def _calendar_cut_utc(day: date, cal: Calendar) -> datetime:
    wall = datetime.combine(day, cal.exceptions.get(day, cal.cutoff))
    return _localize_wall_utc(wall, cal, "业务日历切点")


_DATE_TYPE_RE = re.compile(r"^DATE$")
_TIMESTAMP_TYPE_RE = re.compile(
    r"^(?:TIMESTAMP(?:\([0-6]\))?(?: WITH(?:OUT)? TIME ZONE)?|TIMESTAMPTZ(?:\([0-6]\))?|DATETIME(?:\([0-6]\))?)$"
)
_PG_INSTANT_RE = re.compile(r"^(?:TIMESTAMPTZ(?:\([0-6]\))?|TIMESTAMP(?:\([0-6]\))? WITH TIME ZONE)$")
_MYSQL_INSTANT_RE = re.compile(r"^TIMESTAMP(?:\([0-6]\))?$")


def _sql_storage_family(sql_type: str) -> str:
    spec = " ".join((sql_type or "").upper().split())
    if _DATE_TYPE_RE.fullmatch(spec):
        return "date"
    if _TIMESTAMP_TYPE_RE.fullmatch(spec):
        return "timestamp"
    return "other"


def _is_native_instant(dialect: str, sql_type: str) -> bool:
    spec = " ".join((sql_type or "").upper().split())
    if dialect == "mysql":
        return bool(_MYSQL_INSTANT_RE.fullmatch(spec))
    if dialect == "postgres":
        return bool(_PG_INSTANT_RE.fullmatch(spec))
    return False


_INT_TYPE_RE = re.compile(r"^(?:INT[248]?|INTEGER|SMALLINT|BIGINT|TINYINT|MEDIUMINT)(?:\([0-9]+\))?(?: UNSIGNED)?$")
_TEXT_TYPE_RE = re.compile(
    r"^(?:TEXT|LONGTEXT|MEDIUMTEXT|TINYTEXT|VARCHAR2?|STRING|CHAR|NCHAR|NVARCHAR2?|"
    r"BPCHAR|CHARACTER(?: VARYING)?)(?:\([0-9]+(?: CHAR| BYTE)?\))?$"
)
_TIME_TYPE_RE = re.compile(r"^TIME(?:\([0-6]\))?(?: WITH(?:OUT)? TIME ZONE)?$")
_LOOKUP_NODE_RE = re.compile(r"^lookup_[1-9]\d*$")
_AGG_NODE_RE = re.compile(r"^aggregate_[0-9]+(?:\.[0-9a-f]{16,128})?$")


def _is_text_storage(spec: str) -> bool:
    return bool(_TEXT_TYPE_RE.fullmatch(spec)) or spec == "UUID" or bool(_TIME_TYPE_RE.fullmatch(spec))


def _needs_key_stream(g: DefinitionGraph, fid: str, dialect: str, fact_types: dict[str, Any]) -> bool:
    """Mirror tse/database.py:validate_term_types + tse/pushdown.py:FactSQL.needs_key_stream exactly."""
    if dialect == "sqlite":
        return False
    fact = g.facts[fid]
    fb = g.binding.facts[fid]
    for term in fact.grain_terms:
        kind = g.glossary.terms[term].value_kind
        col = fb.term_columns[term]
        declared = fb.physical_types.get(col, "")
        live = str(fact_types.get(col, ""))
        live_spec = " ".join(live.upper().split())
        if declared:
            physical = declared
        elif kind == "number" and (_is_text_storage(live_spec) or live_spec == "MONEY"):
            physical = live
        else:
            physical = ""
        spec = " ".join(physical.upper().split())
        if kind == "boolean":
            is_bool_enc = (
                spec in {"BOOLEAN", "BOOL"}
                or bool(_INT_TYPE_RE.fullmatch(spec))
                or (bool(_TEXT_TYPE_RE.fullmatch(spec)) and spec != "UUID" and not spec.startswith("TIME"))
            )
            if not is_bool_enc:
                return True
        elif kind == "number":
            if g.numeric.mode == "bounded_decimal":
                if not _INT_TYPE_RE.fullmatch(spec):
                    return True
            elif spec and _is_text_storage(spec):
                return True
    return False


def _active_fact_edges_and_pop(
    g: DefinitionGraph, fid: str, period: Period, groups: list[str], scope_filters_raw: Any
) -> tuple[list[Any], bool]:
    """Derive active joins and effective population presence per slice mirroring tsm/rules.py:176-199."""
    fact = g.facts[fid]
    terms: set[str] = {fact.day_term, *fact.grain_terms, *groups}
    has_pop = (
        g.evaluation_scope.population is not None
        or fact.population is not None
        or scope_filters_raw is not None
    )
    if g.evaluation_scope.population is not None:
        terms.update(g.evaluation_scope.population.referenced_terms())
    if fact.population is not None:
        terms.update(fact.population.referenced_terms())
    if scope_filters_raw is not None:
        terms.update(PredicateExpr.model_validate(scope_filters_raw).referenced_terms())
    for op in g.operands.values():
        if op.fact_id == fid:
            if op.measure_term:
                terms.add(op.measure_term)
            if op.where is not None:
                terms.update(op.where.referenced_terms())
    scopes_by_id: dict[str, list[Any]] = {}
    for layer in g.rule_layers:
        if layer.target_scope == "population" or (
            layer.target_scope in g.operands and g.operands[layer.target_scope].fact_id == fid
        ):
            scopes_by_id.setdefault(layer.target_scope, []).append(layer)
    for scope_name, scope_layers in scopes_by_id.items():
        points = {period.start, period.end}
        for layer in scope_layers:
            if layer.effective is not None:
                if period.start < layer.effective.start < period.end:
                    points.add(layer.effective.start)
                if period.start < layer.effective.end < period.end:
                    points.add(layer.effective.end)
        cuts = sorted(points)
        for s_start, s_end in zip(cuts, cuts[1:], strict=False):
            window_layers = [
                layer for layer in scope_layers
                if layer.effective is None or not (layer.effective.end <= s_start or s_end <= layer.effective.start)
            ]
            decisions: dict[tuple[Any, ...], tuple[Any, list[Any], list[Any]]] = {}
            for layer in window_layers:
                children = [child for child in window_layers if layer.layer_id in child.overrides]
                if any(child.applies_to is None for child in children):
                    continue
                key = (layer.effect == "exclude", digest(layer.predicate.wire()), tuple(c.layer_id for c in children))
                decisions.setdefault(key, (layer, children, []))[2].append(layer.applies_to)
            if decisions and scope_name == "population":
                has_pop = True
            for layer, children, guards in decisions.values():
                if None not in guards:
                    for guard in guards:
                        terms.update(guard.referenced_terms())
                for child in children:
                    if child.applies_to is not None:
                        terms.update(child.applies_to.referenced_terms())
                terms.update(layer.predicate.referenced_terms())
    edges = [e for _, e in sorted(g.binding.relations.items()) if e.from_fact == fid and terms & e.exposed_terms.keys()]
    return edges, has_pop


_RULE_INVERSE = {
    "eq": "ne", "ne": "eq",
    "gt": "le", "le": "gt",
    "lt": "ge", "ge": "lt",
    "in": "not_in", "not_in": "in",
    "present": "is_null", "is_null": "present",
}


def _rule_leaf(term: str, op: str, *values: Any) -> PredicateExpr:
    return PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id=term, op=op, values=list(values)))


def _rule_combine(op: str, expressions: list[PredicateExpr]) -> PredicateExpr:
    unique: dict[str, PredicateExpr] = {}
    for expr in expressions:
        for part in expr.children if expr.op == op else [expr]:
            unique.setdefault(digest(part.wire()), part)
    parts = list(unique.values())
    if len(parts) == 1:
        return parts[0]
    if len(parts) > 64:
        parts = [PredicateExpr(op=op, children=parts[i:i + 64]) for i in range(0, len(parts), 64)]
    return PredicateExpr(op=op, children=parts)


def _rule_truth(expr: PredicateExpr, *, positive: bool = True) -> PredicateExpr:
    if expr.op == "not":
        return _rule_truth(expr.children[0], positive=not positive)
    if expr.op == "leaf":
        atom = expr.leaf
        assert atom is not None
        test = expr if positive else _rule_leaf(atom.term_id, _RULE_INVERSE[atom.op], *atom.values)
        if atom.op in ("is_null", "present"):
            return test
        return _rule_combine("all", [_rule_leaf(atom.term_id, "present"), test])
    op = expr.op if positive else ("any" if expr.op == "all" else "all")
    return _rule_combine(op, [_rule_truth(child, positive=positive) for child in expr.children])


def _rule_not(expr: PredicateExpr) -> PredicateExpr:
    return PredicateExpr(op="not", children=[expr])


def _rule_any_true(guards: list[PredicateExpr]) -> PredicateExpr:
    first = guards[0].leaf
    if len(guards) > 1 and first and all(
        g.leaf and g.leaf.term_id == first.term_id and g.leaf.op in ("eq", "in") for g in guards
    ):
        values = list(dict.fromkeys(v for g in guards for v in g.leaf.values))  # type: ignore[union-attr]
        guards = [_rule_leaf(first.term_id, "in", *values[i:i + 500]) for i in range(0, len(values), 500)]
    return _rule_combine("any", [_rule_truth(guard) for guard in guards])


def _rule_window(day: str, period: Period | None) -> PredicateExpr:
    start = period.start.isoformat() if period else "1900-01-01"
    end = period.end.isoformat() if period else "9998-12-31"
    return _rule_combine("all", [_rule_leaf(day, "ge", start), _rule_leaf(day, "lt", end)])


def _rule_intersects(a: Period | None, b: Period | None) -> bool:
    return a is None or b is None or (a.start < b.end and b.start < a.end)


def _rule_slice(period: Period, layers: list[Any]) -> RuleWindowSlice:
    active: list[str] = []
    overridden: list[str] = []
    clauses: list[PredicateExpr] = []
    decisions: dict[tuple[Any, ...], tuple[Any, list[Any], list[Any]]] = {}
    for layer in layers:
        children = [child for child in layers if layer.layer_id in child.overrides]
        if any(child.applies_to is None for child in children):
            overridden.append(layer.layer_id)
            continue
        active.append(layer.layer_id)
        key = (layer.effect == "exclude", digest(layer.predicate.wire()), tuple(c.layer_id for c in children))
        decisions.setdefault(key, (layer, children, []))[2].append(layer.applies_to)
    for layer, children, guards in decisions.values():
        alternatives = [_rule_not(_rule_any_true(guards))] if None not in guards else []
        if children:
            alternatives.append(_rule_any_true([child.applies_to for child in children]))
        decision = _rule_truth(layer.predicate)
        alternatives.append(_rule_not(decision) if layer.effect == "exclude" else decision)
        clauses.append(_rule_combine("any", alternatives))
    return RuleWindowSlice(
        period=period,
        active_layer_ids=active,
        overridden_layer_ids=overridden,
        effective_predicate=_rule_combine("all", clauses) if clauses else None,
    )


def _rule_compact(day: str, groups: dict[str, tuple[PredicateExpr | None, list[str]]], window: Period) -> PredicateExpr:
    branches: list[PredicateExpr] = []
    guarded: dict[str, list[PredicateExpr]] = {}
    rejecting = all(expr is None or expr.op == "not" for expr, _ in groups.values())
    for key, (expr, dates) in groups.items():
        if rejecting:
            if expr is None:
                continue
            expr = expr.children[0]
        if len(dates) == 1:
            guard = _rule_leaf(day, "eq", dates[0])
        elif len(groups) > 1 and len(dates) > window.days // 2:
            other = sorted(d for k, (_, days) in groups.items() if k != key for d in days)
            guard = _rule_combine("all", [_rule_leaf(day, "not_in", *other[i:i + 500]) for i in range(0, len(other), 500)])
        else:
            guard = _rule_combine("any", [_rule_leaf(day, "in", *dates[i:i + 500]) for i in range(0, len(dates), 500)])
        if expr and expr.op == "all" and len(expr.children) > 1:
            first, *rest = expr.children
            if first.leaf and first.leaf.op == "present":
                guarded.setdefault(first.leaf.term_id, []).append(_rule_combine("all", [guard, *rest]))
                continue
        branches.append(_rule_combine("all", [guard, expr]) if expr else guard)
    for term, alternatives in guarded.items():
        branches.append(_rule_combine("all", [_rule_leaf(term, "present"), _rule_combine("any", alternatives)]))
    decision = _rule_combine("any", branches)
    return _rule_combine("all", [_rule_leaf(day, "present"), _rule_window(day, window), _rule_not(decision) if rejecting else decision])


def _rule_lower(day: str, slices: list[RuleWindowSlice]) -> PredicateExpr:
    runs: list[tuple[str, PredicateExpr | None, Period]] = []
    for item in slices:
        expr = item.effective_predicate
        key = digest(expr.wire() if expr else None)
        if runs and runs[-1][0] == key:
            runs[-1] = (key, expr, Period(start=runs[-1][2].start, end=item.period.end))
        else:
            runs.append((key, expr, item.period))
    present = _rule_leaf(day, "present")
    try:
        branches = [
            _rule_combine("all", [_rule_window(day, p), expr]) if expr else _rule_window(day, p)
            for _, expr, p in runs
        ]
        return _rule_combine("all", [present, _rule_combine("any", branches)])
    except ValidationError:
        groups: dict[str, tuple[PredicateExpr | None, list[str]]] = {}
        for key, expr, p in runs:
            _, dates = groups.setdefault(key, (expr, []))
            dates.extend((p.start + timedelta(days=i)).isoformat() for i in range(p.days))
        window = Period(start=slices[0].period.start, end=slices[-1].period.end)
        try:
            branches = []
            for expr, dates in groups.values():
                guard = _rule_combine("any", [_rule_leaf(day, "in", *dates[i:i + 500]) for i in range(0, len(dates), 500)])
                branches.append(_rule_combine("all", [guard, expr]) if expr else guard)
            return _rule_combine("all", [present, _rule_window(day, window), _rule_combine("any", branches)])
        except ValidationError:
            return _rule_compact(day, groups, window)


def _rule_proof_domain(g: DefinitionGraph, fact: Any, layers: list[Any]) -> list[Any]:
    bindings = [g.binding.facts[fact.fact_id].term_columns]
    bindings.extend(r.exposed_terms for r in g.binding.relations.values() if r.from_fact == fact.fact_id)
    raw_aliases: list[tuple[str, ...]] = []
    for bmap in bindings:
        cols: dict[str, list[str]] = {}
        for term, column in bmap.items():
            cols.setdefault(column, []).append(term)
        raw_aliases.extend(tuple(sorted(group)) for group in cols.values() if len(group) > 1)
    all_aliases = tuple(sorted(raw_aliases))
    terms = {fact.day_term, *fact.grain_terms}
    for layer in layers:
        terms.update(layer.predicate.referenced_terms())
        if layer.applies_to:
            terms.update(layer.applies_to.referenced_terms())
    aliases = [group for group in all_aliases if not terms.isdisjoint(group)]
    terms.update(k for group in aliases for k in group)
    layer_sems = [
        {**r.model_dump(mode="json", exclude={"provenance_ref", "priority"}), "overrides": sorted(r.overrides)}
        for r in layers
    ]
    domain: list[Any] = [
        fact.fact_id,
        fact.day_term,
        sorted(fact.grain_terms),
        g.numeric.wire(),
        {k: g.glossary.terms[k].value_kind for k in terms if k in g.glossary.terms},
        layer_sems,
    ]
    if aliases:
        domain.append(aliases)
    return domain


def _rebuild_expected_schedule(
    g: DefinitionGraph, period: Period, fact_id: str, target_scope: str
) -> CompiledRuleSchedule:
    """Authoritative pure Tier-3 schedule lowering byte-identical to tsm/rules.py:compile_schedule."""
    fact = g.facts[fact_id]
    layers = sorted(
        (r for r in g.rule_layers if r.target_scope == target_scope and _rule_intersects(r.effective, period)),
        key=lambda r: r.layer_id,
    )
    bounds = {period.start, period.end}
    for layer in layers:
        if layer.effective is not None:
            bounds.update((max(period.start, layer.effective.start), min(period.end, layer.effective.end)))
    if len(bounds) > 130:
        raise ValueError(f"事实 {fact_id} 作用域 {target_scope} 的规则时间切片超过 129 个上限。")
    edges = sorted(bounds)
    slices = [
        _rule_slice(Period(start=s, end=e), [r for r in layers if _rule_intersects(r.effective, Period(start=s, end=e))])
        for s, e in pairwise(edges)
    ]
    mode: Literal["single_predicate", "piecewise_slices"] = "single_predicate"
    try:
        lowered = _rule_lower(fact.day_term, slices) if layers else None
    except ValidationError:
        if len(slices) < 2:
            raise ValueError(f"事实 {fact_id} 作用域 {target_scope} 的规则降阶超出谓词预算。") from None
        mode, lowered = "piecewise_slices", None
    proof: list[Any] = [
        "tsm.rules.mdd/1",
        target_scope,
        period.wire(),
        _rule_proof_domain(g, fact, layers),
        [s.wire() for s in slices],
        lowered.wire() if lowered else None,
    ]
    if mode == "piecewise_slices":
        proof.append(mode)
    return CompiledRuleSchedule(
        fact_id=fact_id,
        day_term=fact.day_term,
        target_scope=target_scope,
        period=period.model_copy(),
        slices=slices,
        lowered_mode=mode,
        lowered_predicate=lowered,
        mdd_proof_digest=digest(proof),
    )


def _wm_bound_stamp(
    val_utc: datetime, cal: Calendar, dialect: str, col_type: str, *, upper: bool = False
) -> tuple[str, str]:
    """Mirror tse/assurance.py:_watermark_statement bound parameter normalization exactly."""
    if dialect == "sqlite":
        return ("timestamp", val_utc.replace(tzinfo=None).isoformat(timespec="microseconds") + "000Z")
    family = _sql_storage_family(col_type)
    zone = ZoneInfo(cal.zone)
    if family == "date":
        d_local = val_utc.astimezone(zone).date()
        edge_utc = _calendar_cut_utc(d_local, cal)
        if upper and val_utc < edge_utc:
            d_local -= timedelta(days=1)
        elif not upper and val_utc > edge_utc:
            d_local += timedelta(days=1)
        return ("date", (d_local - timedelta(days=1)).isoformat())
    if not _is_native_instant(dialect, col_type):
        return ("timestamp", val_utc.astimezone(zone).replace(tzinfo=None).isoformat())
    bound = val_utc if dialect == "postgres" else val_utc.replace(tzinfo=None)
    return ("timestamp", bound.isoformat())


def _expected_streaming_reason(
    g: DefinitionGraph,
    dialect: str,
    sorted_fids: list[str],
    branch_plan: dict[str, tuple[list[Any], bool, bool, str, list[str], list[str], str | None, str]],
    p_groups: list[str],
    scope_expr: PredicateExpr | None,
    rebuilt_schedules: dict[str, dict[str, CompiledRuleSchedule]],
    p_inputs: dict[str, Any],
) -> str | None:
    """Mirror tse/pushdown.py:_streaming_reason for engine-metadata consistency."""
    if any(branch_plan[fid][4] for fid in sorted_fids):
        return "local pinned lookups with exact temporal and multiplicity checks"
    if dialect == "sqlite" and (g.numeric.decimal_scale or 0) >= 14:
        return "SQLite decimal scale >= 14 risks scaled integer overflow"
    if any(op.op == "latest" for op in g.operands.values()):
        return "latest requires an exact tie check"
    if dialect != "sqlite" and g.numeric.mode == "bounded_decimal":
        return "driver decimal quantization before predicates"

    def _sched_terms(sched: CompiledRuleSchedule | None) -> set[str]:
        if sched is None:
            return set()
        t_set = {sched.day_term}
        if sched.lowered_predicate is not None:
            t_set.update(sched.lowered_predicate.referenced_terms())
        for sl in sched.slices:
            if sl.effective_predicate is not None:
                t_set.update(sl.effective_predicate.referenced_terms())
        return t_set

    for fid in sorted_fids:
        fact = g.facts[fid]
        fb = g.binding.facts[fid]
        active_edges = branch_plan[fid][0]
        f_in = p_inputs[fid]
        f_types = f_in.get("fact_types") if isinstance(f_in.get("fact_types"), dict) else {}
        l_types = f_in.get("lookup_types") if isinstance(f_in.get("lookup_types"), dict) else {}
        detail_no_groups: set[str] = set()
        if g.evaluation_scope.population is not None:
            detail_no_groups.update(g.evaluation_scope.population.referenced_terms())
        if fact.population is not None:
            detail_no_groups.update(fact.population.referenced_terms())
        if scope_expr is not None:
            detail_no_groups.update(scope_expr.referenced_terms())
        detail_no_groups.update(_sched_terms(rebuilt_schedules[fid].get("population")))
        for op in g.operands.values():
            if op.fact_id != fid:
                continue
            if op.measure_term:
                detail_no_groups.add(op.measure_term)
            if op.where is not None:
                detail_no_groups.update(op.where.referenced_terms())
            detail_no_groups.update(_sched_terms(rebuilt_schedules[fid].get(op.operand_id)))
            if op.op == "latest":
                detail_no_groups.add(fact.day_term)
        all_terms = sorted(detail_no_groups | set(p_groups) | set(fact.grain_terms))
        for term in all_terms:
            kind = g.glossary.terms[term].value_kind
            physical = ""
            if term in fb.term_columns:
                col = fb.term_columns[term]
                declared = fb.physical_types.get(col, "")
                live = f_types.get(col, "")
                live_spec = " ".join(str(live).upper().split())
                if declared:
                    physical = declared
                elif kind == "number" and (_is_text_storage(live_spec) or live_spec == "MONEY"):
                    physical = str(live)
            else:
                for edge in active_edges:
                    if term in edge.exposed_terms:
                        col = edge.exposed_terms[term]
                        declared = edge.physical_types.get(col, "")
                        e_live_map = l_types.get(edge.edge_id) if isinstance(l_types.get(edge.edge_id), dict) else {}
                        live = e_live_map.get(col, "")
                        live_spec = " ".join(str(live).upper().split())
                        if declared:
                            physical = declared
                        elif kind == "number" and (_is_text_storage(live_spec) or live_spec == "MONEY"):
                            physical = str(live)
                        break
            spec = " ".join(physical.upper().split())
            if dialect != "sqlite" and kind == "boolean":
                is_bool_enc = (
                    spec in {"BOOLEAN", "BOOL"}
                    or bool(_INT_TYPE_RE.fullmatch(spec))
                    or (bool(_TEXT_TYPE_RE.fullmatch(spec)) and spec != "UUID" and not spec.startswith("TIME"))
                )
                if term not in fb.term_columns or not is_bool_enc:
                    return "boolean physical encoding requires exact streaming"
            if kind == "number" and term not in fb.term_columns:
                return "joined numeric domain requires exact streaming before predicates"
            if kind == "number" and spec and g.numeric.mode == "strict_exact" and _is_text_storage(spec):
                if dialect != "sqlite" or term in detail_no_groups:
                    return "lossless decimal text"
    return None


def _parse_control_instant_ns(
    raw: Any, cal: Calendar, dialect: str, sql_type: str, field_name: str
) -> tuple[datetime, int]:
    """Match tse/assurance.py:_verify_watermark losslessly (including 9-digit SQLite TG_CLOSURE keys)."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{field_name} 必须为非空字符串。")
    s = raw.strip()
    if s.endswith("-00:00"):
        raise ValueError(f"{field_name} 不接受非规范偏移 -00:00。")
    family = _sql_storage_family(sql_type)
    if dialect != "sqlite" and family == "date":
        if not _ISO_DATE_RE.fullmatch(s):
            raise ValueError(f"{field_name} 日期水位必须为 ISO 日期。")
        try:
            next_day = date.fromisoformat(s) + timedelta(days=1)
        except (ValueError, OverflowError) as exc:
            raise ValueError(f"{field_name} 日期水位超出可核对范围。") from exc
        return _calendar_cut_utc(next_day, cal), 0
    if dialect == "sqlite":
        if _ISO_DATE_RE.fullmatch(s):
            try:
                next_day = date.fromisoformat(s) + timedelta(days=1)
            except (ValueError, OverflowError) as exc:
                raise ValueError(f"{field_name} 日期水位超出可核对范围。") from exc
            return _calendar_cut_utc(next_day, cal), 0
        m = _SQLITE_RECEIPT_TZ_RE.fullmatch(s)
        if not m:
            raise ValueError(f"{field_name} 不是合法的 SQLite 带偏移水位时间戳。")
        frac = m.group(1) or ""
        nanos = int(frac.ljust(9, "0")[6:]) if frac else 0
        trimmed = re.sub(r"(\.[0-9]{6})[0-9]{1,3}", r"\1", s)
        return _parse_strict_tz_datetime(trimmed, field_name).astimezone(UTC), nanos
    # Non-SQLite timestamp/datetime
    native_abs = _is_native_instant(dialect, sql_type)
    if dialect == "postgres" and native_abs:
        if not _STRICT_TZ_ISO_RE.fullmatch(s):
            raise ValueError(f"{field_name} PostgreSQL TIMESTAMPTZ 水位必须携带显式时区偏移。")
        return _parse_strict_tz_datetime(s, field_name).astimezone(UTC), 0
    if _STRICT_TZ_ISO_RE.fullmatch(s):
        return _parse_strict_tz_datetime(s, field_name).astimezone(UTC), 0
    if _NAIVE_ISO_RE.fullmatch(s):
        try:
            naive = datetime.fromisoformat(s)
        except ValueError as exc:
            raise ValueError(f"{field_name} 不是合法的原生时间戳。") from exc
        if native_abs:
            # MySQL TIMESTAMP returns UTC naive string from verified UTC session
            return naive.replace(tzinfo=UTC), 0
        # PostgreSQL TIMESTAMP WITHOUT TIME ZONE & MySQL DATETIME are business-calendar wall times
        return _localize_wall_utc(naive, cal, field_name), 0
    raise ValueError(f"{field_name} 不是受支持的水位时间格式。")


def _metric_dag_digest(
    parent_release: ReleaseWrapperV2,
    resolved_releases: dict[str, ReleaseWrapperV2],
    topological_releases: list[str],
) -> str:
    return digest([
        [parent_release.release_id, parent_release.fingerprint, digest(parent_release.definition.wire())],
        *[
            [rid, resolved_releases[rid].fingerprint, digest(resolved_releases[rid].definition.wire())]
            for rid in topological_releases
        ],
    ])


def _unit_map(unit: str) -> dict[str, int]:
    cleaned = unit.strip()
    return {cleaned: 1} if cleaned else {}


def _combine_unit_maps(op: str, maps: list[dict[str, int]]) -> dict[str, int]:
    if op == "multiply":
        out: dict[str, int] = {}
        for m in maps:
            for k, v in m.items():
                out[k] = out.get(k, 0) + v
        return {k: v for k, v in out.items() if v}
    if op == "divide":
        out = dict(maps[0])
        for k, v in maps[1].items():
            out[k] = out.get(k, 0) - v
        return {k: v for k, v in out.items() if v}
    return dict(maps[0]) if maps else {}


def _expected_release_source_map(rel: ReleaseWrapperV2) -> dict[str, str | None]:
    """Mirror tse/planning.py:v2_source_requirements exactly (facts, relations, rosters, batch controls or workflow)."""
    g = rel.definition
    if g.scalar_only:
        if g.binding.workflow is not None:
            return {f"workflow:{g.binding.workflow.workflow_id}": g.binding.workflow.manifest_digest}
        return {}
    pins: dict[str, str | None] = {}
    bindings = [g.binding.facts[fid] for fid in sorted(g.facts)]
    sources: list[tuple[str, str | None]] = [(ref.source_id, ref.snapshot_id) for ref in [*bindings, *g.assurance.effective_rosters()]]
    sources.extend((ctrl.source_id, None) for ctrl in g.assurance.batch_controls)
    sources.extend((edge.to_source_id, edge.snapshot_id) for _, edge in sorted(g.binding.relations.items()))
    for sid, fixed in sources:
        if fixed and pins.get(sid) and pins[sid] != fixed:
            raise ValueError(f"发布 {rel.release_id} 同一来源 {sid} 混用了不同固定快照。")
        pins[sid] = fixed or pins.get(sid)
    return pins


def _safe_number(raw: Any, label: str) -> Fraction:
    try:
        val = number(raw)
        exact(val)
        return val
    except (Refusal, TypeError, ValueError) as exc:
        msg = exc.message if isinstance(exc, Refusal) else str(exc)
        raise ValueError(f"{label} 不是合法精确有理数：{msg}") from None


class MetricDependencyPin(Contract):
    """Sealed runtime coordinate & watermark proof keyed by unique transitive `release_id`."""

    release_id: Member
    object_id: Key
    version: StrictInt = Field(ge=1)
    release_fingerprint: str = Field(min_length=16, max_length=128)
    graph_fingerprint: str = Field(min_length=16, max_length=128)
    referenced_nodes: list[str] = Field(min_length=1, max_length=_MAX_DAG_EDGES)
    unit: str = Field(default="", max_length=40)
    achieved_level: AssuranceLevel
    source_pins: dict[str, str] = Field(min_length=1, max_length=128)
    latest_closed_watermark: datetime | None = None
    parent_total: str

    @field_validator("latest_closed_watermark", mode="before")
    @classmethod
    def _validate_wm(cls, v: Any) -> datetime | None:
        return None if v is None else _parse_strict_tz_datetime(v, "latest_closed_watermark")

    @model_validator(mode="after")
    def validate_pin(self) -> Self:
        if len(set(self.referenced_nodes)) != len(self.referenced_nodes):
            raise ValueError(f"依赖发布 {self.release_id} 的 referenced_nodes 不得重复。")
        for ref in self.referenced_nodes:
            if ":" not in ref or not all(part.strip() for part in ref.split(":", 1)):
                raise ValueError(f"referenced_nodes 条目 {ref!r} 须使用限定格式 '<owner_release_id>:<node_id>'。")
        for sid, pin in self.source_pins.items():
            if not sid.strip() or not pin.strip():
                raise ValueError(f"依赖发布 {self.release_id} 包含空 source_pins 键或值。")
        _safe_number(self.parent_total, f"依赖发布 {self.release_id} 的 parent_total")
        return self


class CommonWatermarkClosure(Contract):
    """Cross-source settlement & assurance floor across all unique pinned `metric_ref` releases."""

    parent_release_id: Member
    parent_fingerprint: str = Field(min_length=16, max_length=128)
    period: Period
    as_of: datetime | None = None
    calendar: Calendar = Field(default_factory=Calendar)
    dependencies: list[MetricDependencyPin] = Field(min_length=1, max_length=_MAX_METRIC_RELEASES)
    common_watermark: datetime | None = None
    minimum_achieved_level: AssuranceLevel
    incomplete_watermarks: list[Member] = Field(default_factory=list, max_length=_MAX_METRIC_RELEASES)

    @field_validator("as_of", "common_watermark", mode="before")
    @classmethod
    def _validate_dt(cls, v: Any, info: Any) -> datetime | None:
        return None if v is None else _parse_strict_tz_datetime(v, info.field_name)

    @model_validator(mode="after")
    def validate_closure(self) -> Self:
        boundary_utc = _calendar_cut_utc(self.period.end, self.calendar)
        as_of_utc = self.as_of.astimezone(UTC) if self.as_of is not None else None
        seen_rids: set[str] = set()
        for dep in self.dependencies:
            if dep.release_id in seen_rids:
                raise ValueError(f"CommonWatermarkClosure 中存在重复依赖发布 {dep.release_id}。")
            seen_rids.add(dep.release_id)
            if dep.latest_closed_watermark is not None:
                wm_utc = dep.latest_closed_watermark.astimezone(UTC)
                if wm_utc < boundary_utc:
                    raise ValueError(
                        f"依赖发布 {dep.release_id} 的闭合水位 {dep.latest_closed_watermark.isoformat()} "
                        f"早于期间截止边界 {boundary_utc.isoformat()}，不能声称该期间已闭合。"
                    )
                if as_of_utc is not None and wm_utc > as_of_utc:
                    raise ValueError(
                        f"依赖发布 {dep.release_id} 的闭合水位晚于知识截止时点 as_of（{as_of_utc.isoformat()}）。"
                    )
        min_rank = min(_ASSURANCE_RANK[d.achieved_level] for d in self.dependencies)
        if _ASSURANCE_RANK[self.minimum_achieved_level] != min_rank:
            raise ValueError("minimum_achieved_level 必须严格等于所有依赖发布实际完整度的最小值。")
        missing_wm = sorted(d.release_id for d in self.dependencies if d.latest_closed_watermark is None)
        if (
            len(set(self.incomplete_watermarks)) != len(self.incomplete_watermarks)
            or sorted(self.incomplete_watermarks) != missing_wm
        ):
            raise ValueError("incomplete_watermarks 必须无重复且严格匹配缺少闭合水位的依赖发布集合。")
        if missing_wm:
            if self.common_watermark is not None:
                raise ValueError("存在缺少闭合水位的依赖发布时，common_watermark 必须为 None。")
        else:
            earliest = min(
                d.latest_closed_watermark.astimezone(UTC)
                for d in self.dependencies
                if d.latest_closed_watermark is not None
            )
            if self.common_watermark is None or self.common_watermark.astimezone(UTC) != earliest:
                raise ValueError("common_watermark 必须严格等于全部依赖发布闭合水位的最早 UTC 时点。")
        return self


class LinkedPlayerGroup(Contract):
    """Coupled C07 formula players replaced atomically so Shapley never visits illegal mixed states."""

    group_id: Key
    member_nodes: list[Key] = Field(min_length=1, max_length=16)
    shared_primitives: list[str] = Field(default_factory=list, max_length=32)
    reason: str = Field(min_length=1, max_length=300)

    @model_validator(mode="after")
    def unique_members(self) -> Self:
        if len(set(self.member_nodes)) != len(self.member_nodes):
            raise ValueError(f"联动替换组 {self.group_id} 的 member_nodes 不得重复。")
        if len(set(self.shared_primitives)) != len(self.shared_primitives):
            raise ValueError(f"联动替换组 {self.group_id} 的 shared_primitives 不得重复。")
        return self


class MetricDagBundle(Contract):
    """Verified acyclic closure of a composite metric release and all transitive `metric_ref` pins."""

    parent_release: ReleaseWrapperV2
    resolved_releases: dict[Member, ReleaseWrapperV2] = Field(default_factory=dict, max_length=_MAX_METRIC_RELEASES)
    topological_releases: list[Member] = Field(default_factory=list, max_length=_MAX_METRIC_RELEASES)
    release_manifests: dict[Member, Json] = Field(default_factory=dict, max_length=_MAX_METRIC_RELEASES + 1)
    linked_player_groups: list[LinkedPlayerGroup] = Field(default_factory=list, max_length=32)
    dependency_digest: str = Field(min_length=16, max_length=128)

    def resolved_units(self) -> dict[str, str]:
        """Return resolved canonical unit label per release_id."""
        all_releases: dict[str, ReleaseWrapperV2] = {
            self.parent_release.release_id: self.parent_release,
            **self.resolved_releases,
        }
        unit_labels: dict[str, str] = {}
        for rid in [*self.topological_releases, self.parent_release.release_id]:
            g = all_releases[rid].definition
            if g.scalar_only:
                unit_labels[rid] = g.unit
                continue
            node_labels: dict[str, str] = {}
            for nid in g.topological_order():
                if nid in g.operands:
                    op = g.operands[nid]
                    src_u = g.glossary.terms[op.measure_term].unit if op.measure_term and op.op not in ("count", "distinct") else ""
                    node_labels[nid] = op.unit or src_u
                else:
                    fn = g.formulas[nid]
                    if fn.op == "metric_ref" and fn.metric_ref is not None:
                        node_labels[nid] = fn.unit or unit_labels[fn.metric_ref.release_id]
                    elif fn.op in ("add", "subtract"):
                        in_lbls = {node_labels[c] for c in fn.inputs if node_labels[c]}
                        node_labels[nid] = fn.unit or next(iter(in_lbls), "")
                    else:
                        node_labels[nid] = fn.unit
            unit_labels[rid] = g.unit or node_labels[g.output]
        return unit_labels

    @model_validator(mode="after")
    def validate_dag(self) -> Self:
        parent_def = self.parent_release.definition
        parent_rid = self.parent_release.release_id
        parent_space = self.parent_release.space_id
        if parent_def.space_id != parent_space:
            raise ValueError("父发布的 space_id 与定义图的 space_id 不一致。")
        if parent_rid in self.resolved_releases:
            raise ValueError("resolved_releases 不得包含父发布自身，防止自环。")
        if len(set(self.topological_releases)) != len(self.topological_releases):
            raise ValueError("topological_releases 不得包含重复 release_id。")
        if set(self.topological_releases) != set(self.resolved_releases):
            raise ValueError("topological_releases 必须与 resolved_releases 键集严格一致。")

        all_releases: dict[str, ReleaseWrapperV2] = {parent_rid: self.parent_release, **self.resolved_releases}
        unknown_manifests = sorted(set(self.release_manifests) - set(all_releases))
        if unknown_manifests:
            raise ValueError(f"release_manifests 包含未引用的发布清单：{unknown_manifests}。")

        seen_objects: dict[str, str] = {}
        for rid, rel in all_releases.items():
            if rid != rel.release_id:
                raise ValueError(f"发布键 {rid} 与 release_id {rel.release_id} 不一致。")
            if rel.space_id != parent_space or rel.definition.space_id != parent_space:
                raise ValueError(f"发布 {rid} 的工作空间与父发布 {parent_space} 不一致，禁止跨空间引用。")
            if rel.definition.binding.calendar != parent_def.binding.calendar:
                raise ValueError(f"发布 {rid} 的业务日历与父发布不一致。")
            oid = rel.definition.object_id
            if oid in seen_objects:
                raise ValueError(
                    f"同一业务对象 {oid} 不得在同一依赖图中同时以多个修订出现（{seen_objects[oid]} 与 {rid}）。"
                )
            seen_objects[oid] = rid

            def_wire = rel.definition.wire()
            def_digest = digest(def_wire)
            if rid in self.release_manifests:
                manifest = self.release_manifests[rid]
                if not isinstance(manifest, dict) or digest(manifest) != rel.fingerprint:
                    raise ValueError(f"发布 {rid} 的清单摘要与 release.fingerprint 不匹配。")
                if "definition" not in manifest or digest(manifest["definition"]) != def_digest:
                    raise ValueError(f"发布 {rid} 的定义图规范摘要与已签发清单中的 definition 不一致。")
                m_rid = manifest.get("release_id")
                m_ver = manifest.get("version")
                if m_rid is not None and (type(m_rid) is not str or m_rid != rid):
                    raise ValueError(f"发布 {rid} 的清单 release_id 不一致。")
                if m_ver is not None and (type(m_ver) is not int or m_ver != rel.version):
                    raise ValueError(f"发布 {rid} 的清单 version 不一致。")
            elif rel.fingerprint != def_digest:
                raise ValueError(
                    f"发布 {rid} 缺少受信任清单证明且 fingerprint 不等于 definition 规范摘要，禁止替换定义图。"
                )

        pos = {rid: idx for idx, rid in enumerate(self.topological_releases)}
        depths: dict[str, int] = {}
        unit_maps: dict[str, dict[str, int]] = {}
        unit_labels: dict[str, str] = {}
        direct_edges: dict[str, list[tuple[str, str]]] = {}
        reachable: set[str] = set()

        for rid in [*self.topological_releases, parent_rid]:
            is_parent = rid == parent_rid
            rel = all_releases[rid]
            g = rel.definition
            direct_edges[rid] = []
            if g.scalar_only:
                depths[rid] = 0
                unit_labels[rid] = g.unit
                unit_maps[rid] = _unit_map(g.unit)
                continue

            node_maps: dict[str, dict[str, int]] = {}
            node_labels: dict[str, str] = {}
            max_child_depth = -1

            for nid in g.topological_order():
                if nid in g.operands:
                    op = g.operands[nid]
                    src_u = g.glossary.terms[op.measure_term].unit if op.measure_term and op.op not in ("count", "distinct") else ""
                    if op.unit and src_u and op.unit != src_u:
                        raise ValueError(
                            f"发布 {rid} 的操作数 {nid} 声明单位 {op.unit} 与计量词条单位 {src_u} 冲突，禁止改写单位。"
                        )
                    lbl = op.unit or src_u
                    node_labels[nid] = lbl
                    node_maps[nid] = _unit_map(lbl)
                    continue
                fnode = g.formulas[nid]
                if fnode.op == "constant":
                    node_labels[nid] = fnode.unit
                    node_maps[nid] = _unit_map(fnode.unit)
                elif fnode.op == "metric_ref":
                    ref = fnode.metric_ref
                    assert ref is not None
                    child = self.resolved_releases.get(ref.release_id)
                    if child is None:
                        raise ValueError(f"发布 {rid} 的节点 {nid} 引用了未解析发布 {ref.release_id}。")
                    if (
                        child.definition.object_id != ref.object_id
                        or child.version != ref.version
                        or child.fingerprint != ref.fingerprint
                    ):
                        raise ValueError(f"发布 {rid} 的节点 {nid} 与固定子发布 {ref.release_id} 身份/版本/指纹不匹配。")
                    if not is_parent and pos[ref.release_id] >= pos[rid]:
                        raise ValueError(f"topological_releases 顺序无效：{ref.release_id} 必须位于 {rid} 之前。")
                    if g.lifecycle == "published":
                        if child.definition.lifecycle != "published":
                            raise ValueError(f"已发布指标 {rid} 禁止引用草稿状态子发布 {ref.release_id}。")
                        if (
                            _ASSURANCE_RANK[child.definition.assurance.minimum_publish_level]
                            < _ASSURANCE_RANK[g.assurance.minimum_publish_level]
                        ):
                            raise ValueError(
                                f"已发布指标 {rid} 要求最低 {g.assurance.minimum_publish_level}，"
                                f"子发布 {ref.release_id} 仅为 {child.definition.assurance.minimum_publish_level}。"
                            )
                    direct_edges[rid].append((nid, ref.release_id))
                    max_child_depth = max(max_child_depth, depths[ref.release_id])
                    child_lbl = unit_labels[ref.release_id]
                    child_map = unit_maps[ref.release_id]
                    if fnode.unit and child_lbl and fnode.unit != child_lbl:
                        raise ValueError(f"节点 {nid} 声明单位 {fnode.unit} 与子发布 {ref.release_id} 单位 {child_lbl} 不一致。")
                    if fnode.unit and child_map and len(child_map) == 1 and next(iter(child_map.values())) == 1:
                        only_u = next(iter(child_map))
                        if fnode.unit != only_u:
                            raise ValueError(f"节点 {nid} 声明单位 {fnode.unit} 与子发布量纲 {only_u} 冲突。")
                    node_labels[nid] = fnode.unit or child_lbl
                    node_maps[nid] = dict(child_map) if child_map else _unit_map(fnode.unit)
                elif fnode.op in ("add", "subtract"):
                    in_maps = [node_maps[c] for c in fnode.inputs]
                    first_map = in_maps[0]
                    if any(m != first_map for m in in_maps[1:]):
                        raise ValueError(f"跨指标公式节点 {nid} 禁止直接加减不同单位量纲（{in_maps}）。")
                    in_lbls = {node_labels[c] for c in fnode.inputs if node_labels[c]}
                    if len(in_lbls) > 1:
                        raise ValueError(f"跨指标公式节点 {nid} 禁止直接加减不同单位（{sorted(in_lbls)}）。")
                    inferred_lbl = next(iter(in_lbls), "")
                    if fnode.unit and inferred_lbl and fnode.unit != inferred_lbl:
                        raise ValueError(f"公式节点 {nid} 单位 {fnode.unit} 与推导单位 {inferred_lbl} 不一致。")
                    if fnode.unit and first_map and len(first_map) == 1 and next(iter(first_map.values())) == 1:
                        if fnode.unit != next(iter(first_map)):
                            raise ValueError(f"公式节点 {nid} 声明单位 {fnode.unit} 与输入量纲 {first_map} 冲突。")
                    node_labels[nid] = fnode.unit or inferred_lbl
                    node_maps[nid] = dict(first_map) if first_map else _unit_map(fnode.unit)
                else:
                    combined = _combine_unit_maps(fnode.op, [node_maps[c] for c in fnode.inputs])
                    if fnode.unit and combined and len(combined) == 1 and next(iter(combined.values())) == 1:
                        only_u = next(iter(combined))
                        if fnode.unit != only_u:
                            raise ValueError(
                                f"公式节点 {nid} 推导量纲为 {only_u}，禁止用显式单位 {fnode.unit} 改写量纲。"
                            )
                    node_labels[nid] = fnode.unit
                    node_maps[nid] = combined if combined else _unit_map(fnode.unit)

            depths[rid] = max_child_depth + 1 if max_child_depth >= 0 else 0
            if depths[rid] > _MAX_METRIC_DAG_DEPTH:
                raise ValueError(f"跨指标依赖图深度（{depths[rid]}）超过上限（{_MAX_METRIC_DAG_DEPTH}）。")
            derived_lbl = node_labels[g.output]
            derived_map = node_maps[g.output]
            if g.unit and derived_lbl and g.unit != derived_lbl:
                raise ValueError(f"发布 {rid} 的输出单位 {g.unit} 与跨指标推导单位 {derived_lbl} 不一致。")
            if g.unit and derived_map and len(derived_map) == 1 and next(iter(derived_map.values())) == 1:
                if g.unit != next(iter(derived_map)):
                    raise ValueError(f"发布 {rid} 的输出单位 {g.unit} 与推导量纲 {derived_map} 冲突。")
            unit_labels[rid] = g.unit or derived_lbl
            unit_maps[rid] = derived_map if derived_map else _unit_map(g.unit)

        stack = [child_rid for _, child_rid in direct_edges[parent_rid]]
        while stack:
            cur = stack.pop()
            if cur in reachable:
                continue
            reachable.add(cur)
            stack.extend(child_rid for _, child_rid in direct_edges[cur])
        if reachable != set(self.resolved_releases):
            extra = sorted(set(self.resolved_releases) - reachable)
            raise ValueError(f"resolved_releases 包含未被引用的游离发布：{extra}。")

        valid_parent_nodes = set(parent_def.operands) | set(parent_def.formulas)
        valid_primitives = (
            set(parent_def.operands)
            | {nid for nid, fn in parent_def.formulas.items() if fn.op == "metric_ref"}
            | set(self.resolved_releases)
            | {f"{rid}:{oid}" for rid, rel in self.resolved_releases.items() for oid in rel.definition.operands}
        )
        seen_gids: set[str] = set()
        seen_members: set[str] = set()
        for grp in self.linked_player_groups:
            if grp.group_id in seen_gids:
                raise ValueError(f"存在重复的联动替换组标识 {grp.group_id}。")
            seen_gids.add(grp.group_id)
            unknown_nodes = sorted(set(grp.member_nodes) - valid_parent_nodes)
            if unknown_nodes:
                raise ValueError(f"联动替换组 {grp.group_id} 包含父图中不存在的节点：{unknown_nodes}。")
            unknown_prims = sorted(set(grp.shared_primitives) - valid_primitives)
            if unknown_prims:
                raise ValueError(f"联动替换组 {grp.group_id} 包含不存在的共享原语：{unknown_prims}。")
            overlap = seen_members & set(grp.member_nodes)
            if overlap:
                raise ValueError(f"联动替换组存在重叠节点：{sorted(overlap)}。")
            seen_members.update(grp.member_nodes)

        expected_digest = _metric_dag_digest(self.parent_release, self.resolved_releases, self.topological_releases)
        if self.dependency_digest != expected_digest:
            raise ValueError("MetricDagBundle 的 dependency_digest 与父及解析子发布集合不一致。")
        return self


class CompositeExecutionResultV3(Contract):
    """Sealed multi-metric composite execution cryptographically reconciled bottom-up against its DAG."""

    dag: MetricDagBundle
    parent_result: ExecutionResultV2
    child_results: dict[Member, ExecutionResultV2] = Field(min_length=1, max_length=_MAX_METRIC_RELEASES)
    watermark_closure: CommonWatermarkClosure
    reused_child_aliases: dict[str, Member] = Field(default_factory=dict, max_length=_MAX_DAG_EDGES)

    @model_validator(mode="after")
    def validate_composite_result(self) -> Self:
        parent_rel = self.dag.parent_release
        parent_def = parent_rel.definition
        closure = self.watermark_closure
        if closure.parent_release_id != parent_rel.release_id or closure.parent_fingerprint != parent_rel.fingerprint:
            raise ValueError("watermark_closure 的父发布坐标与 MetricDagBundle 不一致。")
        if closure.calendar != parent_def.binding.calendar:
            raise ValueError("watermark_closure 的业务日历与父发布不一致。")

        expected_rids = set(self.dag.topological_releases)
        dep_by_rid = {d.release_id: d for d in closure.dependencies}
        if set(dep_by_rid) != expected_rids or set(self.child_results) != expected_rids:
            raise ValueError("watermark_closure、child_results 与 MetricDagBundle 的依赖子发布集合必须完全一致。")

        if self.parent_result.parent_total is None:
            raise ValueError("复合指标 parent_result 必须提供已证 parent_total。")
        parent_total_val = _safe_number(self.parent_result.parent_total, "复合指标 parent_total")

        parent_rank = _ASSURANCE_RANK[self.parent_result.assurance.achieved_level]
        closure_rank = _ASSURANCE_RANK[closure.minimum_achieved_level]
        if parent_rank > closure_rank:
            raise ValueError("复合指标的完整度等级不得高于任一依赖子指标的实际完整度。")

        pmat = self.parent_result.replay_material
        p_actor = pmat.get("actor_domain")
        p_groups = pmat.get("groups")
        p_pins = pmat.get("source_pins")
        p_side = pmat.get("side", "target")
        p_purpose = pmat.get("purpose")
        p_scope_digest = digest(pmat.get("scope_filters"))
        if not isinstance(p_actor, str) or not p_actor.strip():
            raise ValueError("复合指标 parent_result.replay_material 缺少有效 actor_domain。")
        if not isinstance(p_groups, list) or any(type(g) is not str or not g.strip() for g in p_groups) or len(set(p_groups)) != len(p_groups):
            raise ValueError("复合指标 parent_result.replay_material 缺少有效的无重复字符串列表 groups。")
        if not isinstance(p_pins, dict) or not p_pins:
            raise ValueError("复合指标 parent_result.replay_material 缺少有效 source_pins。")
        if type(p_side) is not str or p_side not in _VALID_SIDES:
            raise ValueError("复合指标 parent_result.replay_material 缺少有效 side。")
        if type(p_purpose) is not str or p_purpose not in _VALID_PURPOSES:
            raise ValueError("复合指标 parent_result.replay_material 缺少有效 purpose。")
        if pmat.get("period") != closure.period.wire():
            raise ValueError("复合指标 parent_result 的期间与 watermark_closure 不一致。")
        if pmat.get("release_id") != parent_rel.release_id or pmat.get("release_fingerprint") != parent_rel.fingerprint:
            raise ValueError("复合指标 parent_result 的发布身份与 MetricDagBundle 不一致。")
        if pmat.get("graph_fingerprint") != digest(parent_def.wire()):
            raise ValueError("复合指标 parent_result 的 graph_fingerprint 与父定义图不一致。")
        p_as_of = None if pmat.get("as_of") is None else _parse_strict_tz_datetime(pmat.get("as_of"), "parent.as_of")
        if (p_as_of is None) != (closure.as_of is None) or (
            p_as_of is not None and closure.as_of is not None and p_as_of.astimezone(UTC) != closure.as_of.astimezone(UTC)
        ):
            raise ValueError("复合指标 parent_result 的 as_of 与 watermark_closure 不一致。")

        edges_by_target: dict[str, set[str]] = {rid: set() for rid in expected_rids}
        direct_children: dict[str, set[str]] = {rid: set() for rid in [parent_rel.release_id, *expected_rids]}
        for owner_rid, owner_rel in [(parent_rel.release_id, parent_rel), *self.dag.resolved_releases.items()]:
            if owner_rel.definition.scalar_only:
                continue
            for nid, fn in owner_rel.definition.formulas.items():
                if fn.op == "metric_ref" and fn.metric_ref is not None:
                    target_rid = fn.metric_ref.release_id
                    edges_by_target[target_rid].add(f"{owner_rid}:{nid}")
                    direct_children[owner_rid].add(target_rid)

        expected_aliases = {
            ref: rid for rid, refs in edges_by_target.items() for ref in sorted(refs)[1:]
        }
        if self.reused_child_aliases != expected_aliases:
            raise ValueError(
                "reused_child_aliases 必须精确等于每个被多次引用子发布除首个规范引用外的全部复用别名集合。"
            )

        resolved_units = self.dag.resolved_units()
        boundary_utc = _calendar_cut_utc(closure.period.end, closure.calendar)
        as_of_utc = closure.as_of.astimezone(UTC) if closure.as_of is not None else None
        verified_totals: dict[str, Fraction] = {}
        verified_pins: dict[str, dict[str, str]] = {}
        verified_watermarks: dict[str, datetime | None] = {}

        for rid in [*self.dag.topological_releases, parent_rel.release_id]:
            is_parent = rid == parent_rel.release_id
            rel = parent_rel if is_parent else self.dag.resolved_releases[rid]
            g = rel.definition
            res = self.parent_result if is_parent else self.child_results[rid]
            mat = res.replay_material
            g_fp = digest(g.wire())

            if p_purpose not in g.binding.uses:
                raise ValueError(f"发布 {rid} 未授权用途 {p_purpose}。")
            if g.lifecycle != "published" and p_purpose != "explore":
                raise ValueError(f"草稿发布 {rid} 仅允许 explore 用途，禁止用于 {p_purpose}。")
            achieved_rank = _ASSURANCE_RANK[res.assurance.achieved_level]
            requested_rank = _ASSURANCE_RANK[res.assurance.requested_level]
            if achieved_rank < requested_rank:
                raise ValueError(
                    f"发布 {rid} 实际完整度 {res.assurance.achieved_level} 低于请求门槛 {res.assurance.requested_level}。"
                )
            if g.lifecycle == "published":
                floor_rank = _ASSURANCE_RANK[g.assurance.minimum_publish_level]
                if requested_rank < floor_rank or achieved_rank < floor_rank:
                    raise ValueError(
                        f"已发布指标 {rid} 要求最低 {g.assurance.minimum_publish_level}，"
                        f"不得以请求 {res.assurance.requested_level}/实际 {res.assurance.achieved_level} 出具。"
                    )
            if res.parent_total is None:
                raise ValueError(f"发布 {rid} 缺少已证 parent_total。")
            res_total = _safe_number(res.parent_total, f"发布 {rid} 的 parent_total")
            if mat.get("release_id") != rid or mat.get("release_fingerprint") != rel.fingerprint or mat.get("graph_fingerprint") != g_fp:
                raise ValueError(f"发布 {rid} 的 replay_material 发布身份或图摘要与 MetricDagBundle 不一致。")
            if mat.get("period") != closure.period.wire():
                raise ValueError(f"发布 {rid} 的期间与 watermark_closure 不一致。")
            if mat.get("actor_domain") != p_actor or mat.get("groups") != p_groups:
                raise ValueError(f"发布 {rid} 的 actor_domain 或 groups 与父结果不一致。")
            r_side = mat.get("side", "target")
            r_purpose = mat.get("purpose")
            if type(r_side) is not str or r_side != p_side or type(r_purpose) is not str or r_purpose != p_purpose:
                raise ValueError(f"发布 {rid} 的 side 或 purpose 与父结果不一致。")
            if digest(mat.get("scope_filters")) != p_scope_digest:
                raise ValueError(f"发布 {rid} 的 scope_filters 与父结果不一致。")
            c_as_of = None if mat.get("as_of") is None else _parse_strict_tz_datetime(mat.get("as_of"), f"{rid}.as_of")
            if (c_as_of is None) != (closure.as_of is None) or (
                c_as_of is not None and closure.as_of is not None and c_as_of.astimezone(UTC) != closure.as_of.astimezone(UTC)
            ):
                raise ValueError(f"发布 {rid} 的 as_of 与 watermark_closure 不一致。")

            # Exact source pin map matching tse/planning.py:v2_source_requirements + child union!
            pins = mat.get("source_pins")
            if not isinstance(pins, dict) or not pins:
                raise ValueError(f"发布 {rid} 缺少有效 source_pins。")
            if any(type(k) is not str or not k.strip() or type(v) is not str or not v.strip() for k, v in pins.items()):
                raise ValueError(f"发布 {rid} 的 source_pins 包含非法或空字符串键/值。")
            expected_pins: dict[str, str | None] = _expected_release_source_map(rel)
            for child_rid in sorted(direct_children[rid]):
                for sid, cpin in verified_pins[child_rid].items():
                    if sid in expected_pins and expected_pins[sid] is not None and expected_pins[sid] != cpin:
                        raise ValueError(f"发布 {rid} 与子发布 {child_rid} 在来源 {sid} 上固定快照冲突。")
                    expected_pins[sid] = cpin
                if achieved_rank > _ASSURANCE_RANK[self.child_results[child_rid].assurance.achieved_level]:
                    raise ValueError(f"发布 {rid} 的实际完整度不得高于直接子发布 {child_rid}。")
            if set(pins) != set(expected_pins):
                raise ValueError(
                    f"发布 {rid} 的 source_pins 来源集合与必需本地及子发布来源集合不完全一致"
                    f"（期望 {sorted(expected_pins)}，实际 {sorted(pins)}）。"
                )
            for sid, fixed_pin in expected_pins.items():
                if fixed_pin is not None and pins[sid] != fixed_pin:
                    raise ValueError(f"发布 {rid} 的来源 {sid} 快照凭据与固定快照 {fixed_pin} 不一致。")
            verified_pins[rid] = dict(pins)

            # Mandatory per-fact assurance, exact fact_proofs keys/pins & cryptographic seal verification!
            if g.facts:
                rosters_by_fact = {r.fact_id: r for r in g.assurance.effective_rosters()}
                ctrls_by_fact: dict[str, list[Any]] = {fid: [] for fid in g.facts}
                for ctrl in g.assurance.batch_controls:
                    ctrls_by_fact[ctrl.fact_id].append(ctrl)
                if res.assurance.achieved_level == "L3":
                    missing_rosters = sorted(set(g.facts) - set(rosters_by_fact))
                    if missing_rosters:
                        raise ValueError(f"发布 {rid} 声称 L3 但事实 {missing_rosters} 缺少独立应报清单绑定。")
                elif res.assurance.achieved_level == "L2":
                    uncovered = sorted(
                        fid for fid in g.facts if fid not in rosters_by_fact and not ctrls_by_fact[fid]
                    )
                    if uncovered:
                        raise ValueError(f"发布 {rid} 声称 L2 但事实 {uncovered} 缺少批次控制或清单绑定。")
                if not res.assurance.fact_proofs:
                    raise ValueError(f"发布 {rid} 的事实型执行结果必须保留完整的逐事实 fact_proofs（含 L1）。")
                # Unconditionally verify full TSE proof_digest seal & replay receipts for ALL fact-backed releases (L1/L2/L3)!
                if "proof_digest" not in mat or type(mat["proof_digest"]) is not str or not _SHA256_HEX_RE.fullmatch(mat["proof_digest"]):
                    raise ValueError(f"发布 {rid} 缺少有效的规范 proof_digest 封缄摘要。")
                replay_body = {k: v for k, v in mat.items() if k != "proof_digest"}
                expected_seal = digest([res.plan_id, replay_body, res.assurance.wire()])
                if mat["proof_digest"] != expected_seal:
                    raise ValueError(f"发布 {rid} 的 proof_digest 封缄校验失败，回执元数据已被篡改。")
                if set(res.assurance.fact_proofs) != set(g.facts):
                    raise ValueError(f"发布 {rid} 的 fact_proofs 键集必须覆盖全部事实。")
                if "fact_proofs" in mat and digest(mat["fact_proofs"]) != digest(res.assurance.wire()["fact_proofs"]):
                    raise ValueError(f"发布 {rid} 的 replay_material.fact_proofs 与 assurance.fact_proofs 不一致。")
                if mat.get("partition_digest") != digest(res.full_partitions):
                    raise ValueError(f"发布 {rid} 的 partition_digest 与 full_partitions 不一致。")
                jm = mat.get("join_proofs")
                if not isinstance(jm, dict) or set(jm) != set(g.facts):
                    raise ValueError(f"发布 {rid} 的 replay_material 缺少覆盖全部事实的 join_proofs 镜像。")
                parent_sup_map = mat.get("parent_support")
                raw_cnt_map = mat.get("raw_counts")
                if (
                    not isinstance(parent_sup_map, dict)
                    or set(parent_sup_map) != set(g.facts)
                    or not isinstance(raw_cnt_map, dict)
                    or set(raw_cnt_map) != set(g.facts)
                ):
                    raise ValueError(f"发布 {rid} 的 replay_material 缺少覆盖全部事实的 parent_support 或 raw_counts。")
                if res.assurance.achieved_level != "L1":
                    expected_outer = digest({fid: p.control_digest for fid, p in res.assurance.fact_proofs.items()})
                    if res.assurance.control_digest != expected_outer:
                        raise ValueError(f"发布 {rid} 的外层 control_digest 封缄与逐事实 fact_proofs 不一致。")
                elif res.assurance.control_digest is not None:
                    raise ValueError(f"发布 {rid} 为 L1 时外层 control_digest 必须为空。")
                queries_raw = mat.get("queries")
                if not isinstance(queries_raw, list) or not queries_raw:
                    raise ValueError(f"发布 {rid} 缺少完整的 queries 读取回执列表。")
                fact_queries: dict[str, list[dict[str, Any]]] = {fid: [] for fid in g.facts}
                for q_item in queries_raw:
                    if not isinstance(q_item, dict):
                        raise ValueError(f"发布 {rid} 的 queries 条目格式非法。")
                    q_sd = q_item.get("statement_digest")
                    q_sid = q_item.get("source_id")
                    q_fid = q_item.get("fact_id")
                    q_nodes = q_item.get("nodes")
                    q_rows = q_item.get("rows")
                    if type(q_sd) is not str or not _SHA256_HEX_RE.fullmatch(q_sd):
                        raise ValueError(f"发布 {rid} 的 queries 条目 statement_digest 非规范 64 位十六进制摘要。")
                    if type(q_sid) is not str or q_sid not in pins:
                        raise ValueError(f"发布 {rid} 的 queries 包含未授权或未固定的来源 {q_sid!r}。")
                    if type(q_fid) is not str or q_fid not in fact_queries:
                        raise ValueError(f"发布 {rid} 的 queries 条目缺少有效 fact_id 或引用了未知事实 {q_fid!r}。")
                    if not isinstance(q_nodes, list) or not q_nodes or any(type(n) is not str or not n.strip() or n != n.strip() for n in q_nodes):
                        raise ValueError(f"发布 {rid} 的 queries 条目缺少规范 nodes 列表。")
                    if type(q_rows) is not int or q_rows < 0:
                        raise ValueError(f"发布 {rid} 的 queries 条目缺少非负整数 rows 计数。")
                    fact_queries[q_fid].append(q_item)
                if "statement_digests" in mat and mat["statement_digests"] != [q["statement_digest"] for q in queries_raw]:
                    raise ValueError(f"发布 {rid} 的 statement_digests 与 queries 序列不一致。")
                p_inputs = mat.get("proof_inputs")
                if not isinstance(p_inputs, dict) or set(p_inputs) != set(g.facts):
                    raise ValueError(f"发布 {rid} 缺少覆盖全部事实的 proof_inputs 完整证明材料。")
                expected_days = {(closure.period.start + timedelta(days=i)).isoformat() for i in range(closure.period.days)}
                target_level = res.assurance.requested_level
                decision_raw = mat.get("decision")
                if not isinstance(decision_raw, dict):
                    raise ValueError(f"发布 {rid} 的 replay_material 缺少有效的 PushdownDecision decision。")
                decision_obj = PushdownDecision.model_validate(decision_raw)
                if digest(decision_raw) != digest(decision_obj.wire()):
                    raise ValueError(f"发布 {rid} 的 decision 线格式非规范（禁止前后空白、缺省或额外字段）。")
                eng_name = decision_obj.engine
                dialects_map = mat.get("source_dialects")
                if (
                    not isinstance(dialects_map, dict)
                    or set(dialects_map) != set(pins)
                    or any(type(v) is not str or v not in _VALID_DIALECTS for v in dialects_map.values())
                ):
                    raise ValueError(f"发布 {rid} 缺少与 source_pins 完全一致的有效 source_dialects。")
                sorted_fids = sorted(g.facts)
                scope_filters_raw = mat.get("scope_filters")
                scope_expr_obj: PredicateExpr | None = None
                scope_wire: Any = None
                if scope_filters_raw is not None:
                    scope_expr_obj = PredicateExpr.model_validate(scope_filters_raw)
                    scope_wire = scope_expr_obj.wire()
                    if digest(scope_filters_raw) != digest(scope_wire):
                        raise ValueError(f"发布 {rid} 的 scope_filters 线格式与规范表示不一致。")

                rule_sched_map = mat.get("rule_schedules")
                rule_dig_map = mat.get("rule_schedule_digests")
                if (
                    not isinstance(rule_sched_map, dict)
                    or set(rule_sched_map) != set(g.facts)
                    or not isinstance(rule_dig_map, dict)
                    or set(rule_dig_map) != set(g.facts)
                ):
                    raise ValueError(f"发布 {rid} 的 rule_schedules 与 rule_schedule_digests 必须精确覆盖全部事实键集。")

                # Reconstruct exact per-branch logical node sequences & authoritative schedules!
                branch_plan: dict[str, tuple[list[Any], bool, bool, str, list[str], list[str], str | None, str]] = {}
                rebuilt_schedules: dict[str, dict[str, CompiledRuleSchedule]] = {}
                node_cursor = 0
                expected_pushed_ordered: list[str] = []
                all_logical_nodes: set[str] = {"formula", "assurance"}
                if len(sorted_fids) > 1:
                    all_logical_nodes.add("align")
                for fact_idx, fid in enumerate(sorted_fids):
                    fb = g.binding.facts[fid]
                    if dialects_map[fb.source_id] != decision_obj.dialect:
                        raise ValueError(f"发布 {rid} 事实 {fid} 的来源方言与 decision.dialect 不一致。")
                    fp_cur = res.assurance.fact_proofs[fid]
                    active_edges, has_pop = _active_fact_edges_and_pop(g, fid, closure.period, p_groups, scope_filters_raw)
                    is_local = any(
                        e.to_source_id != fb.source_id
                        or e.temporal_mode != "static"
                        or e.revision_col
                        or e.cancelled_col
                        or e.known_at_col
                        or e.unmatched_policy == "unknown_member"
                        for e in active_edges
                    )
                    scan_id = f"scan_{fact_idx}" if p_purpose == "explore" else f"scan_{fact_idx}.{p_purpose}"
                    node_cursor += 1
                    l_ids: list[str] = []
                    j_ids: list[str] = []
                    for _edge in active_edges:
                        if is_local:
                            l_ids.append(f"lookup_{node_cursor}")
                            node_cursor += 1
                        j_ids.append(f"join_{node_cursor}")
                        node_cursor += 1
                    pop_id: str | None = None
                    if has_pop:
                        pop_id = f"population_{fact_idx}"
                        node_cursor += 1
                    agg_id = f"aggregate_{fact_idx}"
                    expected_scopes = sorted(
                        {
                            layer.target_scope
                            for layer in g.rule_layers
                            if layer.target_scope == "population"
                            or (layer.target_scope in g.operands and g.operands[layer.target_scope].fact_id == fid)
                        }
                    )
                    recv_scheds = rule_sched_map[fid]
                    recv_digs = rule_dig_map[fid]
                    if not isinstance(recv_scheds, dict) or not isinstance(recv_digs, dict):
                        raise ValueError(f"发布 {rid} 事实 {fid} 的 rule_schedules / rule_schedule_digests 必须为字典。")
                    if sorted(recv_scheds) != expected_scopes or sorted(recv_digs) != expected_scopes:
                        raise ValueError(f"发布 {rid} 事实 {fid} 的 rule_schedules 作用域集合与定义图不一致。")
                    rebuilt_schedules[fid] = {}
                    computed_digs: dict[str, str] = {}
                    for sc in expected_scopes:
                        raw_sched = recv_scheds[sc]
                        if not isinstance(raw_sched, dict):
                            raise ValueError(f"发布 {rid} 事实 {fid} 作用域 {sc} 的规则计划必须为有效 CompiledRuleSchedule 对象。")
                        CompiledRuleSchedule.model_validate(raw_sched)
                        expected_sched = _rebuild_expected_schedule(g, closure.period, fid, sc)
                        expected_wire = expected_sched.wire()
                        if digest(raw_sched) != digest(expected_wire):
                            raise ValueError(
                                f"发布 {rid} 事实 {fid} 作用域 {sc} 的规则计划与图定义权威编译结果不一致。"
                            )
                        rebuilt_schedules[fid][sc] = expected_sched
                        computed_digs[sc] = digest(expected_wire)
                    if fp_cur.rule_schedule_digests != computed_digs or recv_digs != computed_digs:
                        raise ValueError(f"发布 {rid} 事实 {fid} 的 rule_schedule_digests 与权威规则计划摘要不一致。")
                    if expected_scopes:
                        agg_id += "." + digest([computed_digs, scope_wire])
                    node_cursor += 1
                    branch_plan[fid] = (active_edges, is_local, has_pop, scan_id, l_ids, j_ids, pop_id, agg_id)
                    all_logical_nodes.update([scan_id, *l_ids, *j_ids, *([pop_id] if pop_id else []), agg_id])
                    if eng_name == "sql_pushdown":
                        if l_ids:
                            raise ValueError(f"发布 {rid} 事实 {fid} 存在本地关联查找时不得声称 sql_pushdown。")
                        expected_pushed_ordered.extend([scan_id, *j_ids, *([pop_id] if pop_id else []), agg_id])
                    else:
                        expected_pushed_ordered.extend([scan_id, *([] if is_local else j_ids), *l_ids])
                if decision_obj.pushed_node_ids != expected_pushed_ordered:
                    raise ValueError(f"发布 {rid} 的 decision.pushed_node_ids 与规范有序下推节点列表不一致。")
                base_local_nodes = sorted(all_logical_nodes - set(expected_pushed_ordered))
                display_local_nodes = sorted((all_logical_nodes | {"display"}) - set(expected_pushed_ordered))
                if decision_obj.local_node_ids not in (base_local_nodes, display_local_nodes):
                    raise ValueError(f"发布 {rid} 的 decision.local_node_ids 与规范互斥本地节点补集不一致。")
                expected_stream_reason = _expected_streaming_reason(
                    g, decision_obj.dialect, sorted_fids, branch_plan, p_groups, scope_expr_obj, rebuilt_schedules, p_inputs
                )
                if eng_name == "sql_pushdown":
                    if (
                        decision_obj.row_limit_mode != "unbounded_pushdown"
                        or decision_obj.fallback_reason is not None
                        or expected_stream_reason is not None
                    ):
                        raise ValueError(f"发布 {rid} 的 sql_pushdown 决策元数据与执行条件不一致。")
                elif eng_name == "python_exact_ref":
                    if (
                        decision_obj.row_limit_mode != "streaming_batched"
                        or decision_obj.fallback_reason != "explicit exact reference"
                    ):
                        raise ValueError(f"发布 {rid} 的 python_exact_ref 决策元数据与规范回执不一致。")
                else:
                    if decision_obj.row_limit_mode != "streaming_batched":
                        raise ValueError(f"发布 {rid} 的 hybrid_streaming 必须使用 streaming_batched。")
                    if expected_stream_reason is not None:
                        if decision_obj.fallback_reason != expected_stream_reason:
                            raise ValueError(f"发布 {rid} 的 hybrid_streaming 回退原因与执行条件不符。")
                    else:
                        sched_wire_size = sum(
                            len(str(s.wire()))
                            for f_scheds in rebuilt_schedules.values()
                            for s in f_scheds.values()
                        )
                        has_budget_candidate = bool(g.rule_layers) and (
                            any(
                                s.lowered_mode == "piecewise_slices"
                                for f_scheds in rebuilt_schedules.values()
                                for s in f_scheds.values()
                            )
                            or sched_wire_size >= 16384
                        )
                        if (
                            decision_obj.fallback_reason != "rule schedule exceeds SQL length or parameter budget"
                            or not has_budget_candidate
                        ):
                            raise ValueError(f"发布 {rid} 不满足 hybrid_streaming 回退条件，禁止将精确参考重标为 hybrid。")

                global_assurance_qs: list[dict[str, Any]] = []
                global_data_qs: list[dict[str, Any]] = []
                global_sd_to_scope: dict[str, tuple[str, str, tuple[str, ...]]] = {}
                global_assure_sig_to_sd: dict[tuple[Any, ...], str] = {}
                global_assure_sd_to_sig: dict[str, tuple[Any, ...]] = {}
                for fid in sorted_fids:
                    fp = res.assurance.fact_proofs[fid]
                    fb = g.binding.facts[fid]
                    active_edges, is_local_join, has_pop_filter, expected_scan_id, expected_lookup_ids, expected_join_ids, expected_pop_id, expected_agg_id = branch_plan[fid]
                    if fp.source_pin != pins[fb.source_id]:
                        raise ValueError(f"发布 {rid} 事实 {fid} 的 fact_proof.source_pin 与 source_pins 不一致。")
                    if _ASSURANCE_RANK[fp.achieved_level] < achieved_rank:
                        raise ValueError(f"发布 {rid} 的事实 {fid} 完整度低于总体完整度。")
                    if res.assurance.achieved_level == "L3" and fp.achieved_level != "L3":
                        raise ValueError(f"发布 {rid} 签发 L3 时事实 {fid} 必须达成 L3。")
                    f_in = p_inputs.get(fid)
                    if not isinstance(f_in, dict) or not isinstance(f_in.get("controls"), list) or not isinstance(f_in.get("daily_counts"), dict):
                        raise ValueError(f"发布 {rid} 事实 {fid} 的 proof_inputs 缺少必需的 controls 或 daily_counts。")
                    daily = f_in["daily_counts"]
                    if set(daily) != expected_days or any(type(v) is not int or v < 0 for v in daily.values()):
                        raise ValueError(f"发布 {rid} 事实 {fid} 的 daily_counts 日期范围或计数非法。")
                    if sum(daily.values()) != fp.raw_row_count:
                        raise ValueError(f"发布 {rid} 事实 {fid} 的 daily_counts 总和与 raw_row_count 不一致。")

                    # Mirror tse/assurance.py:454-458,658-704: derive obligations from requested target!
                    if target_level == "L1":
                        roster, fact_ctrls = None, []
                    else:
                        roster, fact_ctrls = rosters_by_fact.get(fid), ctrls_by_fact[fid]
                    expected_fact_level = "L3" if roster is not None else "L2" if fact_ctrls else "L1"
                    if fp.achieved_level != expected_fact_level or _ASSURANCE_RANK[fp.achieved_level] < requested_rank:
                        raise ValueError(
                            f"发布 {rid} 事实 {fid} 的达成等级 {fp.achieved_level} 与依据推导等级 {expected_fact_level} 或请求等级不符。"
                        )
                    if fp.achieved_level == "L1" and fp.control_digest is not None:
                        raise ValueError(f"发布 {rid} 事实 {fid} 为 L1 时 control_digest 必须为空。")

                    f_qs = fact_queries[fid]
                    assurance_qs = [q for q in f_qs if q["nodes"] == ["assurance"]]
                    lookup_qs = [q for q in f_qs if len(q["nodes"]) == 1 and _LOOKUP_NODE_RE.fullmatch(q["nodes"][0])]
                    scan_qs = [
                        q for q in f_qs
                        if q["nodes"][0] == expected_scan_id
                        and not any(_LOOKUP_NODE_RE.fullmatch(n) or n == "assurance" for n in q["nodes"])
                    ]
                    if not assurance_qs:
                        raise ValueError(f"发布 {rid} 事实 {fid} 缺少 assurance 核验读取记录。")
                    if len(scan_qs) != 1 or scan_qs[0]["source_id"] != fb.source_id:
                        raise ValueError(f"发布 {rid} 事实 {fid} 必须恰好对应一条规范标识 {expected_scan_id} 且指向事实来源的主扫描语句。")
                    if f_qs != [*assurance_qs, *lookup_qs, scan_qs[0]]:
                        raise ValueError(f"发布 {rid} 事实 {fid} 的 queries 读取分类或顺序非法（禁止伪造或折叠扫描/关联节点）。")
                    if [q["nodes"] for q in lookup_qs] != [[lid] for lid in expected_lookup_ids]:
                        raise ValueError(f"发布 {rid} 事实 {fid} 的 lookup 节点序列与逻辑计划不一致。")
                    data_sds = [q["statement_digest"] for q in [*lookup_qs, scan_qs[0]]]
                    if len(set(data_sds)) != len(data_sds):
                        raise ValueError(f"发布 {rid} 事实 {fid} 的主扫描或关联查找语句摘要不得重复复用。")
                    expected_scan_nodes = (
                        [expected_scan_id, *expected_join_ids, *([expected_pop_id] if expected_pop_id else []), expected_agg_id]
                        if eng_name == "sql_pushdown"
                        else ([expected_scan_id] if is_local_join else [expected_scan_id, *expected_join_ids])
                    )
                    if scan_qs[0]["nodes"] != expected_scan_nodes:
                        raise ValueError(
                            f"发布 {rid} 事实 {fid} 的主扫描节点序列 {scan_qs[0]['nodes']} 与规范序列 {expected_scan_nodes} 不一致。"
                        )
                    expected_stmt_digests = [q["statement_digest"] for q in assurance_qs]
                    if lookup_qs:
                        expected_stmt_digests.append(scan_qs[0]["statement_digest"])
                        expected_stmt_digests.extend(q["statement_digest"] for q in lookup_qs)
                    if fp.statement_digests != expected_stmt_digests:
                        raise ValueError(f"发布 {rid} 事实 {fid} 的 statement_digests 顺序或内容与 queries 不一致。")

                    rec_idx = 0
                    controls_list = f_in["controls"]
                    roster_rows_val: int | None = None
                    roster_file_digest: str | None = None
                    if roster is not None:
                        if rec_idx >= len(controls_list):
                            raise ValueError(f"发布 {rid} 事实 {fid} 缺少独立应报清单证明记录。")
                        r_rec = controls_list[rec_idx]
                        non_zero_daily = {d: n for d, n in daily.items() if n}
                        if (
                            not isinstance(r_rec, list)
                            or len(r_rec) != 5
                            or r_rec[0] != roster.snapshot_id
                            or r_rec[1] != roster.content_digest
                            or type(r_rec[2]) is not str
                            or not r_rec[2].strip()
                            or type(r_rec[3]) is not int
                            or r_rec[3] < fp.raw_row_count
                            or digest(r_rec[4]) != digest(non_zero_daily)
                        ):
                            raise ValueError(f"发布 {rid} 事实 {fid} 的独立清单证明记录与应报清单或逐日计数不符。")
                        roster_file_digest = r_rec[2]
                        roster_rows_val = r_rec[3]
                        rec_idx += 1
                    for ctrl in fact_ctrls:
                        if ctrl.control_table:
                            if rec_idx >= len(controls_list):
                                raise ValueError(f"发布 {rid} 事实 {fid} 缺少按日控制总数证明记录。")
                            c_rec = controls_list[rec_idx]
                            expected_pairs = [[d, daily[d]] for d in sorted(daily)]
                            if not isinstance(c_rec, list) or len(c_rec) != 2 or digest(c_rec) != digest([ctrl.wire(), expected_pairs]):
                                raise ValueError(f"发布 {rid} 事实 {fid} 的按日控制总数证明与逐日计数不符。")
                            rec_idx += 1
                        if ctrl.watermark_column:
                            if rec_idx >= len(controls_list):
                                raise ValueError(f"发布 {rid} 事实 {fid} 缺少批次水位证明记录。")
                            w_rec = controls_list[rec_idx]
                            if not isinstance(w_rec, list) or len(w_rec) != 3 or digest(w_rec[0]) != digest(ctrl.wire()):
                                raise ValueError(f"发布 {rid} 事实 {fid} 的批次水位证明记录顺序或定义不符。")
                            rec_idx += 1
                    if rec_idx != len(controls_list):
                        raise ValueError(f"发布 {rid} 事实 {fid} 的 proof_inputs.controls 包含多余或未登记控制记录。")

                    if [jp.edge_id for jp in fp.join_proofs] != [e.edge_id for e in active_edges]:
                        raise ValueError(
                            f"发布 {rid} 事实 {fid} 的 join_proofs 与请求实际激活的关联边不完全一致。"
                        )

                    # Reconstruct exact ordered assurance read sequence mirroring tse/assurance.py:254-262,372-415,658-696!
                    fact_spec = g.facts[fid]
                    f_dialect = dialects_map[fb.source_id]
                    f_types = f_in.get("fact_types") if isinstance(f_in.get("fact_types"), dict) else {}
                    stream_keys = _needs_key_stream(g, fid, f_dialect, f_types)
                    fact_phys_key = (
                        fb.source_id, f_dialect, fb.table, fb.day_column, fb.day_kind,
                        tuple(fb.term_columns[t] for t in fact_spec.grain_terms),
                        fact_spec.revision_mode, fb.revision_column, fb.cancelled_column,
                        fact_spec.moved_day_policy, fb.known_at_column,
                        tuple(sorted(fb.term_columns.items())),
                        tuple(sorted((oid, op.op, op.measure_term) for oid, op in g.operands.items() if op.fact_id == fid)),
                        tuple(p_groups),
                        digest(scope_wire),
                    )
                    expected_assurance: list[tuple[str, int, tuple[Any, ...]]] = []
                    if fact_spec.moved_day_policy == "reject_moved_day":
                        expected_assurance.append((fb.source_id, 1, ("moved_day", fact_phys_key)))
                    if fact_spec.revision_mode in {"latest", "increments"} or fb.cancelled_column:
                        expected_assurance.append((fb.source_id, 1, ("revision", fact_phys_key)))
                    if roster is not None:
                        assert roster_rows_val is not None and roster_file_digest is not None
                        r_dialect = dialects_map[roster.source_id]
                        grain_kinds = {g.glossary.terms[t].value_kind for t in fact_spec.grain_terms}
                        r_key = (roster.source_id, r_dialect, roster.table, roster.day_column, roster.day_kind, tuple(roster.key_columns), tuple(g.glossary.terms[t].value_kind for t in fact_spec.grain_terms))
                        if {"number", "boolean"} & grain_kinds and roster.content_digest != roster_file_digest:
                            expected_assurance.append((roster.source_id, roster_rows_val, ("roster_orig", r_key)))
                        expected_assurance.append((fb.source_id, fp.raw_row_count, ("observed_keys", fact_phys_key)))
                        expected_assurance.append((roster.source_id, roster_rows_val, ("roster_norm", r_key)))
                    elif stream_keys:
                        expected_assurance.append((fb.source_id, fp.raw_row_count, ("observed_keys", fact_phys_key)))
                    else:
                        expected_assurance.append(
                            (fb.source_id, sum(1 for n in daily.values() if n > 0), ("daily", fact_phys_key))
                        )
                    has_static_join = bool(active_edges) and not is_local_join
                    validation_idx: int | None = None
                    if roster is not None or stream_keys or has_static_join:
                        validation_idx = len(expected_assurance)
                        static_sig = tuple(
                            (e.to_source_id, e.to_table, tuple(e.join_keys)) for e in active_edges
                        ) if has_static_join else ()
                        expected_assurance.append((fb.source_id, 1, ("validation", fact_phys_key, static_sig)))

                    wm_ctrls = [c for c in fact_ctrls if c.watermark_column]
                    wm_types_iter: Any = iter(())
                    wm_cutoff_eff: datetime | None = None
                    if wm_ctrls:
                        wt_list = f_in.get("watermark_types")
                        kc_raw = f_in.get("knowledge_cutoff")
                        if not isinstance(wt_list, list) or len(wt_list) != len(wm_ctrls) or kc_raw is None:
                            raise ValueError(f"发布 {rid} 事实 {fid} 缺少与水位控制一一对应的 watermark_types 或 knowledge_cutoff。")
                        kc_utc = _parse_strict_tz_datetime(kc_raw, f"{rid}.{fid}.knowledge_cutoff").astimezone(UTC)
                        wm_cutoff_eff = min(kc_utc, as_of_utc) if as_of_utc is not None else kc_utc
                        wm_types_iter = iter(wt_list)

                    for ctrl in fact_ctrls:
                        c_dialect = dialects_map[ctrl.source_id]
                        if ctrl.control_table:
                            expected_assurance.append((
                                ctrl.source_id,
                                closure.period.days,
                                ("dated_ctrl", ctrl.source_id, c_dialect, ctrl.control_table, ctrl.control_day_column, ctrl.control_count_column),
                            ))
                        if ctrl.watermark_column:
                            col_types = next(wm_types_iter)
                            closed_col = ctrl.watermark_closed_at_col or ctrl.watermark_column
                            expected_cols = {ctrl.watermark_column, closed_col}
                            if (
                                not isinstance(col_types, dict)
                                or set(col_types) != expected_cols
                                or any(type(v) is not str or not v.strip() for v in col_types.values())
                            ):
                                raise ValueError(
                                    f"发布 {rid} 事实 {fid} 的 watermark_types 必须精确包含已登记水位列及有效类型声明。"
                                )
                            if c_dialect != "sqlite":
                                families = {_sql_storage_family(col_types[c]) for c in expected_cols}
                                if len(families) != 1 or not families <= {"date", "timestamp"}:
                                    raise ValueError(f"发布 {rid} 事实 {fid} 的非 SQLite 水位列类型族必须为一致的 date 或 timestamp。")
                                if len({_is_native_instant(c_dialect, col_types[c]) for c in expected_cols}) != 1:
                                    raise ValueError(f"发布 {rid} 事实 {fid} 的水位列必须使用一致的绝对时刻或墙钟语义。")
                            assert wm_cutoff_eff is not None
                            wm_type = col_types[ctrl.watermark_column]
                            b_mark = _wm_bound_stamp(boundary_utc, closure.calendar, c_dialect, wm_type)
                            b_lag = _wm_bound_stamp(
                                boundary_utc + timedelta(minutes=ctrl.max_lateness_minutes),
                                closure.calendar, c_dialect, wm_type,
                            )
                            b_cutoff = _wm_bound_stamp(wm_cutoff_eff, closure.calendar, c_dialect, wm_type, upper=True)
                            expected_assurance.append((
                                ctrl.source_id,
                                1,
                                ("wm_ctrl", ctrl.source_id, c_dialect, ctrl.table or fb.table, ctrl.watermark_column, closed_col, b_mark, b_lag, b_cutoff),
                            ))

                    if len(assurance_qs) != len(expected_assurance):
                        raise ValueError(
                            f"发布 {rid} 事实 {fid} 的 assurance 读取次数（{len(assurance_qs)}）"
                            f"与所需核验序列长度（{len(expected_assurance)}）不一致。"
                        )
                    for q_item, (exp_sid, exp_rows, exp_sig) in zip(assurance_qs, expected_assurance, strict=True):
                        if q_item["source_id"] != exp_sid or q_item["rows"] != exp_rows:
                            raise ValueError(
                                f"发布 {rid} 事实 {fid} 的有序核验读取来源或行数不符"
                                f"（期望 {(exp_sid, exp_rows)}，实际 {(q_item['source_id'], q_item['rows'])}）。"
                            )
                        sd = q_item["statement_digest"]
                        q_scope = (q_item["source_id"], dialects_map[q_item["source_id"]], tuple(q_item["nodes"]))
                        if sd in global_sd_to_scope and global_sd_to_scope[sd] != q_scope:
                            raise ValueError(f"发布 {rid} 事实 {fid} 的核验语句摘要不得跨节点或来源复用。")
                        global_sd_to_scope[sd] = q_scope
                        if exp_sig in global_assure_sig_to_sd and global_assure_sig_to_sd[exp_sig] != sd:
                            raise ValueError(f"发布 {rid} 事实 {fid} 的相同核验步骤产生了矛盾的语句摘要。")
                        if sd in global_assure_sd_to_sig and global_assure_sd_to_sig[sd] != exp_sig:
                            raise ValueError(f"发布 {rid} 事实 {fid} 的不同核验步骤不得复用同一 statement_digest。")
                        global_assure_sig_to_sd[exp_sig] = sd
                        global_assure_sd_to_sig[sd] = exp_sig
                    for lq in lookup_qs:
                        sd = lq["statement_digest"]
                        q_scope = (lq["source_id"], dialects_map[lq["source_id"]], tuple(lq["nodes"]))
                        if sd in global_sd_to_scope:
                            raise ValueError(f"发布 {rid} 事实 {fid} 的关联查找语句摘要不得与核验或其他读取复用。")
                        global_sd_to_scope[sd] = q_scope
                    scan_sd = scan_qs[0]["statement_digest"]
                    scan_scope = (scan_qs[0]["source_id"], dialects_map[scan_qs[0]["source_id"]], tuple(scan_qs[0]["nodes"]))
                    if scan_sd in global_sd_to_scope:
                        raise ValueError(f"发布 {rid} 事实 {fid} 的主扫描语句摘要不得与核验、其他事实扫描或关联读取复用。")
                    global_sd_to_scope[scan_sd] = scan_scope
                    global_assurance_qs.extend(assurance_qs)
                    global_data_qs.extend([*lookup_qs, scan_qs[0]])
                    # Reconcile parent_support, raw_counts, full_partitions & canonical scan rows (tse/assurance.py:711-797)!
                    n_sup = parent_sup_map[fid]
                    rc_val = raw_cnt_map[fid]
                    if type(n_sup) is not int or type(rc_val) is not int or fp.raw_row_count != rc_val:
                        raise ValueError(f"发布 {rid} 事实 {fid} 的 raw_counts 或 parent_support 类型/计数与事实证明不符。")
                    if not ((g.policy.min_group_size <= n_sup <= rc_val) or (n_sup == rc_val == 0)):
                        raise ValueError(f"发布 {rid} 事实 {fid} 的 parent_support 超出允许支持度范围。")
                    if not has_pop_filter and n_sup != rc_val:
                        raise ValueError(f"发布 {rid} 事实 {fid} 无生效总体筛选时 parent_support 必须等于实收行数。")
                    fact_ops = [op for op in g.operands.values() if op.fact_id == fid]

                    def _zero_ops(vals_map: Any) -> bool:
                        return isinstance(vals_map, dict) and all(
                            op.op in {"sum", "count", "distinct"} and vals_map.get(op.operand_id) == "0"
                            for op in fact_ops
                        )

                    if rc_val == 0 and (len(fp.verified_empty_days) != closure.period.days or not _zero_ops(res.parent_operands)):
                        raise ValueError(f"发布 {rid} 事实 {fid} 的零父量缺少逐日零控制或合法零操作数。")
                    part_sizes: list[int] = []
                    structural = fact_spec.missing_group == "structural_zero"
                    expected_group_keys = set(p_groups)
                    expected_fact_keys = set(g.facts)
                    for prow in res.full_partitions:
                        if (
                            not isinstance(prow, dict)
                            or not isinstance(prow.get("groups"), dict)
                            or set(prow["groups"]) != expected_group_keys
                            or not isinstance(prow.get("support"), dict)
                            or set(prow["support"]) != expected_fact_keys
                        ):
                            raise ValueError(f"发布 {rid} 事实 {fid} 分区行缺少完整且精确的 groups 或 support 键集。")
                        sz = prow["support"][fid]
                        if type(sz) is not int or not (
                            sz >= g.policy.min_group_size or (sz == 0 and structural and _zero_ops(prow.get("operands")))
                        ):
                            raise ValueError(f"发布 {rid} 事实 {fid} 分区支持度或结构性零值不符。")
                        part_sizes.append(sz)
                    if (sum(part_sizes) != n_sup) if p_groups else bool(part_sizes):
                        raise ValueError(f"发布 {rid} 事实 {fid} 的分区支持度总和与 parent_support 不一致。")
                    groups_pos = sum(1 for v in part_sizes if v > 0)
                    expected_scan_rows = (
                        groups_pos + int(bool(fp.raw_row_count) or not p_groups)
                        if eng_name == "sql_pushdown"
                        else fp.raw_row_count
                    )
                    if scan_qs[0]["rows"] != expected_scan_rows:
                        raise ValueError(
                            f"发布 {rid} 事实 {fid} 主扫描行数（{scan_qs[0]['rows']}）与期望行数（{expected_scan_rows}）不一致。"
                        )

                    # Reconstruct and verify EVERY TemporalJoinProof & replay mirror per tse/assurance.py:416-428,750-806!
                    if digest(jm[fid]) != digest([jp.wire() for jp in fp.join_proofs]):
                        raise ValueError(f"发布 {rid} 事实 {fid} 的 replay_material.join_proofs 镜像与 fact_proof 不一致。")
                    if is_local_join:
                        for edge, jp, lq in zip(active_edges, fp.join_proofs, lookup_qs, strict=True):
                            exp_stmts = [scan_qs[0]["statement_digest"], lq["statement_digest"]]
                            if lq["source_id"] != edge.to_source_id or jp.statement_digests != exp_stmts:
                                raise ValueError(f"发布 {rid} 事实 {fid} 的关联证明 {edge.edge_id} 与扫描/查找读取不符。")
                            matched = jp.input_fact_rows - jp.unmatched_rows
                            if matched > 0 and lq["rows"] <= 0:
                                raise ValueError(f"发布 {rid} 事实 {fid} 空关联查询无法证明关联 {edge.edge_id} 命中。")
                    elif has_static_join:
                        assert validation_idx is not None
                        val_sd = assurance_qs[validation_idx]["statement_digest"]
                        for edge, jp in zip(active_edges, fp.join_proofs, strict=True):
                            if jp.statement_digests != [val_sd]:
                                raise ValueError(f"发布 {rid} 事实 {fid} 的静态关联证明 {edge.edge_id} 与校验读取摘要不符。")
                    for idx_e, (edge, jp) in enumerate(zip(active_edges, fp.join_proofs, strict=True)):
                        exp_as_of_utc = as_of_utc if edge.known_at_col else None
                        jp_dt = None if jp.as_of_applied is None else _parse_strict_tz_datetime(jp.as_of_applied, f"{rid}.{fid}.{edge.edge_id}.as_of_applied")
                        jp_as_of_utc = jp_dt.astimezone(UTC) if jp_dt is not None else None
                        if jp_as_of_utc != exp_as_of_utc:
                            raise ValueError(f"发布 {rid} 事实 {fid} 关联证明 {edge.edge_id} 的 as_of_applied 与请求不一致。")
                        exp_as_of_wire: str | None = None
                        if edge.known_at_col and c_as_of is not None:
                            exp_as_of_wire = (
                                c_as_of.isoformat().replace("+00:00", "Z")
                                if c_as_of.utcoffset() == timedelta(0)
                                else c_as_of.isoformat()
                            )
                        exp_stmts = (
                            [scan_qs[0]["statement_digest"], lookup_qs[idx_e]["statement_digest"]]
                            if is_local_join
                            else [assurance_qs[validation_idx]["statement_digest"]]  # type: ignore[index]
                        )
                        jp_data = {
                            "fact_id": fid,
                            "edge_id": edge.edge_id,
                            "role": edge.role,
                            "cardinality": edge.cardinality,
                            "temporal_mode": edge.temporal_mode,
                            "temporal_anchor": edge.temporal_anchor,
                            "unmatched_policy": edge.unmatched_policy,
                            "to_source_id": edge.to_source_id,
                            "to_table": edge.to_table,
                            "to_source_pin": pins[edge.to_source_id],
                            "to_snapshot_id": edge.snapshot_id,
                            "as_of_applied": exp_as_of_wire,
                            "input_fact_rows": fp.raw_row_count,
                            "joined_rows": fp.raw_row_count,
                            "max_matches_per_fact": int(fp.raw_row_count > jp.unmatched_rows),
                            "unmatched_rows": jp.unmatched_rows,
                            "overlap_violations": 0,
                            "statement_digests": exp_stmts,
                        }
                        expected_jp_wire = {**jp_data, "proof_digest": digest(jp_data)}
                        if digest(jp.wire()) != digest(expected_jp_wire):
                            raise ValueError(
                                f"发布 {rid} 事实 {fid} 关联证明 {edge.edge_id} 的坐标、计数、快照或摘要校验失败。"
                            )
                        exposed_in_groups = edge.exposed_terms.keys() & set(p_groups)
                        if exposed_in_groups and res.full_partitions:
                            matched = fp.raw_row_count - jp.unmatched_rows
                            non_null_support = 0
                            for prow in res.full_partitions:
                                pg_map = prow.get("groups")
                                if not isinstance(pg_map, dict):
                                    raise ValueError(f"发布 {rid} 事实 {fid} 分区行缺少有效 groups 映射。")
                                if any(pg_map.get(t) not in (None, "__unknown__") for t in exposed_in_groups):
                                    non_null_support += prow["support"][fid]
                                    if non_null_support > matched:
                                        raise ValueError(
                                            f"发布 {rid} 事实 {fid} 关联 {edge.edge_id} 的分区支持度超过已命中事实数。"
                                        )

                    f_sources = sorted({q["source_id"] for q in assurance_qs})
                    if fp.control_digest is not None:
                        expected_fp_digest = digest([
                            fid, {sid: pins[sid] for sid in f_sources}, controls_list, daily
                        ])
                        if fp.control_digest != expected_fp_digest:
                            raise ValueError(f"发布 {rid} 事实 {fid} 的 control_digest 封缄与 assurance 读取证明不一致。")

                if queries_raw != [*global_assurance_qs, *global_data_qs]:
                    raise ValueError(
                        f"发布 {rid} 的全局 queries 序列必须遵循先全量有序核验（assurance）、后按事实排序的数据读取顺序。"
                    )

            # Bottom-up bounded domain-checked arithmetic for EVERY non-scalar release!
            if not g.scalar_only:
                vals: dict[str, Fraction] = {}
                for oid, op in g.operands.items():
                    if oid not in res.parent_operands:
                        raise ValueError(f"发布 {rid} 缺少局部操作数 {oid} 的父值。")
                    val = _safe_number(res.parent_operands[oid], f"{rid}.{oid}")
                    if op.domain == "nonnegative" and val < 0:
                        raise ValueError(f"发布 {rid} 的非负操作数 {oid} 违反适用域（{val}）。")
                    if op.domain == "positive" and val <= 0:
                        raise ValueError(f"发布 {rid} 的正值操作数 {oid} 违反适用域（{val}）。")
                    vals[oid] = val
                for nid in g.topological_order():
                    if nid in vals:
                        continue
                    fn = g.formulas[nid]
                    if fn.op == "metric_ref":
                        assert fn.metric_ref is not None
                        vals[nid] = verified_totals[fn.metric_ref.release_id]
                    elif fn.op == "constant":
                        vals[nid] = _safe_number(fn.constant_value, f"{rid}.{nid}")
                    else:
                        terms = [vals[c] for c in fn.inputs]
                        if fn.op == "add":
                            out = sum(terms, Fraction())
                        elif fn.op == "subtract":
                            out = terms[0] - terms[1]
                        elif fn.op == "multiply":
                            out = prod(terms, start=Fraction(1))
                        elif fn.op == "divide":
                            legal = terms[1] > 0 if fn.denominator == "positive" else terms[1] != 0
                            if not legal:
                                raise ValueError(f"发布 {rid} 公式节点 {nid} 分母不满足适用域。")
                            out = terms[0] / terms[1]
                        else:
                            raise ValueError(f"未知公式算子 {fn.op}。")
                        _safe_number(out, f"{rid}.{nid}")
                        vals[nid] = out
                if exact(vals[g.output]) != exact(res_total):
                    raise ValueError(f"发布 {rid} 的 parent_total 与其操作数及子发布精确公式重算结果不一致。")
            verified_totals[rid] = res_total

            # Verify watermark provenance matching tse/assurance.py:_verify_watermark exactly!
            if not is_parent:
                dep = dep_by_rid[rid]
                if (
                    dep.object_id != g.object_id
                    or dep.version != rel.version
                    or dep.release_fingerprint != rel.fingerprint
                    or dep.graph_fingerprint != g_fp
                ):
                    raise ValueError(f"依赖凭据 {rid} 与 MetricDagBundle 身份或图摘要不匹配。")
                if dep.unit != resolved_units[rid]:
                    raise ValueError(f"依赖凭据 {rid} 的单位 {dep.unit!r} 与已解析单位 {resolved_units[rid]!r} 不一致。")
                if set(dep.referenced_nodes) != edges_by_target[rid]:
                    raise ValueError(f"依赖凭据 {rid} 的 referenced_nodes 与 DAG 实际引用边不一致。")
                if res.assurance.achieved_level != dep.achieved_level:
                    raise ValueError(f"子发布 {rid} 的实际完整度与 watermark_closure 记录不一致。")
                if exact(res_total) != exact(_safe_number(dep.parent_total, f"dep.{rid}.parent_total")):
                    raise ValueError(f"子发布 {rid} 的 parent_total 与 watermark_closure 记录不一致。")
                if pins != dep.source_pins:
                    raise ValueError(f"子发布 {rid} 的 source_pins 与 watermark_closure 记录不一致。")

                proven_wms: list[tuple[datetime, int]] = []
                wm_ctrls_by_fact: dict[str, list[Any]] = {}
                if res.assurance.requested_level != "L1":
                    for ctrl in g.assurance.batch_controls:
                        if ctrl.watermark_column:
                            wm_ctrls_by_fact.setdefault(ctrl.fact_id, []).append(ctrl)
                has_missing_wm = any(verified_watermarks[c] is None for c in direct_children[rid])
                if wm_ctrls_by_fact:
                    proof_inputs = mat.get("proof_inputs")
                    dialects = mat.get("source_dialects")
                    if not isinstance(proof_inputs, dict) or not isinstance(dialects, dict):
                        if dep.latest_closed_watermark is not None:
                            raise ValueError(f"子发布 {rid} 声称闭合水位但缺少 proof_inputs 或 source_dialects 证明。")
                        has_missing_wm = True
                    else:
                        if set(dialects) != set(pins) or any(type(v) is not str or v not in _VALID_DIALECTS for v in dialects.values()):
                            raise ValueError(f"子发布 {rid} 的 source_dialects 键集或方言非法。")
                        for fid, expected_ctrls in sorted(wm_ctrls_by_fact.items()):
                            f_in = proof_inputs.get(fid)
                            if not isinstance(f_in, dict):
                                has_missing_wm = True
                                continue
                            ctrls_raw = f_in.get("controls")
                            wm_types_list = f_in.get("watermark_types")
                            kc_raw = f_in.get("knowledge_cutoff")
                            if not isinstance(ctrls_raw, list) or not isinstance(wm_types_list, list) or kc_raw is None:
                                if dep.latest_closed_watermark is not None:
                                    raise ValueError(f"子发布 {rid} 事实 {fid} 缺少完整的 controls / watermark_types / knowledge_cutoff。")
                                has_missing_wm = True
                                continue
                            cutoff_utc = _parse_strict_tz_datetime(kc_raw, f"{rid}.{fid}.knowledge_cutoff").astimezone(UTC)
                            if as_of_utc is not None and cutoff_utc > as_of_utc:
                                raise ValueError(f"子发布 {rid} 的水位 knowledge_cutoff 晚于 as_of。")
                            wm_entries = [
                                e for e in ctrls_raw
                                if isinstance(e, list) and len(e) == 3 and isinstance(e[0], dict) and e[0].get("watermark_column")
                            ]
                            if len(wm_entries) != len(expected_ctrls) or len(wm_types_list) != len(expected_ctrls):
                                raise ValueError(
                                    f"子发布 {rid} 事实 {fid} 的水位控制条目或类型数与已登记 BatchControlRef 不一一对应。"
                                )
                            for entry, ctrl, col_types in zip(wm_entries, expected_ctrls, wm_types_list, strict=True):
                                if digest(entry[0]) != digest(ctrl.wire()) or not isinstance(col_types, dict):
                                    raise ValueError(f"子发布 {rid} 事实 {fid} 存在未登记或顺序不匹配的水位控制条目。")
                                dialect = dialects[ctrl.source_id]
                                closed_col = ctrl.watermark_closed_at_col or ctrl.watermark_column
                                expected_cols = {ctrl.watermark_column, closed_col}
                                if set(col_types) != expected_cols or any(type(v) is not str or not v.strip() for v in col_types.values()):
                                    raise ValueError(
                                        f"子发布 {rid} 事实 {fid} 的 watermark_types 必须精确包含已登记水位列及有效类型声明。"
                                    )
                                fb = g.binding.facts[fid]
                                if ctrl.source_id == fb.source_id and (
                                    ctrl.table is None or ctrl.table.strip().casefold() == fb.table.strip().casefold()
                                ):
                                    for c_name in expected_cols:
                                        if c_name in fb.physical_types and col_types[c_name].strip().upper() != fb.physical_types[c_name].strip().upper():
                                            raise ValueError(
                                                f"子发布 {rid} 事实 {fid} 的水位列 {c_name} 类型与物理绑定声明冲突。"
                                            )
                                if dialect != "sqlite":
                                    families = {_sql_storage_family(col_types[c]) for c in expected_cols}
                                    if len(families) != 1 or not families <= {"date", "timestamp"}:
                                        raise ValueError(f"子发布 {rid} 事实 {fid} 的非 SQLite 水位列类型族必须为一致的 date 或 timestamp。")
                                    if len({_is_native_instant(dialect, col_types[c]) for c in expected_cols}) != 1:
                                        raise ValueError(f"子发布 {rid} 事实 {fid} 的水位列必须使用一致的绝对时刻或墙钟语义。")
                                mark_type = col_types[ctrl.watermark_column]
                                closed_type = col_types[closed_col]
                                mark_ns = _parse_control_instant_ns(entry[1], closure.calendar, dialect, mark_type, f"{rid}.{fid}.mark")
                                closed_ns = _parse_control_instant_ns(entry[2], closure.calendar, dialect, closed_type, f"{rid}.{fid}.closed")
                                deadline_ns = (boundary_utc + timedelta(minutes=ctrl.max_lateness_minutes), 0)
                                boundary_ns = (boundary_utc, 0)
                                cutoff_ns = (cutoff_utc, 0)
                                if not (boundary_ns <= mark_ns <= closed_ns and closed_ns >= deadline_ns):
                                    raise ValueError(f"子发布 {rid} 事实 {fid} 的水位 mark/closed 未满足期间边界与迟报窗口要求。")
                                if closed_ns > cutoff_ns:
                                    raise ValueError(f"子发布 {rid} 事实 {fid} 的水位 closed 晚于 knowledge_cutoff。")
                                if as_of_utc is not None and closed_ns > (as_of_utc, 0):
                                    raise ValueError(f"子发布 {rid} 事实 {fid} 的水位 closed 晚于 as_of。")
                                proven_wms.append(closed_ns)
                for child_rid in sorted(direct_children[rid]):
                    c_wm = verified_watermarks[child_rid]
                    if c_wm is not None:
                        proven_wms.append(c_wm)

                if has_missing_wm or not proven_wms:
                    if dep.latest_closed_watermark is not None:
                        raise ValueError(f"子发布 {rid} 缺少完整控制水位证明，不得声称 latest_closed_watermark。")
                    verified_watermarks[rid] = None
                else:
                    expected_wm_dt, _ = min(proven_wms)
                    if dep.latest_closed_watermark is None or dep.latest_closed_watermark.astimezone(UTC) != expected_wm_dt:
                        raise ValueError(
                            f"子发布 {rid} 的 latest_closed_watermark 与控制证明回执中的闭合水位 {expected_wm_dt.isoformat()} 不一致。"
                        )
                    verified_watermarks[rid] = min(proven_wms)

        assert exact(verified_totals[parent_rel.release_id]) == exact(parent_total_val)
        return self


class AnalysisGoal(Contract):
    """Goal-driven input to the Phase 3 TAE bounded method planner."""

    goal: AnalysisGoalKind
    comparing: StrictBool = False
    groups: list[Key] = Field(default_factory=list, max_length=16)
    preferred_methods: list[Key] = Field(default_factory=list, max_length=16)
    allow_auto_axis: StrictBool = True
    max_plan_nodes: StrictInt = Field(default=64, ge=1, le=512)
    max_query_cost: StrictInt = Field(default=32, ge=1, le=256)

    @model_validator(mode="after")
    def unique_lists(self) -> Self:
        if len(set(self.groups)) != len(self.groups):
            raise ValueError("AnalysisGoal.groups 不得重复。")
        if len(set(self.preferred_methods)) != len(self.preferred_methods):
            raise ValueError("AnalysisGoal.preferred_methods 不得重复。")
        if self.goal in ("compare", "locate_drivers", "formula_decompose", "multi_dim_discover") and not self.comparing:
            raise ValueError(f"分析目标 {self.goal} 必须开启 comparing=True。")
        return self


class MethodSpec(Contract):
    """Declarative registry entry describing one mathematical/attribution method."""

    method_id: Key
    operation: Operation
    answers_goals: list[AnalysisGoalKind] = Field(min_length=1, max_length=8)
    required_proofs: list[str] = Field(min_length=1, max_length=16)
    estimated_cost: StrictInt = Field(ge=0, le=1000)
    non_causal_limit: str = Field(min_length=1, max_length=300)

    @model_validator(mode="after")
    def unique_entries(self) -> Self:
        if len(set(self.answers_goals)) != len(self.answers_goals):
            raise ValueError("MethodSpec.answers_goals 不得重复。")
        if len(set(self.required_proofs)) != len(self.required_proofs):
            raise ValueError("MethodSpec.required_proofs 不得重复。")
        return self


class MethodRejection(Contract):
    """Explicit disclosure explaining why a candidate method was disqualified."""

    method_id: Key
    operation: Operation
    code: Key
    reason: str = Field(min_length=1, max_length=300)


class ObservationReuseRef(Contract):
    """Same-version, same-domain observation reused by the planner without re-reading."""

    observation_id: str = Field(min_length=1, max_length=128)
    release_fingerprint: str = Field(min_length=16, max_length=128)
    side: Literal["target", "reference"]
    period: Period
    as_of: datetime | None = None
    groups: list[Key] = Field(default_factory=list, max_length=16)
    source_pins_digest: str = Field(min_length=16, max_length=128)
    actor_domain: str = Field(min_length=1, max_length=256)

    @field_validator("as_of", mode="before")
    @classmethod
    def _validate_as_of(cls, v: Any) -> datetime | None:
        return None if v is None else _parse_strict_tz_datetime(v, "as_of")

    @model_validator(mode="after")
    def unique_groups(self) -> Self:
        if len(set(self.groups)) != len(self.groups):
            raise ValueError("ObservationReuseRef.groups 不得重复。")
        return self


class PlannedMethodStep(Contract):
    """One selected method step inside a bounded TAE plan."""

    step_id: Key
    method_id: Key
    operation: Operation
    required: StrictBool = True
    sides: list[Literal["target", "reference"]] = Field(min_length=1, max_length=2)
    groups: list[Key] = Field(default_factory=list, max_length=16)
    estimated_cost: StrictInt = Field(ge=0, le=1000)
    reused_observations: list[ObservationReuseRef] = Field(default_factory=list, max_length=4)
    required_proofs: list[str] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def unique_fields(self) -> Self:
        if len(set(self.sides)) != len(self.sides):
            raise ValueError("PlannedMethodStep.sides 不得重复。")
        if len(set(self.groups)) != len(self.groups):
            raise ValueError("PlannedMethodStep.groups 不得重复。")
        return self


class AnalysisPlanV3(Contract):
    """Deterministic output of the Phase 3 goal-driven TAE bounded planner bound to exact coordinates."""

    plan_id: str = Field(min_length=16, max_length=128)
    edition: Literal["tae.graph/3.0.0"] = EDITION_V3
    goal: AnalysisGoal
    release_fingerprint: str = Field(min_length=16, max_length=128)
    actor_domain: str = Field(min_length=1, max_length=256)
    source_pins_digest: str = Field(min_length=16, max_length=128)
    period: Period
    reference_period: Period | None = None
    as_of: datetime | None = None
    selected_steps: list[PlannedMethodStep] = Field(default_factory=list, max_length=64)
    rejected_methods: list[MethodRejection] = Field(default_factory=list, max_length=64)
    pruned_dominated: list[Key] = Field(default_factory=list, max_length=64)
    unexplored_branches: list[str] = Field(default_factory=list, max_length=64)
    explored_nodes: StrictInt = Field(default=0, ge=0)
    explored_cost: StrictInt = Field(default=0, ge=0)
    complete: StrictBool = True

    @field_validator("as_of", mode="before")
    @classmethod
    def _validate_as_of(cls, v: Any) -> datetime | None:
        return None if v is None else _parse_strict_tz_datetime(v, "as_of")

    @model_validator(mode="after")
    def validate_plan_bounds(self) -> Self:
        if self.goal.comparing and self.reference_period is None:
            raise ValueError("comparing=True 的分析计划必须绑定 reference_period。")
        if not self.goal.comparing and self.reference_period is not None:
            raise ValueError("comparing=False 的分析计划不得携带 reference_period。")
        if any(not branch.strip() for branch in self.unexplored_branches):
            raise ValueError("unexplored_branches 不得包含空白分支说明。")

        plan_as_of_utc = self.as_of.astimezone(UTC) if self.as_of is not None else None
        seen_steps: set[str] = set()
        seen_obs_coords: dict[str, tuple[Any, ...]] = {}
        total_cost = 0
        for step in self.selected_steps:
            if step.step_id in seen_steps:
                raise ValueError(f"AnalysisPlanV3 包含重复 step_id {step.step_id}。")
            seen_steps.add(step.step_id)
            if not self.goal.comparing and "reference" in step.sides:
                raise ValueError("非比较计划不得包含 reference 端点步骤。")
            total_cost += step.estimated_cost
            seen_obs_sides: set[str] = set()
            for obs in step.reused_observations:
                if obs.release_fingerprint != self.release_fingerprint:
                    raise ValueError("禁止跨发布版本借用历史观测作为同版复用证明。")
                if obs.actor_domain != self.actor_domain:
                    raise ValueError("禁止跨主体授权域复用观测证明。")
                if obs.source_pins_digest != self.source_pins_digest:
                    raise ValueError("禁止跨来源快照复用观测证明。")
                if obs.side not in step.sides:
                    raise ValueError(f"步骤 {step.step_id} 复用了不在 step.sides 中的端点 {obs.side}。")
                if obs.side in seen_obs_sides:
                    raise ValueError(f"步骤 {step.step_id} 对同一端点 {obs.side} 重复声明复用观测。")
                seen_obs_sides.add(obs.side)
                if obs.groups != step.groups:
                    raise ValueError(f"步骤 {step.step_id} 复用观测的分组维度与步骤不一致。")
                expected_period = self.reference_period if obs.side == "reference" else self.period
                if obs.period != expected_period:
                    raise ValueError(f"步骤 {step.step_id} 复用观测的业务期间与端点期间不一致。")
                obs_as_of_utc = obs.as_of.astimezone(UTC) if obs.as_of is not None else None
                if obs_as_of_utc != plan_as_of_utc:
                    raise ValueError(f"步骤 {step.step_id} 复用观测的 as_of 时点与计划不一致。")
                coords = (obs.release_fingerprint, obs.actor_domain, obs.source_pins_digest, obs.side,
                          obs.period.wire(), obs_as_of_utc, tuple(obs.groups))
                if obs.observation_id in seen_obs_coords and seen_obs_coords[obs.observation_id] != coords:
                    raise ValueError(f"观测标识 {obs.observation_id} 在计划中绑定了相互冲突的坐标。")
                seen_obs_coords[obs.observation_id] = coords

        min_nodes = len(self.selected_steps) + len(self.pruned_dominated)
        if self.explored_nodes < min_nodes:
            raise ValueError("explored_nodes 不得小于已选步骤与剪枝支配方案数之和。")
        if self.explored_cost < total_cost:
            raise ValueError("explored_cost 不得小于 selected_steps 预计代价之和。")
        if self.explored_nodes > self.goal.max_plan_nodes:
            raise ValueError("规划节点数超过 max_plan_nodes 规划上限。")
        if self.explored_cost > self.goal.max_query_cost:
            raise ValueError("规划代价之和超过 max_query_cost 预算上限。")
        if self.unexplored_branches and self.complete:
            raise ValueError("存在未探索分支 unexplored_branches 时，complete 必须为 False。")
        if not self.complete and not self.unexplored_branches:
            raise ValueError("complete=False 时必须列出未探索分支 unexplored_branches。")
        return self


class AxisCandidate(Contract):
    """One authorized, deduplicated analytical role axis discovered from a graph."""

    term_id: Key
    label: Label
    origin: Literal["direct_fact", "static_relation", "temporal_relation"]
    identity_signature: str = Field(min_length=1, max_length=256)
    temporal_mode: Literal["static", "scd2_interval", "as_of"] = "static"
    temporal_anchor: Literal["fact_day", "period_end", "as_of_date"] = "fact_day"
    fact_coverage: list[Key] = Field(min_length=1, max_length=32)
    eligible: StrictBool = True

    @model_validator(mode="after")
    def unique_facts(self) -> Self:
        if len(set(self.fact_coverage)) != len(self.fact_coverage):
            raise ValueError("AxisCandidate.fact_coverage 不得重复。")
        return self


class AxisRejection(Contract):
    """Explicit disclosure for an excluded candidate dimension axis."""

    term_id: Key
    code: Key
    reason: str = Field(min_length=1, max_length=300)


class AxisDiscoveryResult(Contract):
    """Deterministic common-axis discovery result across facts and composite metrics."""

    required_facts: list[Key] = Field(default_factory=list, max_length=64)
    common_axes: list[AxisCandidate] = Field(default_factory=list, max_length=64)
    rejected_axes: list[AxisRejection] = Field(default_factory=list, max_length=128)
    selected_axis: Key | None = None
    criterion: str = Field(min_length=1, max_length=300)

    @model_validator(mode="after")
    def validate_axes(self) -> Self:
        if len(set(self.required_facts)) != len(self.required_facts):
            raise ValueError("required_facts 不得重复。")
        term_ids: set[str] = set()
        signatures: set[str] = set()
        shared_coverage: set[str] | None = set(self.required_facts) if self.required_facts else None
        for axis in self.common_axes:
            if not axis.eligible:
                raise ValueError(f"common_axes 中的轴 {axis.term_id} 必须为 eligible=True。")
            if axis.term_id in term_ids:
                raise ValueError(f"common_axes 存在重复词条 {axis.term_id}。")
            if axis.identity_signature in signatures:
                raise ValueError(f"common_axes 存在未去重的等价身份签名 {axis.identity_signature}。")
            cov = set(axis.fact_coverage)
            if self.required_facts and not set(self.required_facts) <= cov:
                raise ValueError(f"公共轴 {axis.term_id} 未覆盖全部必需事实 {self.required_facts}。")
            if shared_coverage is None:
                shared_coverage = cov
            elif not self.required_facts and cov != shared_coverage:
                raise ValueError(f"common_axes 中的轴 {axis.term_id} 事实覆盖域与其他公共轴不一致。")
            term_ids.add(axis.term_id)
            signatures.add(axis.identity_signature)
        for rej in self.rejected_axes:
            if rej.term_id in term_ids:
                raise ValueError(f"维度 {rej.term_id} 不得同时出现在 common_axes 与 rejected_axes。")
        if self.selected_axis is not None and self.selected_axis not in term_ids:
            raise ValueError(f"selected_axis {self.selected_axis} 必须属于 common_axes。")
        return self


class CertifiedJointCell(Contract):
    """One certified joint cell preserving meaningful member whitespace (`LiteralStr`)."""

    members: list[LiteralStr] = Field(min_length=2, max_length=16)
    support: list[StrictInt] = Field(min_length=2, max_length=2)
    net: str

    @model_validator(mode="after")
    def validate_cell(self) -> Self:
        if any(s < 0 for s in self.support):
            raise ValueError("CertifiedJointCell.support 必须为非负整数。")
        net_val = _safe_number(self.net, "CertifiedJointCell.net")
        if max(self.support) == 0 and net_val != 0:
            raise ValueError("双侧样本量均为 0 的联合格不得携带非零贡献值。")
        return self


class MultiDimCoverage(Contract):
    """Typed global-basis coverage & overlap accounting for multi-dim search candidates."""

    basis: Literal["global"] = "global"
    covered: list[StrictInt] = Field(min_length=1, max_length=50000)
    union: str
    uncovered: str
    unit: str = Field(default="", max_length=40)

    @model_validator(mode="after")
    def validate_cov(self) -> Self:
        if len(set(self.covered)) != len(self.covered) or any(c < 0 for c in self.covered):
            raise ValueError("MultiDimCoverage.covered 必须为无重复的非负整数索引。")
        if self.covered != sorted(self.covered):
            raise ValueError("MultiDimCoverage.covered 必须按升序规范排列。")
        _safe_number(self.union, "MultiDimCoverage.union")
        _safe_number(self.uncovered, "MultiDimCoverage.uncovered")
        return self


class MultiDimCandidate(Contract):
    """One ranked multi-dimensional slice with exact safe absolute-contribution upper bound."""

    candidate_id: str = Field(min_length=16, max_length=128)
    predicate: dict[Key, LiteralStr] = Field(min_length=1, max_length=16)
    labels: list[LiteralStr] = Field(min_length=1, max_length=16)
    cells: list[StrictInt] = Field(min_length=1, max_length=50000)
    support: list[StrictInt] = Field(min_length=2, max_length=2)
    global_net: str
    abs_upper_bound: str
    cancellation_ratio: str = "0"
    rank: StrictInt = Field(ge=1)
    reserved_for_cancellation: StrictBool = False
    local: Json | None = None

    @model_validator(mode="after")
    def validate_bounds(self) -> Self:
        if len(self.labels) != len(self.predicate):
            raise ValueError("MultiDimCandidate.labels 长度必须与 predicate 键数一致。")
        if len(set(self.cells)) != len(self.cells) or any(c < 0 for c in self.cells):
            raise ValueError("MultiDimCandidate.cells 必须为无重复的非负整数索引。")
        if any(s < 0 for s in self.support):
            raise ValueError("MultiDimCandidate.support 必须为非负整数。")
        net = _safe_number(self.global_net, "MultiDimCandidate.global_net")
        bound = _safe_number(self.abs_upper_bound, "MultiDimCandidate.abs_upper_bound")
        ratio = _safe_number(self.cancellation_ratio, "MultiDimCandidate.cancellation_ratio")
        if bound < abs(net):
            raise ValueError("安全绝对贡献上界 abs_upper_bound 不得小于 |global_net|。")
        if len(self.cells) == 1:
            if bound != abs(net) or ratio != 0 or self.reserved_for_cancellation:
                raise ValueError("单格切片不可能发生子格正负抵消，abs_upper_bound 须等于 |global_net| 且不可标记抵消保留。")
        expected_ratio = (bound - abs(net)) / bound if bound > 0 else Fraction(0)
        if ratio < 0 or ratio > 1 or ratio != expected_ratio:
            raise ValueError("cancellation_ratio 必须严格等于 (abs_upper_bound - |global_net|) / abs_upper_bound。")
        return self


class MultiDimSearchResult(Contract):
    """Honest bounded multi-dim search result cryptographically reconciled against certified joint cells."""

    method: Literal["joint.bounded_abs/2"] = "joint.bounded_abs/2"
    groups: list[Key] = Field(min_length=2, max_length=16)
    unit: str = Field(default="", max_length=40)
    certified_cells: list[CertifiedJointCell] = Field(default_factory=list, max_length=50000)
    total_cells: StrictInt = Field(default=0, ge=0)
    candidates: list[MultiDimCandidate] = Field(default_factory=list, max_length=500)
    searched_axes: list[list[Key]] = Field(default_factory=list, max_length=512)
    unvisited_axes: list[list[Key]] = Field(default_factory=list, max_length=512)
    marginal_cancellation_reserved: StrictInt = Field(default=0, ge=0)
    visited: StrictInt = Field(default=0, ge=0)
    unsupported: StrictInt = Field(default=0, ge=0)
    eligible: StrictInt = Field(default=0, ge=0)
    cutoff_ties: StrictInt = Field(default=0, ge=0)
    complete: StrictBool = True
    scope_disclosure: str = Field(min_length=1, max_length=300)
    search_scope: Literal["global"] = "global"
    additive: Literal[False] = False
    coverage: MultiDimCoverage | None = None

    @model_validator(mode="after")
    def validate_search_honesty(self) -> Self:
        if len(set(self.groups)) != len(self.groups):
            raise ValueError("MultiDimSearchResult.groups 不得重复。")
        if self.total_cells != len(self.certified_cells):
            raise ValueError("total_cells 必须严格等于 certified_cells 长度。")

        group_idx = {g: i for i, g in enumerate(self.groups)}
        seen_members: set[tuple[str, ...]] = set()
        cell_nets: list[Fraction] = []
        for cell in self.certified_cells:
            if len(cell.members) != len(self.groups):
                raise ValueError("CertifiedJointCell.members 长度必须与 groups 一致。")
            mkey = tuple(cell.members)
            if mkey in seen_members:
                raise ValueError(f"certified_cells 存在重复的完整联合键 {mkey}。")
            seen_members.add(mkey)
            cell_nets.append(_safe_number(cell.net, "cell.net"))
        total_delta = _safe_number(sum(cell_nets, Fraction()), "total_delta")

        group_set = set(self.groups)
        searched_set: set[tuple[str, ...]] = set()
        for axes in self.searched_axes:
            if not axes or len(set(axes)) != len(axes) or not set(axes) <= group_set:
                raise ValueError("searched_axes 必须引用合法且不重复的 groups 维度。")
            sig = tuple(sorted(axes))
            if sig in searched_set:
                raise ValueError(f"searched_axes 包含重复轴组合 {axes}。")
            searched_set.add(sig)
        unvisited_set: set[tuple[str, ...]] = set()
        for axes in self.unvisited_axes:
            if not axes or len(set(axes)) != len(axes) or not set(axes) <= group_set:
                raise ValueError("unvisited_axes 必须引用合法且不重复的 groups 维度。")
            sig = tuple(sorted(axes))
            if sig in unvisited_set or sig in searched_set:
                raise ValueError(f"unvisited_axes 存在重复或与 searched_axes 重叠的轴组合 {axes}。")
            unvisited_set.add(sig)

        total_searched_buckets = 0
        for axes in self.searched_axes:
            idxs = [group_idx[a] for a in axes]
            buckets = {tuple(cell.members[i] for i in idxs) for cell in self.certified_cells}
            total_searched_buckets += len(buckets)

        if self.visited > total_searched_buckets:
            raise ValueError(
                f"visited（{self.visited}）不得大于已搜索轴组合的桶总数（{total_searched_buckets}）。"
            )
        if self.visited < self.unsupported + self.eligible:
            raise ValueError("visited 必须大于等于 unsupported + eligible。")
        if len(self.candidates) > self.eligible:
            raise ValueError("返回候选数 candidates 不得超过 eligible。")
        if self.cutoff_ties > max(0, self.eligible - len(self.candidates)):
            raise ValueError("cutoff_ties 不得超过被截断的合格候选数。")
        reserved_in_out = sum(1 for c in self.candidates if c.reserved_for_cancellation)
        if self.marginal_cancellation_reserved < reserved_in_out or self.marginal_cancellation_reserved > self.visited:
            raise ValueError("marginal_cancellation_reserved 计数与候选及已访问桶数不一致。")

        if self.unvisited_axes and self.complete:
            raise ValueError("存在未访问轴组合 unvisited_axes 时，complete 必须为 False。")
        if self.complete:
            if not self.searched_axes:
                raise ValueError("complete=True 时必须至少记录一个已搜索轴组合 searched_axes。")
            if self.visited != total_searched_buckets:
                raise ValueError(
                    f"complete=True 时 visited（{self.visited}）必须精确等于已搜索轴组合的桶总数（{total_searched_buckets}）。"
                )
        else:
            if "已检查范围内" not in self.scope_disclosure:
                raise ValueError("未穷尽搜索时，scope_disclosure 必须明确标注“已检查范围内”。")
            if not self.unvisited_axes and self.visited >= total_searched_buckets:
                raise ValueError("complete=False 时必须存在未访问轴组合或已访问桶数少于轴组合桶总数。")

        all_covered: set[int] = set()
        seen_cids: set[str] = set()
        seen_preds: set[tuple[tuple[str, str], ...]] = set()
        for cand in self.candidates:
            if cand.candidate_id in seen_cids:
                raise ValueError(f"存在重复 candidate_id {cand.candidate_id}。")
            seen_cids.add(cand.candidate_id)
            pred_key = tuple(sorted(cand.predicate.items()))
            if pred_key in seen_preds:
                raise ValueError(f"存在重复候选谓词切片 {cand.predicate}。")
            seen_preds.add(pred_key)
            if cand.rank > self.eligible:
                raise ValueError(f"候选切片 {cand.candidate_id} 的 rank（{cand.rank}）不得大于 eligible（{self.eligible}）。")
            sig = tuple(sorted(cand.predicate.keys()))
            if sig not in searched_set:
                raise ValueError(f"候选切片 {cand.candidate_id} 的维度组合不在 searched_axes 中。")
            matching = [
                i for i, cell in enumerate(self.certified_cells)
                if all(cell.members[group_idx[k]] == v for k, v in cand.predicate.items())
            ]
            if sorted(cand.cells) != matching:
                raise ValueError(f"候选切片 {cand.candidate_id} 的 cells 与 certified_cells 精确匹配集不一致。")
            exp_net = _safe_number(sum((cell_nets[i] for i in matching), Fraction()), "exp_net")
            exp_bound = _safe_number(sum((abs(cell_nets[i]) for i in matching), Fraction()), "exp_bound")
            exp_sup = [
                sum(self.certified_cells[i].support[0] for i in matching),
                sum(self.certified_cells[i].support[1] for i in matching),
            ]
            if exact(_safe_number(cand.global_net, "cand.global_net")) != exact(exp_net):
                raise ValueError(f"候选切片 {cand.candidate_id} 的 global_net 与联合格精确求和不一致。")
            if exact(_safe_number(cand.abs_upper_bound, "cand.abs_upper_bound")) != exact(exp_bound):
                raise ValueError(f"候选切片 {cand.candidate_id} 的 abs_upper_bound 与联合格绝对贡献之和不一致。")
            if cand.support != exp_sup:
                raise ValueError(f"候选切片 {cand.candidate_id} 的 support 与联合格样本量之和不一致。")
            all_covered.update(matching)

        if self.candidates:
            if self.coverage is None:
                raise ValueError("存在候选切片时必须提供 MultiDimCoverage 全局覆盖核算。")
            if self.coverage.unit != self.unit:
                raise ValueError(f"coverage.unit（{self.coverage.unit!r}）与搜索单位（{self.unit!r}）不一致。")
            sorted_cov = sorted(all_covered)
            if self.coverage.covered != sorted_cov:
                raise ValueError("coverage.covered 必须严格等于所有返回候选切片的联合格并集。")
            exp_union = _safe_number(sum((cell_nets[i] for i in sorted_cov), Fraction()), "exp_union")
            exp_uncovered = _safe_number(total_delta - exp_union, "exp_uncovered")
            if exact(_safe_number(self.coverage.union, "coverage.union")) != exact(exp_union):
                raise ValueError("coverage.union 与已覆盖联合格精确求和不一致。")
            if exact(_safe_number(self.coverage.uncovered, "coverage.uncovered")) != exact(exp_uncovered):
                raise ValueError("coverage.uncovered 与总差减已覆盖并集不一致。")
        elif self.coverage is not None:
            raise ValueError("无返回候选切片时不得伪造 coverage 覆盖核算。")
        return self


@runtime_checkable
class MetricDagResolver(Protocol):
    """TSM 3.0 pinned cross-metric DAG compiler & linked player group analyzer."""

    def resolve_dag(
        self,
        parent: ReleaseWrapperV2,
        releases: dict[Member, ReleaseWrapperV2],
        *,
        release_manifests: dict[Member, Json] | None = None,
    ) -> MetricDagBundle:
        ...


@runtime_checkable
class GoalMethodPlanner(Protocol):
    """TAE 3.0 declarative method registry & bounded goal-driven planner."""

    def list_methods(self) -> list[MethodSpec]:
        ...

    def plan_analysis(
        self,
        graph: DefinitionGraph,
        goal: AnalysisGoal,
        *,
        release_fingerprint: str,
        actor_domain: str,
        source_pins_digest: str,
        period: Period,
        reference_period: Period | None = None,
        as_of: datetime | None = None,
        existing_observations: list[ObservationReuseRef] | None = None,
        disabled: tuple[str, ...] = (),
        bundle: MetricDagBundle | None = None,
    ) -> AnalysisPlanV3:
        ...


@runtime_checkable
class AxisDiscoverer(Protocol):
    """TAE 3.0 automatic authorized role-axis discovery protocol."""

    def discover_axes(
        self, graph: DefinitionGraph, *, bundle: MetricDagBundle | None = None
    ) -> AxisDiscoveryResult:
        ...


__all__ = [
    "EDITION_V3",
    "AnalysisGoal",
    "AnalysisGoalKind",
    "AnalysisPlanV3",
    "AxisCandidate",
    "AxisDiscoverer",
    "AxisDiscoveryResult",
    "AxisRejection",
    "CertifiedJointCell",
    "CommonWatermarkClosure",
    "CompositeExecutionResultV3",
    "GoalMethodPlanner",
    "LinkedPlayerGroup",
    "MethodRejection",
    "MethodSpec",
    "MetricDagBundle",
    "MetricDagResolver",
    "MetricDependencyPin",
    "MultiDimCandidate",
    "MultiDimCoverage",
    "MultiDimSearchResult",
    "ObservationReuseRef",
    "PlannedMethodStep",
]
