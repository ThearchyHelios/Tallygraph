"""Business constraints for a single question, resolved before either chat driver launches."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfoNotFoundError

from app.chat.period import Period, resolve_period
from app.chat.router import classify_question_depth
from app.semantics.publication import ZONE, business_day, published_context

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.chat.clarification import Subject
    from app.chat.metric_choice import Choice

OPTION = "question_scope"
COMPILED = "compiled_question_metric"
GRAINS = {"total": "整个区间合计", "day": "按天", "week": "按周（周一开始）",
          "month": "按月", "quarter": "按季度", "year": "按年", "hour": "按小时"}


def calendar_day(anchor_ms, context):
    return business_day(anchor_ms) if not context else business_day(
        anchor_ms, timezone=context.get("timezone", ZONE.key),
        cutoff_hour=context.get("rule", {}).get("business_day_cutoff_hour", 0))


async def calendar_subject(
    session: AsyncSession, subject: Subject, choice: Choice, anchor_ms: int | None, *,
    initial: bool, investigation: bool = False, context: Mapping[str, Any] | None = None,
) -> Subject:
    """Use the authorized metric's published calendar once. Keep retries and replies anchored."""
    if subject.calendar_day or (not initial and subject.calendar_edits is None):
        return subject
    if not choice.metric or not choice.metric.date_column:
        if not initial:
            return subject
        if choice.calendar_text:
            subject = replace(subject, period=question_period(choice.calendar_text, business_day(anchor_ms)))
        return replace(subject, calendar_edits=()) if choice.candidates else subject

    try:
        if context is None:
            context = await published_context(session, choice.metric)
        day = calendar_day(anchor_ms, context)
    except (ZoneInfoNotFoundError, ValueError, TypeError, OverflowError):
        return replace(subject, period=Period(reason="指标的业务时区或切日时间无效，请联系指标维护者核对。"))
    lookup = resolve_period if investigation else question_period
    period = lookup(choice.calendar_text or subject.question, day)
    resolved = replace(subject, period=period, calendar_day=day.isoformat(), calendar_edits=None)
    # If the user fixed a relative range before picking one of several metrics,
    # the provisional dates used for the choices may belong to another time zone.
    for edit in subject.calendar_edits or ():
        amended = resolved.amend(edit, day)
        if amended is None:
            return replace(resolved, period=Period(reason="请按所选指标的业务日期重新确认统计范围。"))
        resolved = amended
    return resolved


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
    if scope.get("undated"):
        return (f"\n只用 metric_query 查询已选指标 {scope['metric_key']}，该指标未指定业务日期。"
                "不传日期、不按日期分组，按已确认的条件汇总，不能改用其他指标或增加筛选条件。"
                "只根据查询结果回答，使用业务名称。")
    start, end, grain = scope["start"], scope["end"], scope["grain"]
    next_day = date.fromisoformat(end) + timedelta(days=1)
    group = "按问题中的业务维度统计"
    if grain:
        group = "group_by_date=false，不得拆日" if grain == "total" else f"group_by_date=true，time_grain={grain}"
    metric_rule = ""
    if scope.get("metrics"):
        keys = "、".join(m["metric_key"] for m in scope["metrics"])
        metric_rule = f"分别调用 metric_query，每项调用一次，指标标识依次为 {keys}。不要遗漏指标或添加条件。"
    elif scope.get("metric_key"):
        metric_rule = (f"只用 metric_query 的指标 {scope['metric_key']}，不要改用自写查询、其他指标或知识库。"
                       "沿用该口径的聚合、去重、单位和有效条件，不能自行增加过滤条件。")
        if scope.get("metric_group"):
            metric_rule += (f"按已确认的{scope['group_label']}分组，group_by=[{scope['metric_group']}]。"
                            "每组独立计算整个区间的值，不另查总计、不计算排名。")
    if scope.get("comparison_kind"):
        pair = scope["comparison"]
        return (f"\n只比较{pair['target']}与{pair['base']}，按这两个完整期间分别取数，"
                "不包含中间时段。保持同一口径、对象和单位，仅陈述有查询证据的数值及差额。"
                f"{metric_rule}")
    return (
        f"\n本次已确定的业务问题限定在 {start} 至 {end}（含首尾），{GRAINS.get(grain, group)}。"
        f"指标查询 date_from={start}、date_to={end}，{group}。"
        f"直接查询必须取业务日期 >= '{start}' 且 < '{next_day}'。"
        "只回答指定范围和粒度，优先级高于默认的补查建议。禁止额外查询其他时间、用最近有数日期替代、"
        "擅自改变分组或增加比较。各期去重和比率要按指定粒度重新计算。没有数据时如实说明。"
        f"{metric_rule}"
        "只陈述本次查询可证明的结果。不要推断数据缺失的原因、样本代表性、数值高低或变化原因。"
        "使用业务名称回答，避免表名、字段或代码。"
    )


