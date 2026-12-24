"""SQL-backed metric reconciliation, runtime SQL-risk corroboration & trust grading.

Pure data contracts, version fingerprinting, temporal hygiene, and static SQL risk inspection
live in `app.monitoring.quality` and are re-exported here for 100% backward compatibility.

Trust grading rules:
- Confirmed calculation errors (corroborated multi-row period-cap multiplication, corroborated
  cross-period loss contamination, join fan-out duplication, physical out-of-bounds, or
  independent/expected/dual-run mismatch) -> `trust_level="blocked_calc_error"`, `blocks_attribution=True`.
- Insufficient/incomparable data (missing data, unsettled period, missing sub-grain, zero
  denominator, missing loss scope, missing master data, caliber drift) ->
  `trust_level="blocked_insufficient_data"`, `blocks_attribution=True`.
- Clean run WITH independent verification (`reconcile_spec` independent num/den OR
  `expected_values` OR aligned `reference_metric`) -> `trust_level="verified_trusted"`.
- Clean run WITHOUT independent verification -> `trust_level="unverified_observational"`
  with an explicit non-blocking `unverified_no_independent_check` warning (never promoted to
  `verified_trusted`, and blocked for automated alerts when `require_verified_trust=True`).
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.data.engine import QueryLimits, run_query
from app.data.guard import check as guard_check
from app.data.semantic_metrics import (
    _date_bucket_expr,
    _format_col_ref,
    _format_table_ref,
    _sql_literal,
    _validate_column_identifier,
    compile_metric_sql,
)
from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.monitoring.quality import (
    DEFAULT_TOLERANCE_PP,
    DataQualityCheck,
    IntervalUnionResult,
    IssueCategory,
    MetricDefinitionSnapshot,
    PeriodCalculation,
    RatioCalcResult,
    ReconciliationReport,
    ReconciliationSpec,
    TrustLevel,
    _canonical_sha256,
    _parse_period_span,
    _round_dec,
    _to_decimal,
    parse_numeric_reference,
    parse_tolerance_pp,
    _utc_iso,
    assign_production_date,
    classify_issue_category,
    deduplicate_versioned_records,
    evaluate_period_comparability,
    inspect_sql_template_risks,
    merge_time_intervals,
    reconcile_ratio_values,
    snapshot_metric_definition,
)
from app.semantics.periods import invalid_assignment_day

__all__ = [
    "DEFAULT_TOLERANCE_PP",
    "DataQualityCheck",
    "IntervalUnionResult",
    "IssueCategory",
    "MetricDefinitionSnapshot",
    "PeriodCalculation",
    "RatioCalcResult",
    "ReconciliationReport",
    "ReconciliationSpec",
    "TrustLevel",
    "assign_production_date",
    "classify_issue_category",
    "deduplicate_versioned_records",
    "evaluate_period_comparability",
    "inspect_sql_template_risks",
    "merge_time_intervals",
    "reconcile_metric_periods",
    "reconcile_ratio_values",
    "snapshot_metric_definition",
]


def _build_scope_where(
    source: DataSource,
    table_name: str,
    scope: Mapping[str, Any],
    col_map: Mapping[str, str],
    *,
    table_alias: str = "",
) -> list[str]:
    parts: list[str] = []
    for k, v in scope.items():
        if v is None or v == "" or v == []:
            continue
        phys_col = col_map.get(k)
        if not phys_col:
            continue
        _validate_column_identifier(phys_col, field=f"reconcile_spec.{k}", allow_qualified=True)
        col_ref = f"{table_alias}.{phys_col}" if (table_alias and "." not in phys_col) else phys_col
        q_col = _format_col_ref(source, table_name, col_ref)
        vals = list(v) if isinstance(v, (list, tuple, set)) else [v]
        if len(vals) == 1:
            parts.append(f"{q_col} = {_sql_literal(vals[0], dialect=source.kind)}")
        else:
            in_s = ", ".join(_sql_literal(x, dialect=source.kind) for x in vals)
            parts.append(f"{q_col} IN ({in_s})")
    return parts


async def _run_readonly_probe(source: DataSource, sql: str) -> tuple[list[str], list[list[Any]]]:
    checked = guard_check(sql, readonly=True, dialect=source.kind, source_name=source.name)
    res = await run_query(source, checked, limits=QueryLimits(timeout_seconds=15, max_rows=500))
    return list(res.columns), [list(r) for r in res.rows]


def fact_period_source(source: DataSource, spec: ReconciliationSpec) -> tuple[str, str]:
    """Retain raw rows for independent probes. Assign dates via a partition
    rather than the metric SQL's grouped aggregates. Never splice user SQL.
    """
    table = _format_table_ref(source, spec.fact_table)
    plan = spec.period_assignment
    if plan is None or plan.strategy == "business_date":
        if plan and plan.column != spec.period_column:
            raise ValueError("Inconsistent business date binding")
        return table, _format_col_ref(source, spec.fact_table, spec.period_column)
    if tuple(plan.identity) != (spec.period_column, *[c for c in spec.grain_columns if c != spec.period_column]):
        raise ValueError("Inconsistent interval grain")
    meta = ((source.schema_cache or {}).get("tables") or {}).get(spec.fact_table) or {}
    if any(str(c.get("name") or "").lower() == "_al_period" for c in meta.get("columns") or []):
        raise ValueError("Reserved period alias conflicts with an existing column")
    if plan.calendar:
        # Check mapping cardinality independently of the metric's scalar subquery.
        cal = plan.calendar
        keys = [(plan.column, cal.source_day), *cal.scope]
        targets = [_format_col_ref(source, cal.table, c) for _, c in keys]
        selected = ", ".join(f"{c} AS k{i}" for i, c in enumerate(targets))
        join = " AND ".join(f"r.{_format_col_ref(source, spec.fact_table, k)} = m.k{i}"
                            for i, (k, _) in enumerate(keys))
        period = _format_col_ref(source, cal.table, cal.period)
        return (
            f"(SELECT r.*, m.assigned AS _al_period FROM {table} r LEFT JOIN "
            f"(SELECT {selected}, MIN({period}) AS assigned FROM {_format_table_ref(source, cal.table)} "
            f"GROUP BY {', '.join(targets)} HAVING COUNT(*) = 1) m ON {join})",
            "_al_period",
        )
    keys = ", ".join(_format_col_ref(source, spec.fact_table, c) for c in plan.identity)
    time_col = _format_col_ref(source, spec.fact_table, plan.column)
    op = "MIN" if plan.strategy == "interval_start" else "MAX"
    return (
        f"(SELECT raw_rows.*, SUBSTR(CAST({op}({time_col}) OVER (PARTITION BY {keys}) AS TEXT), "
        f"1, 10) AS _al_period FROM {table} raw_rows)",
        "_al_period",
    )


async def _probe_reconciliation_spec_for_period(
    source: DataSource,
    spec: ReconciliationSpec,
    *,
    period: str,
    grain: str,
    scope: Mapping[str, Any],
    calc: PeriodCalculation,
    checks: list[DataQualityCheck],
    missing_items: list[dict[str, Any]],
) -> dict[str, Any]:
    """Execute independent grain, completeness, deduction time-scope, master-data & ratio probes.

    Returns probe telemetry (`has_multi_row_per_entity`, `has_cross_period_deductions`,
    `join_fanout`) used to corroborate static SQL template risks into confirmed calculation errors.
    """
    telemetry: dict[str, Any] = {
        "has_multi_row_per_entity": False,
        "has_cross_period_deductions": False,
        "join_fanout": False,
        "independent_computed": False,
    }
    if not spec.fact_table or not spec.period_column:
        return telemetry

    _validate_column_identifier(spec.period_column, field="reconcile_spec.period_column", allow_qualified=True)
    q_fact, q_pcol = fact_period_source(source, spec)
    unaliased = q_fact + " period_rows" if q_fact.startswith("(") else q_fact
    p_bucket = _date_bucket_expr(q_pcol, grain, source.kind, temporal_kind="text")
    p_lit = _sql_literal(period, dialect=source.kind)

    fact_where = [f"{p_bucket} = {p_lit}"]
    if spec.valid_filter_sql:
        fact_where.append(f"({spec.valid_filter_sql})")
    fact_where.extend(_build_scope_where(source, spec.fact_table, scope, spec.scope_columns))
    where_sql = " AND ".join(fact_where)

    # 1) Fact row count & unique grain check
    if spec.grain_columns:
        for gc in spec.grain_columns:
            _validate_column_identifier(gc, field="reconcile_spec.grain_columns", allow_qualified=True)
        q_grain = [_format_col_ref(source, spec.fact_table, gc) for gc in spec.grain_columns]
        null_cond = " OR ".join(f"{c} IS NULL" for c in q_grain)
        # A corrupt date can move an entire interval out of the requested
        # bucket. Check unassignable rows within the same authorized scope.
        probe_where, invalid = where_sql, "1=0"
        assignment = spec.period_assignment
        if assignment and assignment.strategy == "business_date":
            invalid = invalid_assignment_day(q_pcol, source.kind)
            probe_where = " AND ".join([f"({fact_where[0]} OR ({invalid}))", *fact_where[1:]])
        elif assignment and assignment.identity:
            endpoint = _format_col_ref(source, spec.fact_table, assignment.column)
            origin = _format_col_ref(source, spec.fact_table, spec.period_column)
            invalid = invalid_assignment_day(origin, source.kind)
            if assignment.calendar:
                invalid += " OR " + invalid_assignment_day(q_pcol, source.kind, date_only=True)
            else:
                invalid += " OR " + invalid_assignment_day(endpoint, source.kind)
            if assignment.strategy == "interval_start":
                invalid += f" OR {q_pcol} <> SUBSTR(CAST({origin} AS TEXT), 1, 10)"
            probe_where = " AND ".join([f"({fact_where[0]} OR ({invalid}))", *fact_where[1:]])
        dup_sql = (
            f"SELECT COUNT(*) AS total_rows, "
            f"SUM(CASE WHEN {null_cond} THEN 1 ELSE 0 END) AS null_grain_rows, "
            f"SUM(CASE WHEN {invalid} THEN 1 ELSE 0 END) AS invalid_intervals "
            f"FROM {unaliased} WHERE {probe_where}"
        )
        _, rows = await _run_readonly_probe(source, dup_sql)
        total_rows = int(rows[0][0] or 0) if rows else 0
        null_grain_rows = int(rows[0][1] or 0) if rows else 0
        if rows and int(rows[0][2] or 0):
            checks.append(DataQualityCheck(
                code=("invalid_business_date" if assignment.strategy == "business_date" else
                      "calendar_mapping_conflict" if assignment.calendar else "interval_time_conflict"),
                category="granularity", status="fail", blocking=True,
                issue_category="insufficient_data", period=period,
                message=("当前范围内存在缺失或无效的统计日期，请修正后重新核对。" if assignment.strategy == "business_date"
                         else "来源日期缺少唯一有效的日历映射，请核对日期与范围。" if assignment.calendar
                         else f"核验 {period} 时发现当前对象有区间时间缺失、无效或与业务日期冲突，请核对归期依据。"),
                details={"invalid_rows": int(rows[0][2])},
            ))
            return telemetry

        grp_sql = (
            f"SELECT COUNT(*) FROM ("
            f"SELECT {', '.join(q_grain)} FROM {unaliased} WHERE {where_sql} "
            f"GROUP BY {', '.join(q_grain)}"
            f") _g"
        )
        _, g_rows = await _run_readonly_probe(source, grp_sql)
        unique_grain = int(g_rows[0][0] or 0) if g_rows else 0

        calc.row_count = total_rows
        calc.unique_grain_count = unique_grain

        if total_rows == 0:
            checks.append(
                DataQualityCheck(
                    code="no_data",
                    category="completeness",
                    status="fail",
                    blocking=True,
                    issue_category="insufficient_data",
                    period=period,
                    message=f"统计期 {period} 在事实表「{spec.fact_table}」中没有符合范围的有效记录。",
                )
            )
            missing_items.append({"period": period, "kind": "fact_rows", "detail": f"{spec.fact_table} 无记录"})
            return telemetry

        # Check if multiple rows exist per non-sub-grain entity (e.g. multiple shifts per line/day)
        entity_cols = [
            gc for gc in spec.grain_columns
            if gc != spec.sub_grain_column and gc != spec.period_column
        ]
        if entity_cols:
            q_ent = [_format_col_ref(source, spec.fact_table, ec) for ec in entity_cols]
            ent_sql = (
                f"SELECT MAX(cnt) FROM ("
                f"SELECT COUNT(*) AS cnt FROM {unaliased} WHERE {where_sql} "
                f"GROUP BY {', '.join(q_ent)}"
                f") _eg"
            )
            _, erows = await _run_readonly_probe(source, ent_sql)
            max_per_ent = int(erows[0][0] or 0) if erows and erows[0][0] is not None else 0
            if max_per_ent > 1:
                telemetry["has_multi_row_per_entity"] = True
        elif total_rows > 1:
            telemetry["has_multi_row_per_entity"] = True

        if null_grain_rows > 0:
            checks.append(
                DataQualityCheck(
                    code="missing_grain_key",
                    category="granularity",
                    status="fail",
                    blocking=True,
                    issue_category="insufficient_data",
                    period=period,
                    message=f"统计期 {period} 有 {null_grain_rows} 条记录缺少主键/粒度键（{', '.join(spec.grain_columns)}）。",
                    details={"null_grain_rows": null_grain_rows},
                )
            )

        if unique_grain < total_rows and not spec.measure:
            dup_cnt = total_rows - unique_grain
            if spec.allow_split_rows_in_grain and (spec.split_row_key_columns or spec.denominator_dedup_column):
                split_dup_detected = False
                split_unique = total_rows
                if spec.split_row_key_columns:
                    for sc_col in spec.split_row_key_columns:
                        _validate_column_identifier(sc_col, field="reconcile_spec.split_row_key_columns", allow_qualified=True)
                    q_split = [_format_col_ref(source, spec.fact_table, sc_col) for sc_col in spec.split_row_key_columns]
                    split_sql = (
                        f"SELECT COUNT(*) FROM ("
                        f"SELECT {', '.join(q_split)} FROM {unaliased} WHERE {where_sql} "
                        f"GROUP BY {', '.join(q_split)}"
                        f") _sg"
                    )
                    _, sg_rows = await _run_readonly_probe(source, split_sql)
                    split_unique = int(sg_rows[0][0] or 0) if sg_rows else 0
                    split_dup_detected = split_unique < total_rows
                if split_dup_detected:
                    s_dup_cnt = total_rows - split_unique
                    checks.append(
                        DataQualityCheck(
                            code="duplicate_grain_rows",
                            category="granularity",
                            status="fail",
                            blocking=True,
                            issue_category="verified_calc_error",
                            period=period,
                            message=(
                                f"统计期 {period} 事实表即使按拆行明细键（{', '.join(spec.split_row_key_columns)}）去重仍存在 {s_dup_cnt} 条重复记录"
                                f"（总行数 {total_rows} > 唯一明细键 {split_unique}），疑似重复灌数，已阻止归因。"
                            ),
                            details={
                                "total_rows": total_rows,
                                "unique_grain_count": unique_grain,
                                "unique_split_key_count": split_unique,
                                "duplicate_rows": s_dup_cnt,
                            },
                        )
                    )
                else:
                    checks.append(
                        DataQualityCheck(
                            code="split_grain_rows_deduped",
                            category="granularity",
                            status="pass",
                            blocking=False,
                            issue_category="ok",
                            period=period,
                            message=(
                                f"统计期 {period} 存在 {total_rows} 条拆行明细记录（归属 {unique_grain} 个标准粒度），"
                                "已通过明细键唯一性校验并将按粒度去重核算分母。"
                            ),
                            details={"total_rows": total_rows, "unique_grain_count": unique_grain},
                        )
                    )
            else:
                checks.append(
                    DataQualityCheck(
                        code="duplicate_grain_rows",
                        category="granularity",
                        status="fail",
                        blocking=True,
                        issue_category="verified_calc_error",
                        period=period,
                        message=(
                            f"统计期 {period} 事实表在声明粒度（{', '.join(spec.grain_columns)}）上存在 {dup_cnt} 条重复记录"
                            f"（总行数 {total_rows} > 唯一粒度 {unique_grain}），已阻止归因以防重复计算。"
                        ),
                        details={"total_rows": total_rows, "unique_grain_count": unique_grain, "duplicate_rows": dup_cnt},
                    )
                )
        elif unique_grain == total_rows:
            checks.append(
                DataQualityCheck(
                    code="grain_unique",
                    category="granularity",
                    status="pass",
                    blocking=False,
                    issue_category="ok",
                    period=period,
                    message=f"统计期 {period} 事实表粒度唯一（{unique_grain} 行）。",
                )
            )

    # 1b) Capacity ceiling consistency check within denominator deduplication grain (blocks conflicting 90 vs 120!)
    if spec.denominator_dedup_column and spec.denominator_dedup_grain:
        _validate_column_identifier(spec.denominator_dedup_column, field="reconcile_spec.denominator_dedup_column", allow_qualified=True)
        for dg_col in spec.denominator_dedup_grain:
            _validate_column_identifier(dg_col, field="reconcile_spec.denominator_dedup_grain", allow_qualified=True)
        q_dcap = _format_col_ref(source, spec.fact_table, spec.denominator_dedup_column)
        q_dgrp = [_format_col_ref(source, spec.fact_table, dg_col) for dg_col in spec.denominator_dedup_grain]
        cap_conf_sql = (
            f"SELECT COUNT(*) FROM ("
            f"SELECT {', '.join(q_dgrp)} FROM {unaliased} WHERE {where_sql} "
            f"GROUP BY {', '.join(q_dgrp)} "
            f"HAVING COUNT(DISTINCT {q_dcap}) > 1"
            f") _cc"
        )
        _, cc_rows = await _run_readonly_probe(source, cap_conf_sql)
        conf_cnt = int(cc_rows[0][0] or 0) if cc_rows else 0
        if conf_cnt > 0:
            checks.append(
                DataQualityCheck(
                    code="conflicting_grain_capacity",
                    category="granularity",
                    status="fail",
                    blocking=True,
                    issue_category="verified_calc_error",
                    period=period,
                    message=(
                        f"统计期 {period} 在去重粒度（{', '.join(spec.denominator_dedup_grain)}）内发现 {conf_cnt} 组相互冲突的"
                        f"分母上限值「{spec.denominator_dedup_column}」（相同粒度的上限不一致），已硬阻断归因。"
                    ),
                    details={"conflicting_grains": conf_cnt, "column": spec.denominator_dedup_column},
                )
            )

    # 2) Sub-grain coverage check
    if spec.sub_grain_column:
        _validate_column_identifier(spec.sub_grain_column, field="reconcile_spec.sub_grain_column", allow_qualified=True)
        q_sub = _format_col_ref(source, spec.fact_table, spec.sub_grain_column)
        sub_sql = f"SELECT DISTINCT {q_sub} FROM {unaliased} WHERE {where_sql} AND {q_sub} IS NOT NULL ORDER BY 1"
        _, s_rows = await _run_readonly_probe(source, sub_sql)
        observed = [str(r[0]).strip() for r in s_rows if r and r[0] is not None]
        calc.observed_sub_grains = observed
        if len(observed) > 1:
            telemetry["has_multi_row_per_entity"] = True
        if spec.expected_sub_grains:
            missing_subs = [s for s in spec.expected_sub_grains if s not in observed]
            if missing_subs:
                checks.append(
                    DataQualityCheck(
                        code="incomplete_period",
                        category="completeness",
                        status="fail",
                        blocking=True,
                        issue_category="insufficient_data",
                        period=period,
                        message=(
                            f"统计期 {period} 子周期覆盖不全：预期 {spec.expected_sub_grains}，"
                            f"实际仅收到 {observed}，缺失 {missing_subs}，暂停归因判断。"
                        ),
                        details={"expected": list(spec.expected_sub_grains), "observed": observed, "missing": missing_subs},
                    )
                )
                missing_items.append(
                    {"period": period, "kind": "sub_grain_missing", "missing": missing_subs, "observed": observed}
                )
            else:
                checks.append(
                    DataQualityCheck(
                        code="sub_grain_complete",
                        category="completeness",
                        status="pass",
                        blocking=False,
                        issue_category="ok",
                        period=period,
                        message=f"统计期 {period} 子周期覆盖完整（{len(observed)}/{len(spec.expected_sub_grains)}）。",
                    )
                )

    # 3) Positive required numeric columns on fact table
    for req_col in spec.fact_required_positive_columns:
        _validate_column_identifier(req_col, field="reconcile_spec.fact_required_positive_columns", allow_qualified=True)
        q_rc = _format_col_ref(source, spec.fact_table, req_col)
        pos_sql = (
            f"SELECT SUM(CASE WHEN {q_rc} IS NULL OR {q_rc} <= 0 THEN 1 ELSE 0 END) "
            f"FROM {unaliased} WHERE {where_sql}"
        )
        _, p_rows = await _run_readonly_probe(source, pos_sql)
        bad_cnt = int(p_rows[0][0] or 0) if p_rows else 0
        if bad_cnt > 0:
            checks.append(
                DataQualityCheck(
                    code="missing_required_parameter",
                    category="master_data",
                    status="fail",
                    blocking=True,
                    issue_category="insufficient_data",
                    period=period,
                    message=f"统计期 {period} 有 {bad_cnt} 条记录的必填正数参数「{req_col}」缺失或 <= 0。",
                    details={"column": req_col, "bad_rows": bad_cnt},
                )
            )
            missing_items.append({"period": period, "kind": "invalid_parameter", "column": req_col, "rows": bad_cnt})

    # 4) Master data join & required column check
    if spec.master_table and spec.master_join_columns:
        q_master = _format_table_ref(source, spec.master_table)
        on_parts: list[str] = []
        for f_col, m_col in spec.master_join_columns.items():
            _validate_column_identifier(f_col, field="reconcile_spec.master_join_columns")
            _validate_column_identifier(m_col, field="reconcile_spec.master_join_columns")
            on_parts.append(
                f"{_format_col_ref(source, spec.fact_table, f'f.{f_col}')} = "
                f"{_format_col_ref(source, spec.master_table, f'm.{m_col}')}"
            )
        f_where_aliased = [
            f"{_date_bucket_expr(f'f.{q_pcol}', grain, source.kind, temporal_kind='text')} = {p_lit}"
        ]
        if spec.valid_filter_sql:
            f_where_aliased.append(f"({spec.valid_filter_sql})")
        f_where_aliased.extend(_build_scope_where(source, spec.fact_table, scope, spec.scope_columns, table_alias="f"))

        req_conds = []
        for mc in spec.master_required_columns or list(spec.master_join_columns.values())[:1]:
            _validate_column_identifier(mc, field="reconcile_spec.master_required_columns")
            qm = _format_col_ref(source, spec.master_table, f"m.{mc}")
            req_conds.append(f"{qm} IS NULL OR {qm} <= 0")
        miss_expr = " OR ".join(req_conds) if req_conds else "1 = 0"
        m_sql = (
            f"SELECT COUNT(*) AS joined_rows, "
            f"SUM(CASE WHEN {miss_expr} THEN 1 ELSE 0 END) AS missing_master_rows "
            f"FROM {q_fact} f LEFT JOIN {q_master} m ON {' AND '.join(on_parts)} "
            f"WHERE {' AND '.join(f_where_aliased)}"
        )
        _, m_rows = await _run_readonly_probe(source, m_sql)
        joined_rows = int(m_rows[0][0] or 0) if m_rows else 0
        missing_master = int(m_rows[0][1] or 0) if m_rows else 0
        if calc.row_count is not None and joined_rows > calc.row_count:
            telemetry["join_fanout"] = True
            checks.append(
                DataQualityCheck(
                    code="join_fanout_detected",
                    category="granularity",
                    status="fail",
                    blocking=True,
                    issue_category="verified_calc_error",
                    period=period,
                    message=(
                        f"统计期 {period} 关联主数据表「{spec.master_table}」发生行数膨胀"
                        f"（关联前 {calc.row_count} 行 → 关联后 {joined_rows} 行），已阻止计算。"
                    ),
                    details={"before_rows": calc.row_count, "after_rows": joined_rows, "table": spec.master_table},
                )
            )
        if missing_master > 0:
            checks.append(
                DataQualityCheck(
                    code="missing_master_data",
                    category="master_data",
                    status="fail",
                    blocking=True,
                    issue_category="insufficient_data",
                    period=period,
                    message=f"统计期 {period} 有 {missing_master} 条记录缺少主数据「{spec.master_table}」必需字段（{', '.join(spec.master_required_columns)}）。",
                    details={"missing_rows": missing_master, "master_table": spec.master_table},
                )
            )
            missing_items.append({"period": period, "kind": "missing_master_data", "table": spec.master_table, "rows": missing_master})

    # 5) Deduction / loss table time-scope consistency check (`missing_loss_scope`) & default factor check
    deduction_val: Decimal | None = None
    if spec.deduction_table:
        q_ded = _format_table_ref(source, spec.deduction_table)
        ded_scope_map = spec.deduction_scope_columns or spec.scope_columns
        ded_scope_where = _build_scope_where(source, spec.deduction_table, scope, ded_scope_map, table_alias="b")
        if not spec.deduction_period_column:
            checks.append(
                DataQualityCheck(
                    code="missing_loss_scope",
                    category="time_scope_consistency",
                    status="fail",
                    blocking=True,
                    issue_category="insufficient_data",
                    period=period,
                    message=(
                        f"扣减表「{spec.deduction_table}」未声明时间归属列（deduction_period_column），"
                        "无法保证跨期隔离，禁止通过平均分摊修补。"
                    ),
                    details={"deduction_table": spec.deduction_table},
                )
            )
            missing_items.append({"period": period, "kind": "missing_loss_scope", "table": spec.deduction_table})
        else:
            _validate_column_identifier(spec.deduction_period_column, field="reconcile_spec.deduction_period_column")
            q_dp = _format_col_ref(source, spec.deduction_table, f"b.{spec.deduction_period_column}")
            null_where = " AND ".join([f"{q_dp} IS NULL", *ded_scope_where]) if ded_scope_where else f"{q_dp} IS NULL"
            _, null_d_rows = await _run_readonly_probe(source, f"SELECT COUNT(*) FROM {q_ded} b WHERE {null_where}")
            null_loss_cnt = int(null_d_rows[0][0] or 0) if null_d_rows else 0
            if null_loss_cnt > 0:
                checks.append(
                    DataQualityCheck(
                        code="missing_loss_scope",
                        category="time_scope_consistency",
                        status="fail",
                        blocking=True,
                        issue_category="insufficient_data",
                        period=period,
                        message=(
                            f"扣减表「{spec.deduction_table}」在当前范围内存在 {null_loss_cnt} 条缺少业务日期的记录，"
                            "返回 missing_loss_scope，不通过平均分摊修补。"
                        ),
                        details={"null_period_rows": null_loss_cnt, "deduction_table": spec.deduction_table},
                    )
                )
                missing_items.append({"period": period, "kind": "missing_loss_scope", "rows": null_loss_cnt})

            dp_bucket = _date_bucket_expr(q_dp, grain, source.kind, temporal_kind="text")
            # Check if other-period deduction rows exist for the same scope (corroborates unscoped CTE risk)
            other_where = [f"{dp_bucket} <> {p_lit}", *ded_scope_where]
            _, other_d_rows = await _run_readonly_probe(
                source, f"SELECT COUNT(*) FROM {q_ded} b WHERE {' AND '.join(other_where)}"
            )
            if other_d_rows and int(other_d_rows[0][0] or 0) > 0:
                telemetry["has_cross_period_deductions"] = True

            ded_where_all = [f"{dp_bucket} = {p_lit}", *ded_scope_where]
            join_cf = ""
            if spec.factor_lookup_table and spec.factor_lookup_deduction_key and spec.factor_lookup_key:
                _validate_column_identifier(spec.factor_lookup_deduction_key, field="reconcile_spec.factor_lookup_deduction_key")
                _validate_column_identifier(spec.factor_lookup_key, field="reconcile_spec.factor_lookup_key")
                q_cf = _format_table_ref(source, spec.factor_lookup_table)
                q_b_fk = _format_col_ref(source, spec.deduction_table, f"b.{spec.factor_lookup_deduction_key}")
                q_cf_k = _format_col_ref(source, spec.factor_lookup_table, f"cf.{spec.factor_lookup_key}")
                join_cf = f" LEFT JOIN {q_cf} cf ON {q_cf_k} = {q_b_fk}"
                q_cf_val = (
                    _format_col_ref(source, spec.factor_lookup_table, f"cf.{spec.factor_lookup_value_column}")
                    if spec.factor_lookup_value_column
                    else q_cf_k
                )
                fb_sql = (
                    f"SELECT SUM(CASE WHEN {q_cf_val} IS NULL THEN 1 ELSE 0 END) "
                    f"FROM {q_ded} b{join_cf} WHERE {' AND '.join(ded_where_all)}"
                )
                _, fb_rows = await _run_readonly_probe(source, fb_sql)
                fb_cnt = int(fb_rows[0][0] or 0) if fb_rows else 0
                calc.default_fallback_rows = fb_cnt
                if fb_cnt > 0:
                    checks.append(
                        DataQualityCheck(
                            code="default_factor_applied",
                            category="master_data",
                            status="warn",
                            blocking=False,
                            issue_category="unverified_warning",
                            period=period,
                            message=(
                                f"统计期 {period} 有 {fb_cnt} 条扣减记录在「{spec.factor_lookup_table}」中缺少折算系数，"
                                f"已触发默认兜底系数（{spec.factor_default_value}），需业务核实。"
                            ),
                            details={"fallback_rows": fb_cnt, "default_value": spec.factor_default_value},
                        )
                    )

            if spec.deduction_amount_sql:
                amt_sql = f"SELECT COALESCE({spec.deduction_amount_sql}, 0) FROM {q_ded} b{join_cf} WHERE {' AND '.join(ded_where_all)}"
                _, amt_rows = await _run_readonly_probe(source, amt_sql)
                deduction_val = _to_decimal(amt_rows[0][0]) if amt_rows else Decimal("0")
                calc.deduction = deduction_val

    if spec.measure:
        from app.monitoring.measure_probe import probe_measure
        await probe_measure(
            source, spec, table_sql=unaliased, period_sql=q_pcol, where_sql=where_sql,
            calc=calc, checks=checks, run=_run_readonly_probe,
        )
        telemetry["independent_computed"] = calc.independent_value is not None
        return telemetry

    # 6) Independent numerator & denominator SQL calculation
    if spec.numerator_sql and spec.denominator_sql:
        m_join = ""
        fact_alias = "f"
        if spec.master_table and spec.master_join_columns:
            q_master = _format_table_ref(source, spec.master_table)
            on_parts = [
                f"{_format_col_ref(source, spec.fact_table, f'f.{fc}')} = "
                f"{_format_col_ref(source, spec.master_table, f'm.{mc}')}"
                for fc, mc in spec.master_join_columns.items()
            ]
            m_join = f" LEFT JOIN {q_master} m ON {' AND '.join(on_parts)}"
        f_where_ind = [
            f"{_date_bucket_expr(f'{fact_alias}.{q_pcol}', grain, source.kind, temporal_kind='text')} = {p_lit}"
        ]
        if spec.valid_filter_sql:
            f_where_ind.append(f"({spec.valid_filter_sql})")
        f_where_ind.extend(_build_scope_where(source, spec.fact_table, scope, spec.scope_columns, table_alias=fact_alias))

        if spec.denominator_dedup_column and spec.denominator_dedup_grain:
            _validate_column_identifier(spec.denominator_dedup_column, field="reconcile_spec.denominator_dedup_column", allow_qualified=True)
            for dg_col in spec.denominator_dedup_grain:
                _validate_column_identifier(dg_col, field="reconcile_spec.denominator_dedup_grain", allow_qualified=True)
            q_dcap_f = _format_col_ref(source, spec.fact_table, f"{fact_alias}.{spec.denominator_dedup_column}")
            q_dgrp_f = [_format_col_ref(source, spec.fact_table, f"{fact_alias}.{dg_col}") for dg_col in spec.denominator_dedup_grain]
            num_only_sql = (
                f"SELECT ({spec.numerator_sql}) AS _num "
                f"FROM {q_fact} {fact_alias}{m_join} WHERE {' AND '.join(f_where_ind)}"
            )
            den_dedup_sql = (
                f"SELECT SUM(_g_den) AS _den FROM ("
                f"SELECT MAX({q_dcap_f}) AS _g_den "
                f"FROM {q_fact} {fact_alias}{m_join} WHERE {' AND '.join(f_where_ind)} "
                f"GROUP BY {', '.join(q_dgrp_f)}"
                f") _dd"
            )
            _, num_rows = await _run_readonly_probe(source, num_only_sql)
            _, den_rows = await _run_readonly_probe(source, den_dedup_sql)
            nd_rows = [[
                num_rows[0][0] if num_rows else None,
                den_rows[0][0] if den_rows else None,
            ]]
        else:
            nd_sql = (
                f"SELECT ({spec.numerator_sql}) AS _num, ({spec.denominator_sql}) AS _den "
                f"FROM {q_fact} {fact_alias}{m_join} WHERE {' AND '.join(f_where_ind)}"
            )
            _, nd_rows = await _run_readonly_probe(source, nd_sql)
        if nd_rows:
            raw_num = _to_decimal(nd_rows[0][0])
            raw_den = _to_decimal(nd_rows[0][1])
            net_num = (raw_num - deduction_val) if (raw_num is not None and deduction_val is not None) else raw_num
            calc.gross_numerator = raw_num
            calc.numerator = net_num
            calc.denominator = raw_den
            ratio_res = reconcile_ratio_values(
                net_num,
                raw_den,
                scale=spec.scale,
                physical_bounds=spec.physical_bounds,
                period=period,
            )
            calc.independent_value = ratio_res.value
            telemetry["independent_computed"] = ratio_res.value is not None
            for issue in ratio_res.issues:
                checks.append(issue)

    return telemetry


async def _probe_metric_table_multi_row(
    metric: SemanticMetric,
    source: DataSource,
    *,
    period: str,
    grain: str,
    scope: Mapping[str, Any],
) -> bool:
    """Lightweight read-only check: does `metric.table_name` have >1 row per entity in `period`?"""
    tbl = str(getattr(metric, "table_name", "") or "").strip()
    raw_dcol = str(getattr(metric, "date_column", "") or "").strip()
    if not tbl or not raw_dcol:
        return False
    dcol = raw_dcol.rsplit(".", 1)[-1]
    try:
        _validate_column_identifier(dcol, field="metric.date_column")
        q_tbl = _format_table_ref(source, tbl)
        q_dc = _format_col_ref(source, tbl, dcol)
        p_bucket = _date_bucket_expr(q_dc, grain, source.kind, temporal_kind="text")
        p_lit = _sql_literal(period, dialect=source.kind)
        dim_col_map: dict[str, str] = {}
        entity_cols: list[str] = []
        for d in metric.dimensions or []:
            if isinstance(d, Mapping) and d.get("key") and d.get("column"):
                bare = str(d["column"]).rsplit(".", 1)[-1]
                dim_col_map[str(d["key"])] = bare
                if d.get("entity_key"):
                    entity_cols.append(bare)
        where_parts = [f"{p_bucket} = {p_lit}", *_build_scope_where(source, tbl, scope, dim_col_map)]
        if entity_cols:
            q_ents = [_format_col_ref(source, tbl, c) for c in dict.fromkeys(entity_cols)]
            sql = (
                f"SELECT MAX(cnt) FROM ("
                f"SELECT COUNT(*) AS cnt FROM {q_tbl} WHERE {' AND '.join(where_parts)} "
                f"GROUP BY {', '.join(q_ents)}"
                f") _m"
            )
        else:
            sql = f"SELECT COUNT(*) FROM {q_tbl} WHERE {' AND '.join(where_parts)}"
        _, rows = await _run_readonly_probe(source, sql)
        return bool(rows and rows[0][0] is not None and int(rows[0][0]) > 1)
    except Exception:  # noqa: BLE001
        return False


async def _query_metric_single_period(
    metric: SemanticMetric,
    source: DataSource,
    *,
    period: str,
    grain: str,
    scope: Mapping[str, Any],
    entities: Sequence[Any],
    include_text_timestamps: bool = False,
) -> tuple[Decimal | None, str]:
    """Query a SemanticMetric for one period using the platform's deterministic compiler."""
    d_start, d_end = _parse_period_span(period, grain)
    d_from = d_start.isoformat() if d_start else period
    d_to = d_end.isoformat() if d_end else period
    sql, _ = compile_metric_sql(
        metric,
        source=source,
        entities=entities,
        date_from=d_from,
        date_to=d_to,
        include_text_timestamps=include_text_timestamps,
        group_by_date=True,
        time_grain=grain,
        filters=scope or None,
        limit=50,
    )
    res = await run_query(source, sql, limits=QueryLimits(timeout_seconds=15, max_rows=50))
    for r in res.rows or []:
        if r and r[0] is not None and str(r[0]).strip() == period:
            return _to_decimal(r[-1]), sql
    return None, sql


