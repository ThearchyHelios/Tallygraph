"""Recompute observation measures on scoped raw rows without executing metric templates."""

from __future__ import annotations

from typing import Any, Callable

from app.data.semantic_metrics import _format_col_ref
from app.db.models import DataSource
from app.monitoring.quality import DataQualityCheck, PeriodCalculation, ReconciliationSpec, _to_decimal
from app.semantics.measures import Measure


async def probe_measure(
    source: DataSource,
    spec: ReconciliationSpec,
    *,
    table_sql: str,
    period_sql: str,
    where_sql: str,
    calc: PeriodCalculation,
    checks: list[DataQualityCheck],
    run: Callable[..., Any],
) -> None:
    """Use aggregate components and a second reduction, preserving the original scope."""
    measure = Measure.from_dict(spec.measure or {})
    value = _format_col_ref(source, spec.fact_table, measure.column)
    aux = _format_col_ref(source, spec.fact_table, measure.auxiliary) if measure.auxiliary else None
    scoped = f"FROM {table_sql} WHERE {where_sql}"
    kind = measure.kind

    def fail(code: str, text: str) -> None:
        checks.append(DataQualityCheck(
            code=code, category="reconciliation", status="fail", blocking=True,
            issue_category="insufficient_data", period=calc.period, message=text,
        ))

    if kind == "last":
        # Two reductions via GROUP BY and a join, independent of the primary
        # ROW_NUMBER. Reject every tied snapshot, even prior to the last one.
        keys = [_format_col_ref(source, spec.fact_table, c) for c in spec.grain_columns if c != spec.period_column]
        if not keys:
            raise ValueError("请先为期末快照绑定业务对象。")
        dims = ", ".join(keys)
        join = " AND ".join(f"r.{k} = m.{k}" for k in keys)
        sql = (
            f"WITH snapshots AS (SELECT {dims}, {period_sql} AS stamp, MAX({value}) AS balance, COUNT(*) AS copies "
            f"{scoped} GROUP BY {dims}, {period_sql}), "
            f"latest AS (SELECT {dims}, MAX(stamp) AS cutoff, MAX(copies) AS max_count FROM snapshots GROUP BY {dims}) "
            f"SELECT SUM(r.balance), MAX(m.max_count), COUNT(*) - COUNT(r.balance) "
            f"FROM snapshots r JOIN latest m ON {join} AND r.stamp = m.cutoff"
        )
        _, rows = await run(source, sql)
        if rows and int(rows[0][1] or 0) > 1:
            fail("snapshot_tie", "同一对象同一日期存在多条快照，请核对日期和对象层级。")
        elif rows and rows[0][2]:
            fail("snapshot_missing", "部分对象的期末快照缺少数值。")
        else:
            calc.independent_value = _to_decimal(rows[0][0]) if rows else None
        return

    if kind == "distinct_count":
        sql = f"SELECT COUNT(*) FROM (SELECT {value} {scoped} AND {value} IS NOT NULL GROUP BY {value}) groups_counted"
    elif kind == "count":
        sql = f"SELECT SUM(CASE WHEN {value} IS NOT NULL THEN 1 ELSE 0 END) {scoped}"
    elif kind == "sum":
        sql = f"SELECT SUM({value}) {scoped}"
    elif kind == "average":
        sql = f"SELECT SUM({value}), COUNT({value}) {scoped}"
    else:
        base = f"SUM({value} * {aux})" if kind == "weighted_average" else f"SUM({value})"
        sql = f"SELECT {base}, SUM({aux}), MIN({aux}), COUNT(*) - COUNT({value}), COUNT(*) - COUNT({aux}) {scoped}"
    _, rows = await run(source, sql)
    if not rows:
        return
    row = rows[0]
    total = _to_decimal(row[0])
    if kind in ("sum", "count", "distinct_count"):
        calc.independent_value = total
        return
    if kind in ("weighted_average", "growth") and (row[3] or row[4]):
        fail("measure_missing", "本期存在未配对的数值或权重、对照值。")
        return
    if kind == "weighted_average" and row[2] is not None and _to_decimal(row[2]) < 0:
        fail("negative_weight", "请修正负权重后重新核验。")
        return
    denominator = _to_decimal(row[1])
    if total is None or denominator is None or denominator <= 0:
        fail("invalid_measure_base", "缺少有效数值或权重、对照总量不大于零，无法核验该统计期。")
        return
    calc.independent_value = ((total - denominator) * 100 if kind == "growth" else total) / denominator