def bound(scope: Mapping[str, Any]) -> bool:
    return bool(scope.get("metric_id") or scope.get("metrics"))


def member_scope(scope: Mapping[str, Any], key: str) -> dict[str, Any] | None:
    if not scope.get("metrics"):
        return dict(scope)
    for item in scope["metrics"]:
        if item["metric_key"] == key:
            return {**scope, **item}
    return None


def metric_parameters(scope: Mapping[str, Any]) -> dict[str, Any]:
    grain = scope["grain"]
    params = dict(date_from=scope["start"], date_to=scope["end"])
    if scope.get("metric_key"):
        params.update(metric=scope["metric_key"])
        if grain:
            # Evidence is serialized with ordered keys. Compile the same predicates
            # in a stable order before execution and during a later scope check.
            params["filters"] = dict(sorted((scope.get("metric_filters") or {}).items()))
    if grain:
        params.update(group_by_date=grain != "total", group_by=[], time_grain=None if grain == "total" else grain,
                      compare_mode="none")
        if grain != "total":
            params.update(limit=1000)
        if scope.get("metric_group"):
            from app.chat.intent_breakdown import MAX_GROUPS

            # SQL LIMIT itself does not mark a response truncated. Request a sentinel row.
            params.update(group_by=[scope["metric_group"]], limit=MAX_GROUPS + 1)
    return params


def checked_sql(sql: str, source: Any, entries: Mapping[str, Any], scope: Mapping[str, Any], *,
                normalize: bool = True) -> tuple[str, str]:
    """审批前可规范化 SQLite 日条件。执行时按原文及冻结的目录、表结构严格复核。"""
    from app.chat.query_period import period_mismatch, sqlite_day_query
    from app.data import catalog, coverage
    from app.data.names import name_key
    from app.data.sqlcheck import dialect_of

    if bound(scope):
        return sql, "已指定标准指标，请使用指标工具。"
    column = None
    query = coverage._parse(sql, dialect_of(source.kind))
    source_clause = query.args.get("from_") if query is not None else None
    if source_clause is not None:
        table = source_clause.this
        names = {name_key(table.name), name_key(".".join(part.name for part in getattr(table, "parts", [])))}
        matched = [entry for key, entry in entries.items() if name_key(key) in names]
        if len(matched) > 1:
            return sql, "请明确所查业务表的名称。"
        if matched:
            notes = catalog.visible_notes(matched[0].notes)
            value = (notes.get("business_date") or {}).get("value")
            column = value.get("column") if isinstance(value, Mapping) else value

    def check(statement: str) -> str:
        return period_mismatch(statement, dialect=source.kind, date_column=column, start=scope["start"],
                               end=scope["end"], grain=scope["grain"], schema_cache=getattr(source, "schema_cache", None) or {})

    issue = check(sql)
    if issue and normalize and source.kind.lower() == "sqlite":
        candidate = sqlite_day_query(sql, query, column, scope["grain"])
        if candidate != sql and not check(candidate):
            return candidate, ""
    return sql, issue


def sql_mismatch(sql: str, source: Any, entries: Mapping[str, Any], scope: Mapping[str, Any]) -> str:
    """执行端只接受已经核对好的 SQL，不得改写已审批或受控绑定的语句。"""
    return checked_sql(sql, source, entries, scope, normalize=False)[1]