async def reconcile_metric_periods(
    session: AsyncSession,
    *,
    metric: SemanticMetric,
    source: DataSource,
    base_period: str,
    target_period: str,
    scope: Mapping[str, Any] | None = None,
    time_grain: str | None = None,
    timezone_name: str = "Asia/Shanghai",
    as_of_date: date | str | None = None,
    tolerance_pp: Decimal | float | str = DEFAULT_TOLERANCE_PP,
    expected_values: Mapping[str, Any] | None = None,
    expected_source: str = "",
    reference_metric: SemanticMetric | None = None,
    reference_source: DataSource | None = None,
    reconcile_spec: ReconciliationSpec | Mapping[str, Any] | None = None,
    calendar_tags: Mapping[str, str] | None = None,
    base_definition_hash: str | None = None,
    physical_bounds: tuple[float, float] | None = None,
    entities: Sequence[Any] = (),
    include_text_timestamps: bool = False,
) -> ReconciliationReport:
    """Execute full trusted calculation, SQL-risk corroboration & data quality gates."""
    eff_grain = (time_grain or getattr(metric, "default_time_grain", None) or "day").strip().lower()
    if eff_grain in ("", "none", "hour", "year"):
        eff_grain = "day"
    eff_scope = dict(scope or {})
    tol = parse_tolerance_pp(tolerance_pp, default=DEFAULT_TOLERANCE_PP)

    spec_obj: ReconciliationSpec | None = None
    if isinstance(reconcile_spec, ReconciliationSpec):
        spec_obj = reconcile_spec
    elif isinstance(reconcile_spec, Mapping) and reconcile_spec.get("fact_table"):
        spec_obj = ReconciliationSpec.from_mapping(reconcile_spec)

    # 1. Snapshot metric version & definition fingerprint
    snap = snapshot_metric_definition(metric, entities=entities, timezone_name=timezone_name)
    checks: list[DataQualityCheck] = []
    missing_items: list[dict[str, Any]] = []
    discrepancies: list[dict[str, Any]] = []

    if str(getattr(metric, "status", "enabled") or "enabled") != "enabled":
        checks.append(
            DataQualityCheck(
                code="metric_not_enabled",
                category="caliber_definition",
                status="fail",
                blocking=True,
                issue_category="comparability_conflict",
                message=f"语义指标「{metric.key}」当前状态为「{metric.status}」，非已启用口径。",
            )
        )

    static_sql_risks: list[DataQualityCheck] = []
    if getattr(metric, "sql_template", None):
        static_sql_risks = inspect_sql_template_risks(
            str(metric.sql_template),
            date_column=str(getattr(metric, "date_column", "") or ""),
            dialect=source.kind,
            unit=snap.unit,
        )
        checks.extend(static_sql_risks)

    # 2. Comparability & settlement checks
    checks.extend(
        evaluate_period_comparability(
            base_period,
            target_period,
            grain=eff_grain,
            as_of_date=as_of_date,
            base_definition_hash=base_definition_hash,
            target_definition_hash=snap.definition_hash,
            base_timezone=timezone_name,
            target_timezone=timezone_name,
            calendar_tags=calendar_tags,
        )
    )

    # 3. Query system metric values for base & target
    base_calc = PeriodCalculation(period=base_period, unit=snap.unit, percentage_only=bool(spec_obj and spec_obj.percentage_only))
    target_calc = PeriodCalculation(period=target_period, unit=snap.unit, percentage_only=bool(spec_obj and spec_obj.percentage_only))

    if str(base_period).strip() != str(target_period).strip():
        base_calc.value, base_calc.sql = await _query_metric_single_period(
            metric, source, period=base_period, grain=eff_grain, scope=eff_scope, entities=entities,
            include_text_timestamps=include_text_timestamps,
        )
        target_calc.value, target_calc.sql = await _query_metric_single_period(
            metric, source, period=target_period, grain=eff_grain, scope=eff_scope, entities=entities,
            include_text_timestamps=include_text_timestamps,
        )

    for label, calc in (("基期", base_calc), ("目标期", target_calc)):
        if calc.value is None:
            checks.append(
                DataQualityCheck(
                    code="no_data",
                    category="completeness",
                    status="fail",
                    blocking=True,
                    issue_category="insufficient_data",
                    period=calc.period,
                    message=f"{label}（{calc.period}）未查询到有效指标值（可能缺数、尚未登记或分母为零）。",
                )
            )
            missing_items.append({"period": calc.period, "kind": "metric_value_missing", "metric_key": metric.key})

    difference_unit = "个百分点" if "%" in snap.unit else snap.unit
    # 4. Physical bounds check
    eff_bounds = physical_bounds
    if eff_bounds is None and spec_obj is not None:
        eff_bounds = spec_obj.physical_bounds
    if eff_bounds is not None:
        lo_b, hi_b = Decimal(str(eff_bounds[0])), Decimal(str(eff_bounds[1]))
        for label, calc in (("基期", base_calc), ("目标期", target_calc)):
            if calc.value is not None and (calc.value < lo_b or calc.value > hi_b):
                checks.append(
                    DataQualityCheck(
                        code="physical_out_of_bounds",
                        category="reconciliation",
                        status="fail",
                        blocking=True,
                        issue_category="verified_calc_error",
                        period=calc.period,
                        message=(
                            f"{label}（{calc.period}）指标值 {_round_dec(calc.value)}{snap.unit} "
                            f"超出物理合理区间 [{lo_b}, {hi_b}]，已阻止归因。"
                        ),
                        details={"value": _round_dec(calc.value, "0.0001"), "bounds": [str(lo_b), str(hi_b)]},
                    )
                )

    if spec_obj is not None and spec_obj.percentage_only:
        checks.append(
            DataQualityCheck(
                code="percentage_only_unreconciled",
                category="reconciliation",
                status="warn",
                blocking=False,
                issue_category="unverified_warning",
                message="当前来源仅提供预计算百分比，缺少独立分子与分母；仅支持已确认粒度的读数对比，禁止加权汇总或损失贡献反推。",
            )
        )

    # 5. Declarative independent spec probes + telemetry for SQL risk corroboration
    has_spec_verification = False
    period_telemetry: dict[str, dict[str, Any]] = {}
    if spec_obj is not None and str(base_period).strip() != str(target_period).strip():
        spec_reconciled_periods = 0
        for calc in (base_calc, target_calc):
            tele = await _probe_reconciliation_spec_for_period(
                source,
                spec_obj,
                period=calc.period,
                grain=eff_grain,
                scope=eff_scope,
                calc=calc,
                checks=checks,
                missing_items=missing_items,
            )
            period_telemetry[calc.period] = tele
            if calc.value is not None and calc.independent_value is not None:
                raw_diff = calc.value - calc.independent_value
                diff_pp = raw_diff * Decimal("100") if spec_obj.scale == "ratio" else raw_diff
                calc.diff_from_independent_pp = diff_pp
                # Absorb IEEE-754 float64 dust (~1e-14 on repeating fractions like 130/180) under exact tol=0
                eff_ind_tol = tol if tol > 0 else Decimal("0.000001")
                if abs(diff_pp) > eff_ind_tol:
                    calc.reconciled = False
                    discrepancies.append(
                        {
                            "period": calc.period,
                            "kind": "system_vs_independent",
                            "system_value": _round_dec(calc.value, "0.0001"),
                            "independent_value": _round_dec(calc.independent_value, "0.0001"),
                            "diff_pp": _round_dec(diff_pp, "0.0001"),
                            "tolerance_pp": str(tol),
                        }
                    )
                    checks.append(
                        DataQualityCheck(
                            code="reconciliation_mismatch",
                            category="reconciliation",
                            status="fail",
                            blocking=True,
                            issue_category="verified_calc_error",
                            period=calc.period,
                            message=(
                                f"统计期 {calc.period} 系统计算值 {_round_dec(calc.value)} 与独立复算值 "
                                f"{_round_dec(calc.independent_value)} 偏差 {_round_dec(diff_pp)} {difference_unit}"
                                f"（容差 {tol}），已阻止归因。"
                            ),
                            details=discrepancies[-1],
                        )
                    )
                else:
                    calc.reconciled = True
                    spec_reconciled_periods += 1
                    checks.append(
                        DataQualityCheck(
                            code="independent_reconciled",
                            category="reconciliation",
                            status="pass",
                            blocking=False,
                            issue_category="ok",
                            period=calc.period,
                            message=(
                                f"统计期 {calc.period} 独立复算一致（系统 {_round_dec(calc.value)} vs "
                                f"复算 {_round_dec(calc.independent_value)}，差额 {_round_dec(diff_pp)} {difference_unit}）。"
                            ),
                        )
                    )
        has_spec_verification = spec_reconciled_periods == 2

    # 5b. Escalate static SQL template risks into hard `verified_calc_error` blockers when
    # corroborated by actual multi-row entity data or cross-period auxiliary records!
    risk_codes = {c.code for c in static_sql_risks}
    if "template_unscoped_aux_cte" in risk_codes and str(base_period).strip() != str(target_period).strip():
        for calc in (base_calc, target_calc):
            tele = period_telemetry.get(calc.period)
            if tele and (tele.get("has_cross_period_deductions") or tele.get("has_multi_row_per_entity")):
                checks.append(
                    DataQualityCheck(
                        code="verified_cross_period_loss_contamination",
                        category="time_scope_consistency",
                        status="fail",
                        blocking=True,
                        issue_category="verified_calc_error",
                        period=calc.period,
                        message=(
                            f"统计期 {calc.period} 实测存在跨期调整记录或多行关联放大，且辅助汇总 CTE 缺少日期约束，"
                            "已确认存在跨期数据混入/重复扣减错误，硬阻断正式归因与自动告警。"
                        ),
                    )
                )

    # 6. Dual-run comparison against candidate / reference SemanticMetric
    ref_key: str | None = None
    has_ref_verification = False
    if reference_metric is not None and str(base_period).strip() != str(target_period).strip():
        ref_key = reference_metric.key
        ref_src = reference_source or source
        ref_aligned = 0
        for calc in (base_calc, target_calc):
            ref_val, _ = await _query_metric_single_period(
                reference_metric, ref_src, period=calc.period, grain=eff_grain, scope=eff_scope, entities=entities,
                include_text_timestamps=include_text_timestamps,
            )
            calc.reference_value = ref_val
            if calc.value is not None and ref_val is not None:
                diff_ref = calc.value - ref_val
                calc.diff_from_reference_pp = diff_ref
                if abs(diff_ref) > tol:
                    discrepancies.append(
                        {
                            "period": calc.period,
                            "kind": "dual_run_mismatch",
                            "primary_metric": metric.key,
                            "reference_metric": reference_metric.key,
                            "primary_value": _round_dec(calc.value, "0.0001"),
                            "reference_value": _round_dec(ref_val, "0.0001"),
                            "diff_pp": _round_dec(diff_ref, "0.0001"),
                            "tolerance_pp": str(tol),
                        }
                    )
                    checks.append(
                        DataQualityCheck(
                            code="dual_run_mismatch",
                            category="reconciliation",
                            status="fail",
                            blocking=True,
                            issue_category="verified_calc_error",
                            period=calc.period,
                            message=(
                                f"统计期 {calc.period} 对账不一致，主指标「{metric.key}」={_round_dec(calc.value)}，"
                                f"对照指标「{reference_metric.key}」={_round_dec(ref_val)}，"
                                f"差额 {_round_dec(diff_ref)} {difference_unit}（容差 {tol} {difference_unit}）。"
                            ),
                            details=discrepancies[-1],
                        )
                    )
                else:
                    ref_aligned += 1
                    checks.append(
                        DataQualityCheck(
                            code="dual_run_aligned",
                            category="reconciliation",
                            status="pass",
                            blocking=False,
                            issue_category="ok",
                            period=calc.period,
                            message=(
                                f"统计期 {calc.period} 对账一致，主指标「{metric.key}」={_round_dec(calc.value)}，"
                                f"对照指标「{reference_metric.key}」={_round_dec(ref_val)}。"
                            ),
                        )
                    )
            elif ref_val is None:
                missing_items.append({"period": calc.period, "kind": "reference_metric_missing", "metric_key": reference_metric.key})
        has_ref_verification = ref_aligned == 2

    # 7. Independent user/report expected value check (strictly distinguishes empty, 0, valid %, and invalid!)
    has_expected_verification = False
    if expected_values:
        raw_base_exp = expected_values.get("base") if "base" in expected_values else expected_values.get(base_period)
        raw_target_exp = expected_values.get("target") if "target" in expected_values else expected_values.get(target_period)
        exp_pairs = [
            (base_calc, parse_numeric_reference(raw_base_exp, unit=snap.unit, field=f"expected_values[{base_period}]")),
            (target_calc, parse_numeric_reference(raw_target_exp, unit=snap.unit, field=f"expected_values[{target_period}]")),
        ]
        exp_aligned = 0
        for calc, ev in exp_pairs:
            if ev is None:
                continue
            calc.expected_value = ev
            if calc.value is None:
                calc.reconciled = False
                continue
            diff_e = calc.value - ev
            calc.diff_from_expected_pp = diff_e
            if abs(diff_e) > tol:
                calc.reconciled = False
                discrepancies.append(
                    {
                        "period": calc.period,
                        "kind": "expected_value_mismatch",
                        "system_value": _round_dec(calc.value, "0.0001"),
                        "expected_value": str(ev),
                        "expected_source": expected_source or "manual",
                        "diff_pp": _round_dec(diff_e, "0.0001"),
                        "tolerance_pp": str(tol),
                    }
                )
                checks.append(
                    DataQualityCheck(
                        code="reconciliation_mismatch",
                        category="reconciliation",
                        status="fail",
                        blocking=True,
                        issue_category="verified_calc_error",
                        period=calc.period,
                        message=(
                            f"统计期 {calc.period} 系统值 {_round_dec(calc.value)} 与外部期望值 {_round_dec(ev)} "
                            f"相差 {_round_dec(diff_e)} {difference_unit}（容差 {tol} {difference_unit}），主指标未对齐已停在检查阶段。"
                        ),
                        details=discrepancies[-1],
                    )
                )
            else:
                if calc.reconciled is not False:
                    calc.reconciled = True
                exp_aligned += 1
                checks.append(
                    DataQualityCheck(
                        code="expected_value_aligned",
                        category="reconciliation",
                        status="pass",
                        blocking=False,
                        issue_category="ok",
                        period=calc.period,
                        message=(
                            f"统计期 {calc.period} 已与外部期望值对齐（系统 {_round_dec(calc.value)} vs "
                            f"期望 {_round_dec(ev)}，差额 {_round_dec(diff_e)} {difference_unit}）。"
                        ),
                    )
                )
        has_expected_verification = exp_aligned == 2

    # Only a period-dependent denominator that lacks independent confirmation
    # needs this additional guard. An additive fee per row is legitimate.
    if "template_row_multiplied_period_cap" in risk_codes and not (
        has_spec_verification or has_ref_verification or has_expected_verification
    ) and base_period != target_period:
        for calc in (base_calc, target_calc):
            tele = period_telemetry.get(calc.period)
            multi_row = bool(tele and tele.get("has_multi_row_per_entity"))
            if tele is None:
                multi_row = await _probe_metric_table_multi_row(
                    metric, source, period=calc.period, grain=eff_grain, scope=eff_scope
                )
            if multi_row:
                checks.append(
                    DataQualityCheck(
                        code="verified_row_multiplied_period_cap",
                        category="caliber_definition",
                        status="fail",
                        blocking=True,
                        issue_category="verified_calc_error",
                        period=calc.period,
                        message=(
                            f"统计期 {calc.period} 实测同一对象存在多条明细行，且 SQL 模板在 SUM 函数中直接乘以 "
                            "{{period_days}}，周期分母存在重复累计风险。请独立核对后再进行归因。"
                        ),
                    )
                )

    # 8. Trust Grading & Blocking Rollup
    independently_verified = bool(
        (has_spec_verification or has_ref_verification or has_expected_verification)
        and not any(c.blocking and c.status == "fail" for c in checks)
        and not (spec_obj is not None and spec_obj.percentage_only)
    )
    has_blocking_fail = any(c.blocking and c.status == "fail" for c in checks)
    has_calc_error_blocker = any(
        c.blocking and c.status == "fail" and c.resolved_issue_category == "verified_calc_error"
        for c in checks
    )

    if not has_blocking_fail and not independently_verified:
        checks.append(
            DataQualityCheck(
                code="unverified_no_independent_check",
                category="reconciliation",
                status="warn",
                blocking=False,
                issue_category="unverified_warning",
                message=(
                    "本次计算未提供独立复算、对照指标核验或外部报表期望值。"
                    "当前标记为「未独立复算（观测级）」，不可直接视为已验证可信口径用于自动告警。"
                ),
            )
        )

    if has_calc_error_blocker:
        trust_level: TrustLevel = "blocked_calc_error"
    elif has_blocking_fail:
        trust_level = "blocked_insufficient_data"
    elif independently_verified:
        trust_level = "verified_trusted"
    else:
        trust_level = "unverified_observational"

    has_warn = any(c.status == "warn" or (c.status == "fail" and not c.blocking) for c in checks)
    quality_status: Literal["passed", "passed_with_warnings", "blocked"] = (
        "blocked" if has_blocking_fail else ("passed_with_warnings" if has_warn else "passed")
    )

    comp_checks = [c for c in checks if c.category in ("comparability", "caliber_definition", "completeness")]
    if any(c.blocking and c.status == "fail" for c in comp_checks):
        comp_verdict: Literal["comparable", "conditional", "incomparable"] = "incomparable"
    elif any(c.status in ("warn", "unknown") for c in comp_checks):
        comp_verdict = "conditional"
    else:
        comp_verdict = "comparable"

    delta_val = (
        (target_calc.value - base_calc.value)
        if (base_calc.value is not None and target_calc.value is not None)
        else None
    )

    return ReconciliationReport(
        metric_key=metric.key,
        metric_name=metric.name,
        unit=snap.unit,
        time_grain=eff_grain,
        timezone=timezone_name,
        scope=eff_scope,
        base_period=base_period,
        target_period=target_period,
        definition_snapshot=snap,
        base=base_calc,
        target=target_calc,
        delta=delta_val,
        tolerance_pp=tol,
        expected_source=expected_source,
        reference_metric_key=ref_key,
        quality_status=quality_status,
        blocks_attribution=has_blocking_fail,
        comparability_verdict=comp_verdict,
        checks=checks,
        missing_items=missing_items,
        discrepancies=discrepancies,
        trust_level=trust_level,
        independently_verified=independently_verified,
    )
