"""Explicit non-ratio field bindings for observation-based metrics."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict
from typing import Any, get_args
import re

from app.semantics.measures import Measure, MetricGrain
from app.semantics.operators import PERIOD_ALIASES
from app.semantics.periods import CalendarBinding, PeriodAssignment, blocking_issue


def measure_from_roles(roles: Mapping[str, Any]) -> Measure:
    return Measure(roles["metric_kind"], roles.get("numerator_column") or "", roles.get("denominator_column"))


def validate_measure_roles(roles: dict[str, Any], tables: Mapping[str, Sequence[str]]) -> None:
    measure = measure_from_roles(roles)
    if roles["metric_grain"] not in get_args(MetricGrain):
        raise ValueError("请选择按日、周或月统计")
    default_unit = {"count": "个", "distinct_count": "个", "growth": "%"}.get(measure.kind)
    unit = roles["metric_unit"] or default_unit
    if not unit or not unit.isprintable() or len(unit) > 32:
        raise ValueError("请填写度量单位，最多 32 个字符")
    if measure.kind == "growth" and unit != "%":
        raise ValueError("增长率使用百分比单位")
    roles["metric_unit"] = unit
    if any(roles.get(k) for k in (
        "denominator_is_capacity_ceiling", "denominator_day_column", "intermediate_column",
        "start_ts_column", "end_ts_column",
    )):
        raise ValueError("当前类型仅按来源日期或日历统计，请移除比率或区间专用字段")
    fact = roles.get("fact_table_name") or ""
    date_col = roles.get("date_column")
    dims = measure_dimensions(roles)
    if not roles.get("object_column") or not date_col:
        raise ValueError("请指定统计日期与业务对象")
    if measure.column in dims or (measure.auxiliary and measure.auxiliary in dims):
        raise ValueError("度量与分析维度需使用不同的字段")
    fields = [*dims, measure.column, *([measure.auxiliary] if measure.auxiliary else [])]
    if date_col in fields or not set([date_col, *fields]).issubset(tables.get(fact, [])):
        raise ValueError("请核对统计日期及所有字段是否属于选中的事实表且用途不同")
    for col in [fact, date_col, *fields]:
        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", col) or col.lower().startswith("_al_"):
            raise ValueError("度量字段或表名无效，请使用字母、数字和下划线且避免保留名称")
    if not set(roles.get("calendar_scope_columns") or {}).issubset(dims):
        raise ValueError("日历范围字段应为已映射的分析维度")


def measure_dimensions(roles: Mapping[str, Any]) -> list[str]:
    hierarchy = [roles.get(k) for k in ("parent_object_column", "object_column", "subgrain_column")]
    return list(dict.fromkeys(x for x in [*hierarchy, *roles.get("dimension_columns", [])] if x))


def measure_blueprint(
    roles: Mapping[str, Any], source_id: str, table: str, columns: Sequence[str], calendar: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Never guess a measure, its operands or its dimensions from a column name."""
    if roles.get("fact_table_name") != table or (roles.get("calendar_table") and not calendar):
        return None
    try:
        validate_measure_roles(dict(roles), {table: columns})
    except ValueError:
        return None
    measure = measure_from_roles(roles)
    dims = measure_dimensions(roles)
    return {
        "source_id": source_id, "fact_table": table, "date_column": roles["date_column"],
        "measure": asdict(measure), "metric_grain": roles["metric_grain"], "metric_unit": roles["metric_unit"],
        "dimensions": [{"key": c, "column": c, "label": c,
                        **({"subgrain": True} if roles.get("subgrain_column") == c else {})} for c in dims],
        "subgrain_col": roles.get("subgrain_column"),
        "dim_columns": dims, "object_join_cols": dims, "calendar": calendar,
    }


