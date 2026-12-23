"""Business constraints for a single question, resolved before either chat driver launches."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.chat.period import Period, resolve_period
from app.chat.router import classify_question_depth

OPTION = "question_scope"
COMPILED = "compiled_question_metric"
ZONE = ZoneInfo("Asia/Shanghai")
GRAINS = {"total": "整个区间合计", "day": "按天", "week": "按周（周一开始）",
          "month": "按月", "quarter": "按季度", "year": "按年", "hour": "按小时"}


def business_day(started_ms: int | None = None) -> date:
    return (datetime.fromtimestamp(started_ms / 1000, ZONE) if started_ms else datetime.now(ZONE)).date()


def question_period(question: str, today: date) -> Period:
    # Multi-step analysis can require other evidence windows (e.g. prior periods).
    if classify_question_depth(question, requested_depth="fast", auto_route=True)[0] == "deep":
        return Period()
    return resolve_period(question, today)


def bounds(period: Period) -> dict[str, Any]:
    if not (period.start and period.end) or period.reason:
        return {}
    return {"start": period.start.isoformat(), "end": period.end.isoformat(), "grain": period.grain}


def instruction(scope: Mapping[str, Any]) -> str:
    if not scope:
        return ""
    start, end, grain = scope["start"], scope["end"], scope["grain"]
    next_day = date.fromisoformat(end) + timedelta(days=1)
    group = "按问题中的业务维度统计"
    if grain:
        group = "group_by_date=false，不得拆日" if grain == "total" else f"group_by_date=true，time_grain={grain}"
    metric_rule = ""
    if scope.get("metric_key"):
        metric_rule = (f"只用 metric_query 的指标 {scope['metric_key']}，不要改用自写查询、其他指标或知识库。"
                       "沿用该口径的聚合、去重、单位和有效条件，不能自行增加过滤条件。")
    return (
        f"\n本次已确定的业务问题限定在 {start} 至 {end}（含首尾），{GRAINS.get(grain, group)}。"
        f"指标查询 date_from={start}、date_to={end}，{group}。"
        f"直接查询必须取业务日期 >= '{start}' 且 < '{next_day}'。"
        "只回答指定范围和粒度，优先级高于默认的补查建议。禁止额外查询其他时间、用最近有数日期替代、"
        "擅自改变分组或增加比较。各期去重和比率要按指定粒度重新计算。没有数据时如实说明。"
        f"{metric_rule}"
        "使用业务名称回答，避免表名、字段或代码。"
    )


def metric_parameters(scope: Mapping[str, Any]) -> dict[str, Any]:
    grain = scope["grain"]
    params = dict(date_from=scope["start"], date_to=scope["end"])
    if scope.get("metric_key"):
        params.update(metric=scope["metric_key"])
    if grain:
        params.update(group_by_date=grain != "total", group_by=[], time_grain=None if grain == "total" else grain,
                      compare_mode="none")
        if grain != "total":
            params.update(limit=1000)
    return params


def sql_mismatch(sql: str, source: Any, entries: Mapping[str, Any], scope: Mapping[str, Any]) -> str:
    """Use the actual table's frozen catalog, never a date inferred from unrelated history."""
    from app.chat.query_period import period_mismatch
    from app.data import catalog, coverage
    from app.data.names import name_key
    from app.data.sqlcheck import dialect_of

    if scope.get("metric_id"):
        return "已指定标准指标，请使用指标工具。"
    column = None
    query = coverage._parse(sql, dialect_of(source.kind))
    source_clause = query.args.get("from_") if query is not None else None
    if source_clause is not None:
        table = source_clause.this
        names = {name_key(table.name), name_key(".".join(part.name for part in getattr(table, "parts", [])))}
        matched = [entry for key, entry in entries.items() if name_key(key) in names]
        if len(matched) > 1:
            return "请明确所查业务表的名称。"
        if matched:
            notes = catalog.visible_notes(matched[0].notes)
            value = (notes.get("business_date") or {}).get("value")
            column = value.get("column") if isinstance(value, Mapping) else value
    return period_mismatch(sql, dialect=source.kind, date_column=column, start=scope["start"],
                           end=scope["end"], grain=scope["grain"])


def run_scope(run: Any) -> dict[str, Any]:
    from app.engine.runner import RUN_OPTIONS_KEY

    return ((getattr(run, "extra", None) or {}).get(RUN_OPTIONS_KEY) or {}).get(OPTION) or {}
