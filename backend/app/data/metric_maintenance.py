"""Translate business choices into reviews of existing, independently owned metrics."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlglot import exp

from app.api import deps
from app.core.artifact_store import canonical_json, content_hash
from app.data.engine import masked_columns
from app.data.metric_governance import metric_consumers
from app.data.names import name_key
from app.data.rls import RLS_POLICIES_OPTION, has_rls_policies
from app.data.semantic_metrics import (
    MetricConflict, MetricInvalid, _normalize_metric_payload, _resolve_table_and_columns, _sql_type_family,
    preview_metric_change, update_metric,
)
from app.data.sqlcheck import dialect_of, parse_valid_filter
from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.ledger.business_definition import _aggregate, _masked, _matches_filter, _metadata, _parse


@dataclass(frozen=True)
class _Choice:
    value: str
    label: str
    current: bool
    rule: str


async def rule_context(session: AsyncSession, row: SemanticMetric) -> str:
    """Bind approvals and undo to the meaning of the choices, independent of the selected value."""
    source = await session.get(DataSource, row.source_id)
    if not source or not source.enabled:
        raise MetricConflict("指标的数据来源已不可用，请重新核对。")
    notes = await _metadata(session, source, row.table_name)
    return content_hash(canonical_json([
        source.id, row.table_name, notes.get("valid_filter", {}).get("value"),
        masked_columns(source.options), (source.options or {}).get(RLS_POLICIES_OPTION),
    ]))


def _aggregations(row: SemanticMetric, source: DataSource, columns: dict[str, str]) -> list[_Choice] | None:
    """Require a round trip to a simple aggregate on exactly the same field."""
    parsed = _parse(row.sql_expression, source)
    label, column = _aggregate(parsed)
    if not parsed or not label:
        return None
    node = parsed.unnest()
    if not column:
        # Counting rows supplies no evidence of which field to deduplicate.
        return [] if node in (_parse("COUNT(*)", source), _parse("COUNT(1)", source)) else None
    if columns and name_key(column) not in columns:
        return None

    field = node.this
    if isinstance(field, exp.Distinct):
        field = field.expressions[0]
    if not isinstance(field, exp.Column) or not isinstance(field.this, exp.Identifier):
        return None
    name = field.sql(dialect=dialect_of(source.kind))
    if isinstance(node, exp.Count):
        rules = {"count": f"COUNT({name})", "distinct_count": f"COUNT(DISTINCT {name})"}
    elif isinstance(node, (exp.Sum, exp.Avg)):
        if _sql_type_family(columns.get(name_key(column), "")) in {"string", "temporal"}:
            return None
        rules = {"sum": f"SUM({name})", "average": f"AVG({name})"}
    else:
        return None

    choices = []
    for value, rule in rules.items():
        candidate = _parse(rule, source)
        title, target = _aggregate(candidate)
        if not title or target != column:
            return None
        choices.append(_Choice(value, title, candidate == node, rule))
    return choices if any(item.current for item in choices) else None


async def _choices(session: AsyncSession, row: SemanticMetric) -> dict[str, list[_Choice]]:
    if (deps.restricted() or row.status != "enabled" or row.owner_workspace_id
            or row.calc_mode != "expression" or row.sql_template):
        return {}
    source = await session.get(DataSource, row.source_id)
    if not source or not source.enabled or _masked(
        source, row.sql_expression, row.filter_sql, row.date_column,
        *(dim.get("column") for dim in row.dimensions or []),
    ):
        return {}
    try:
        table, columns = _resolve_table_and_columns(source, row.table_name)
    except MetricInvalid:
        return {}
    aggregations = _aggregations(row, source, columns)
    if aggregations is None:
        return {}

    notes = await _metadata(session, source, row.table_name)
    meta = ((source.schema_cache or {}).get("tables") or {}).get(table)
    checked = parse_valid_filter(notes.get("valid_filter", {}).get("value"), meta, kind=source.kind, table=table)
    approved = "" if checked.problem or _masked(source, checked.text) else checked.text
    if row.filter_sql and not _matches_filter(row.filter_sql, approved, source):
        # Never offer to remove, replace or silently retain an unverified predicate.
        return {}
    result = {}
    if approved:
        all_rows = "当前权限范围内的全部记录" if has_rls_policies(source) else "全部记录"
        result["population"] = [
            _Choice("all", all_rows, not row.filter_sql, ""),
            _Choice("valid", "仅计入目录确认的有效记录", bool(row.filter_sql), approved),
        ]
    if aggregations:
        result["aggregation"] = aggregations
    return result


async def options(session: AsyncSession, row: SemanticMetric) -> dict[str, list[dict[str, Any]]]:
    choices = await _choices(session, row)
    # Legacy publications can lack explicit ownership. Preview and apply both repeat
    # this ownership check through the native metric review path before executing.
    if choices and (await metric_consumers(session, [row]))[row.key].workspace_id:
        return {}
    return {
        key: [{"value": item.value, "label": item.label, "current": item.current} for item in items]
        for key, items in choices.items()
    }


async def _payload(session: AsyncSession, row: SemanticMetric, changes: dict[str, str]) -> dict[str, Any]:
    choices = await _choices(session, row)
    if not choices:
        raise MetricConflict("此指标当前无法直接调整统计规则，请联系口径维护者。")
    if not changes:
        raise MetricInvalid("请选择需要调整的统计规则。")
    payload: dict[str, Any] = {"expected_version": row.version}
    for key, value in changes.items():
        selected = next((item for item in choices.get(key, []) if item.value == value), None)
        if selected is None or selected.current:
            raise MetricInvalid("所选统计规则不可用或已生效，请重新选择。")
        payload["filter_sql" if key == "population" else "sql_expression"] = selected.rule
    return payload


async def trial_definition(session: AsyncSession, row: SemanticMetric, changes: dict[str, str]) -> dict:
    """Rebuild the same reviewed candidate through the native choice whitelist and normalizer."""
    payload = await _payload(session, row, changes)
    _, fields = await _normalize_metric_payload(session, payload, existing=row)
    return fields


async def preview(
    session: AsyncSession, row: SemanticMetric, changes: dict[str, str], trial: dict[str, Any],
) -> dict[str, Any]:
    payload = await _payload(session, row, changes)
    result = await preview_metric_change(session, row.id, payload, trial, include_unused=True)
    result["change_impact"].pop("workspace_id", None)
    return result


async def apply(
    session: AsyncSession, row: SemanticMetric, changes: dict[str, str], trial: dict[str, Any], *, actor: str,
) -> SemanticMetric:
    payload = await _payload(session, row, changes)
    if not trial or not trial.get("review_id"):
        raise MetricConflict("请先试算并确认业务台账与影响范围。")
    updated, _ = await update_metric(
        session, row.id, payload, actor=actor, confirmation=trial, include_unused=True,
    )
    return updated
