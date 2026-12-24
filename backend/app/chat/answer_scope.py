"""Prove that a displayed object still translates to the same scoped query."""
from __future__ import annotations

from app.chat import intent_breakdown, intent_comparison, meaning
from app.core.artifact_store import load
from app.data.semantic_metrics import compile_metric_sql


def local_filters(binding, item, snap, entities):
    """Recompile from today's approved mappings without executing a new query."""
    params = meaning.metric_parameters(item)
    params.pop("metric")
    scope = dict(params.get("filters") or {})
    if any(not isinstance(v, str) or not v.strip() for v in scope.values()):
        raise ValueError

    def compile_window(**overrides):
        return compile_metric_sql(
            binding.metric, source=binding.source, entities=entities, include_text_timestamps=True,
            local_filter_codes=True, excluded_dimensions=item.get("metric_exclusions", ()),
            **{**params, **overrides})

    target = None
    if item.get("comparison_kind"):
        (a, b), (c, d) = intent_comparison.windows(item)
        sql, alignments = compile_window(date_from=a.isoformat(), date_to=b.isoformat())
        target, other = compile_window(date_from=c.isoformat(), date_to=d.isoformat())
        if alignments != other:
            raise ValueError
    else:
        sql, alignments = compile_window()
    if item.get("comparison"):
        sql = intent_comparison.statement(sql, item, binding.source.kind, target_sql=target)
    if not sql or sql.strip() != (snap.get("sql") or "").strip():
        raise ValueError
    if item.get("metric_group"):
        _validate_projection(binding, item, snap, entities)
    scope.update({v["dimension"]: v["resolved_code"] for v in alignments})
    return scope


def _validate_projection(binding, item, snap, entities):
    """A changed business name must not silently target another displayed row."""
    origin = load(snap["group_origin"])
    labels, codes = origin["labels"], origin["codes"]
    rows = snap["rows"]
    if not rows or len(codes) != len(rows) or labels != [row[0] for row in rows]:
        raise ValueError
    projected, error = intent_breakdown.project(
        {**snap, "rows": [[code, row[1]] for code, row in zip(codes, rows, strict=True)]}, item,
        intent_breakdown.translations(item, binding.metric, binding.source, entities))
    if error or projected != rows:
        raise ValueError