def normalize_query_args(tool: Any, args: dict[str, Any]) -> dict[str, Any]:
    """工具提供日期规范化时，审批、重放、事件和执行共用这一份参数；不要改写绑定或参数化模板。"""
    normalize = (getattr(tool, "metadata", None) or {}).get("normalize_sql")
    if callable(normalize) and isinstance(args.get("sql"), str):
        return {**args, "sql": normalize(args["sql"])}
    return args


def metric_calls(run: Any) -> list[dict[str, Any]]:
    """Materialize an already confirmed read. Live grants are still checked by metric_query."""
    from app.engine.runner import RUN_OPTIONS_KEY
    from app.semantics.execution import BINDINGS

    options = (getattr(run, "extra", None) or {}).get(RUN_OPTIONS_KEY) or {}
    scope = options.get(OPTION) or {}
    receipts = options.get(BINDINGS) or {}
    if not (receipts and options.get("metric_question") and bound(scope) and scope.get("grain")):
        return []
    members = scope.get("metrics") or [scope]
    if len(members) != len(receipts) or {m.get("metric_key") for m in members} != set(receipts):
        return []
    calls = []
    for item in members:
        receipt = receipts[item["metric_key"]]
        if any(not item.get(k) or item[k] != receipt.get(k) for k in ("metric_id", "metric_version")):
            return []
        params = metric_parameters({**scope, **item})
        calls.append({"name": "metric_query", "id": f"confirmed-{len(calls) + 1}", "args": params})
    return calls


def run_scope(run: Any) -> dict[str, Any]:
    from app.engine.runner import RUN_OPTIONS_KEY

    return ((getattr(run, "extra", None) or {}).get(RUN_OPTIONS_KEY) or {}).get(OPTION) or {}


def catalog_sum(sql: str, source: Any, entries: Mapping[str, Any], scope: Mapping[str, Any],
                question: str) -> tuple[dict[str, Any], str]:
    """Find one explicitly named additive column, independently of generated aliases.

    A raw lookup has no metric revision. Only expose the column's confirmed
    business label when its actual aggregate is identifiable in this SELECT.
    """
    from sqlglot import exp
    from app.data import catalog, coverage, sql_semantics
    from app.data.names import name_key
    from app.data.sqlcheck import _conjuncts, dialect_of

    if not scope.get("grain") or not question or not entries:
        return {}, ""
    dialect = dialect_of(source.kind)
    query = coverage._parse(sql, dialect)
    if not isinstance(query, exp.Select) or not query.args.get("from_"):
        return {}, ""
    table = query.args["from_"].this
    names = {name_key(table.name), name_key(".".join(part.name for part in table.parts))}
    found = [entry for key, entry in entries.items() if name_key(key) in names]
    if len(found) != 1:
        return {}, ""
    notes = catalog.restrict_notes(found[0].notes, {"confirmed", "verified"})
    columns = {name_key(k): v for k, v in (notes.get("columns") or {}).items()}
    measures = []
    axis = []
    for i, item in enumerate(query.expressions):
        expr = item.unalias()
        if not expr.find(exp.AggFunc):
            axis.append(i)
        if not isinstance(expr, exp.Sum) or not isinstance(expr.this, exp.Column):
            continue
        meta = columns.get(name_key(expr.this.name), {})
        label = (meta.get("label") or {}).get("value")
        if isinstance(label, str) and label and label in question:
            measures.append((i, label, (meta.get("unit") or {}).get("value")))
    valid = (notes.get("valid_filter") or {}).get("value")
    if isinstance(valid, str) and valid and "有效记录" in question and "无效记录" not in question:
        required = coverage._parse(f"SELECT 1 WHERE {valid}", dialect)

        def predicates(tree):
            where = tree.args.get("where") if tree is not None else None
            return {sql_semantics._fingerprint(node.transform(
                lambda c: exp.column(name_key(c.name)) if isinstance(c, exp.Column) else c
            )) for node in _conjuncts(where.this if where else None)}

        wanted = predicates(required)
        if not wanted or not wanted <= predicates(query):
            return {}, "请在筛选条件中完整应用目录已确认的有效记录条件。"
    if len(measures) != 1 or len(axis) != int(scope["grain"] != "total"):
        return {}, ""
    index, label, unit = measures[0]
    return {"label": label, "unit": unit or "", "indices": [*axis, index]}, ""