def compile_measure(blueprint: Mapping[str, Any], rules: Mapping[str, Any]) -> dict[str, Any]:
    measure = Measure.from_dict(blueprint["measure"])
    table = blueprint["fact_table"]
    day = blueprint["date_column"]
    dims = blueprint["dim_columns"]
    if not dims or not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", c) for c in [table, day, *dims]):
        raise ValueError("无效的事实表或度量维度")
    raw = rules.get("cross_day_attribution") or "business_date"
    strategy = PERIOD_ALIASES.get(raw, raw)
    plan = PeriodAssignment("business_date", day)
    issues = []
    if strategy == "calendar_lookup":
        try:
            calendar = CalendarBinding.from_dict(blueprint.get("calendar") or {})
            plan = PeriodAssignment(strategy, day, (day, *dims), calendar=calendar)
        except ValueError:
            issues.append(blocking_issue("CALENDAR_BINDING_REQUIRED", "period_assignment", "calendar"))
    elif strategy != "business_date":
        issues.append(blocking_issue("STRATEGY_UNSUPPORTED", "period_assignment", "strategy"))
    if rules.get("deduction_date_rule") or rules.get("capacity_dedup_rule"):
        issues.append(blocking_issue("STRATEGY_UNSUPPORTED", "measure", "ratio_rules"))
    # A CTE can shadow a worksheet, including a calendar used in a subquery.
    # Preserve existing templates (and their definition hashes) unless names collide.
    physical = {table.casefold()}
    if plan.calendar:
        physical.add(plan.calendar.table.casefold())

    def cte(name: str) -> str:
        while name in physical:
            name = "_al_" + name
        return name

    observations = cte("observations")
    fields = [*dims, measure.column, *([measure.auxiliary] if measure.auxiliary else [])]
    sql = (
        f"WITH {observations} AS (SELECT {plan.grouped_expression()} AS {day}, "
        + ", ".join(f"f.{c}" for c in fields) + f" FROM {table} f)"
    )
    value, aux = measure.column, measure.auxiliary
    where = "1=1 {{and_where}}"
    relation = observations
    if measure.kind == "last":
        keys = ", ".join(dims)
        ranked = cte("ranked")
        # Filter before ranking so a partial interval ends at its requested cutoff.
        sql += (
            f", {ranked} AS (SELECT {observations}.*, ROW_NUMBER() OVER (PARTITION BY {keys}, "
            f"{{{{period_bucket}}}} ORDER BY {day} DESC) AS _al_rank, "
            f"COUNT(*) OVER (PARTITION BY {keys}, {day}) AS _al_at_time "
            f"FROM {observations} WHERE {where})"
        )
        relation, where = ranked, "_al_rank = 1"
        expr = f"CASE WHEN MAX(_al_at_time) = 1 AND COUNT({value}) = COUNT(*) THEN SUM({value}) END"
    elif measure.kind == "growth":
        expr = (
            f"CASE WHEN SUM({aux}) > 0 AND COUNT({aux}) = COUNT(*) AND COUNT({value}) = COUNT(*) "
            f"THEN 100.0 * (SUM({value}) - SUM({aux})) / NULLIF(SUM({aux}), 0) END"
        )
    elif measure.kind == "weighted_average":
        expr = (
            f"CASE WHEN MIN({aux}) >= 0 AND COUNT({aux}) = COUNT(*) AND COUNT({value}) = COUNT(*) "
            f"THEN 1.0 * SUM({value} * {aux}) / NULLIF(SUM({aux}), 0) END"
        )
    else:
        op = {"sum": "SUM", "count": "COUNT", "average": "AVG", "distinct_count": "COUNT"}[measure.kind]
        distinct = "DISTINCT " if measure.kind == "distinct_count" else ""
        expr = f"{op}({distinct}{value})"
    sql += f" SELECT {{{{select_dims}}}} {expr} AS value FROM {relation} WHERE {where} {{{{group_by}}}} {{{{order_by}}}}"
    return {
        "calc_mode": "sql_template", "sql_template": "" if issues else sql,
        "sql_expression": "", "table_name": table, "date_column": day,
        "dimensions": blueprint["dimensions"], "issues": issues,
        "unmapped_rules": [issue["code"] for issue in issues],
        "reconcile_spec": {
            "measure": asdict(measure), "fact_table": table, "period_column": day,
            "scope_columns": {c: c for c in dims}, "grain_columns": [*dims, day],
            "scale": "percent" if measure.kind == "growth" else "raw", "physical_bounds": None,
            "period_assignment": plan.to_dict(),
        },
    }
