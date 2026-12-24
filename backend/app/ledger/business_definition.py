"""Read-only, business-facing descriptions of an already authorized definition."""
from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any
from zoneinfo import ZoneInfoNotFoundError

import sqlglot
from sqlglot import exp
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.apps.tree import node_map
from app.data import catalog
from app.data.engine import masked_columns
from app.data.names import name_key
from app.data.rls import has_rls_policies
from app.data.sqlcheck import dialect_of
from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.ledger import bindings, closure
from app.ledger.reconcile import _plain_cell
from app.ledger.semantic import QuerySemantics
from app.semantics.publication import ZONE, business_day, published_context
from app.semantics.measures import KIND_LABELS, Measure
from app.semantics.periods import PeriodAssignment
from app.tools.datasource import source_of_tool


_GRAINS = {"hour": "按小时", "day": "按日", "week": "按周", "month": "按月", "quarter": "按季度", "year": "按年"}
_TECHNICAL = re.compile(
    r"[{}\[\]`$=<>;]|://|(?<![a-z0-9])(?:sql|select|from|where|join|having|group by|order by|case when|"
    r"token|secret|password|credential|api[_ -]?key)(?![a-z0-9])|[a-z][\w.]*\s*\(|[a-z0-9]_[a-z0-9]|"
    r"(?<![a-z0-9])[a-z0-9]{24,}|[a-z]+\.[a-z]+|(?:密钥|口令|密码|令牌)|sk-[a-z0-9-]+|"
    r"[a-z]\s+[+*/-]\s+[a-z]|\b(?:input|params|nodes)\.|\b(?:\d{1,3}\.){3}\d{1,3}\b", re.I,
)


def safe_text(value: Any, *, raw: str = "") -> str:
    """A label must be prose. Never substitute a schema key, formula, or parameter."""
    if not isinstance(value, str) or not (clean := value.strip()) or _TECHNICAL.search(clean):
        return ""
    if raw and name_key(clean) == name_key(raw) and clean.isascii():
        return ""
    return clean


def _blank(kind: str, version: Any) -> dict[str, Any]:
    return dict(kind=kind, version=str(version) if str(version).isdigit() else "", name="", definition="",
                calculation="", subject="", inclusion="", date_basis="", grain="", unit="", source="",
                owner="", calendar="", dimensions=[], notes=[])


def _question_calendar(zone: str, hour: int, *, default: bool = False) -> str:
    # Use the router's time zone and wall-clock validation, never a fixed UTC offset.
    business_day(0, timezone=zone, cutoff_hour=hour)
    return f"提问日期{'默认' if default else ''}按 {zone} 当地时间 {hour:02d}:00 切日"


def _parse(expression: str, source: DataSource) -> exp.Expression | None:
    if not expression:
        return None
    try:
        return sqlglot.parse_one(expression, read=dialect_of(source.kind))
    except (sqlglot.errors.SqlglotError, ValueError):
        return None


def _aggregate(node: exp.Expression | None) -> tuple[str, str]:
    """Only a direct, single-column aggregate proves what is being counted."""
    if node is None:
        return "", ""
    node = node.unnest()
    field = node.this
    if isinstance(node, exp.Count):
        if isinstance(field, exp.Star) or (isinstance(field, exp.Literal) and field.is_int and field.this == "1"):
            return "统计记录数", ""
        if isinstance(field, exp.Distinct) and len(field.expressions) == 1:
            column = field.expressions[0]
            if isinstance(column, exp.Column):
                return KIND_LABELS["distinct_count"], column.name
    kinds = {exp.Sum: "求和", exp.Count: "统计非空记录数", exp.Avg: "算术平均值", exp.Min: "最小值", exp.Max: "最大值"}
    if type(node) in kinds and isinstance(field, exp.Column):
        return kinds[type(node)], field.name
    return "", ""


def _matches_filter(actual: str, approved: Any, source: DataSource) -> bool:
    if not actual or not isinstance(approved, str):
        return False
    left, right = _parse(actual, source), _parse(approved, source)
    return left is not None and right is not None and left.unnest() == right.unnest()


async def _metadata(session: AsyncSession, source: DataSource, table: str, *, view=None) -> dict[str, Any]:
    if view is not None:
        from app.data import catalog_view

        tables = await catalog_view.read_many(session, catalog_view.CatalogView.parse(view), [source.id])
        entry = tables.get(source.id, {}).get(table)
        return catalog._confirmed_only(entry.notes) if entry else {}
    entry = await catalog.read_entry(session, source.id, table) if table else None
    return catalog._confirmed_only(entry.notes) if entry else {}


def _label(notes: Mapping[str, Any], key: str) -> str:
    if not key:
        return ""
    col = next((item for name, item in notes.get("columns", {}).items() if name_key(name) == name_key(key)), {})
    return safe_text(col.get("label", {}).get("value"), raw=key)


def _subject(notes: Mapping[str, Any], column: str, table: str) -> str:
    return (_label(notes, column) or safe_text(notes.get("grain", {}).get("value"))
            or safe_text(notes.get("label", {}).get("value"), raw=table))


def _date(notes: Mapping[str, Any], column: str) -> str:
    if not column:
        return ""
    day = notes.get("business_date", {}).get("value")
    if isinstance(day, Mapping) and name_key(str(day.get("column") or "")) == name_key(column):
        if rule := safe_text(day.get("rule"), raw=column):
            return rule
    return _label(notes, column)


def _masked(source: DataSource, *rules: str) -> bool:
    return any(re.search(r"(?<!\w)" + re.escape(col) + r"(?!\w)", rule, re.I)
               for col in masked_columns(source.options) for rule in rules if rule)


def _protect(result: dict[str, Any], *rules: str, constants: tuple[Any, ...] = ()) -> dict[str, Any]:
    # Even an otherwise readable description can repeat a protected literal.
    private = {word.casefold() for sql in rules for word in re.findall(r"'([^']+)'", sql or "")
               if word.strip() and "{{" not in word}
    private.update(word for sql in rules for word in re.findall(r"\b\d{4,}\b", sql or ""))
    private.update(str(v).strip().casefold() for v in constants if isinstance(v, (str, int, float)) and str(v).strip())
    for key, value in result.items():
        if key in ("version", "kind", "calendar"):
            continue
        if isinstance(value, list):
            result[key] = [label for label in value if not any(s in label.casefold() for s in private)]
        elif any(s in value.casefold() for s in private):
            result[key] = ""
    return result


async def metric_definition(session: AsyncSession, metric: SemanticMetric, *, view=None) -> dict[str, Any]:
    """Project a live metric, preferring its published measure over inference from a template."""
    out = _blank("metric", metric.version)
    source = await session.get(DataSource, metric.source_id)
    if not source or not source.enabled:
        out["notes"].append("数据来源暂不可用。")
        return out
    dims = [dim for dim in metric.dimensions or [] if isinstance(dim, Mapping) and not dim.get("contribution_only")]
    rules = [metric.sql_expression, metric.sql_template, metric.filter_sql]
    if _masked(source, *rules, metric.date_column, *(d.get("column") for d in dims)):
        out["notes"].append("定义涉及受保护的字段。")
        return out

    table, day = metric.table_name, (metric.date_column or "").split(".")[-1]
    notes = await _metadata(session, source, table, view=view)
    out.update(name=safe_text(metric.name), definition=safe_text(metric.description), unit=safe_text(metric.unit),
               source=safe_text(source.name), grain=_GRAINS.get(metric.default_time_grain, "") if day else "",
               date_basis=_date(notes, day), owner=safe_text(getattr(metric, "business_owner", "")))
    if out["grain"]:
        out["notes"].append("这是默认统计粒度，提问时可以指定其他粒度。")
    if not day:
        out["date_basis"] = "未指定业务日期"
        out["notes"].append("查询时不限定日期，不能按日、周或月筛选或分组。")
    context = {}
    if day:
        try:
            context = await published_context(session, metric)
            out["calendar"] = _question_calendar(
                context.get("timezone", ZONE.key), context.get("rule", {}).get("business_day_cutoff_hour", 0),
                default="timezone" not in context,
            )
        except (ZoneInfoNotFoundError, TypeError, ValueError, OverflowError):
            out["notes"].append("业务时区或切日时间无效，请先核对提问日期。")
    for dim in dims:
        column = str(dim.get("column") or "").split(".")[-1]
        label = _label(notes, column) or safe_text(dim.get("label"), raw=dim.get("key") or column)
        if label and label not in out["dimensions"]:
            out["dimensions"].append(label)

    column = ""
    if metric.calc_mode == "expression":
        out["calculation"], column = _aggregate(_parse(metric.sql_expression, source))
        if out["calculation"]:
            if _matches_filter(metric.filter_sql, notes.get("valid_filter", {}).get("value"), source):
                out["inclusion"] = "仅计入目录确认的有效记录"
            elif not metric.filter_sql:
                out["inclusion"] = "当前权限范围内的全部记录" if has_rls_policies(source) else "全部记录"
    elif metric.owner_workspace_id:
        spec = context.get("reconcile_spec") or {}
        if spec.get("fact_table") == table and spec.get("period_column") == day:
            try:
                measure = Measure.from_dict(spec.get("measure"))
            except ValueError:
                measure = None
            if measure:
                column = measure.column
                out["calculation"] = f"{KIND_LABELS[measure.kind]}。{measure.summary}"
                if out["definition"] == measure.summary:
                    out["definition"] = ""
                for field in (measure.column, measure.auxiliary):
                    if not field:
                        continue
                    token = re.compile(r"(?<![a-z0-9_])" + re.escape(field) + r"(?![a-z0-9_])", re.I)
                    for key in ("definition", "calculation"):
                        if token.search(out[key]):
                            label = _label(notes, field)
                            out[key] = token.sub(lambda _: label, out[key]) if label else ""
            if spec.get("period_assignment"):
                try:
                    assignment = PeriodAssignment.from_dict(spec["period_assignment"])
                except ValueError:
                    pass
                else:
                    if assignment.strategy != "business_date":
                        out["date_basis"] = {"interval_start": "按区间开始日", "interval_end": "按区间结束日",
                                             "calendar_lookup": "按已绑定的业务日历归属"}[assignment.strategy]
                    elif not out["date_basis"]:
                        out["date_basis"] = "按确认的业务日期"
    if out["calculation"]:
        out["subject"] = _subject(notes, column, table)
    if metric.filter_sql and not out["inclusion"]:
        out["notes"].append("有额外筛选条件，尚未确认业务说明。")
    return _protect(out, *rules)


def _bound_semantics(metric: Mapping[str, Any], plan: closure.Closure) -> QuerySemantics | None:
    try:
        meaning = QuerySemantics.model_validate(metric.get("semantic"))
    except ValueError:
        return None
    fields = {f["name"] for f in plan.required_entry_fields}
    mapped = {e.field for e in meaning.entities}
    if meaning.time:
        mapped.update([meaning.time.start, meaning.time.end])
    required = {f["name"] for f in plan.required_entry_fields if f.get("required") and f.get("default") is None}
    return meaning if meaning.enabled and required <= mapped <= fields else None


def _promoted_scope(
    source: DataSource, table: str, predicate: exp.Expression, fields: tuple[dict[str, Any], ...],
    notes: Mapping[str, Any], out: dict[str, Any],
) -> None:
    """Recognize only the date and optional dimension predicates actually frozen into the issued query."""
    from app.data.semantic_interchange import _caliber_dates

    def clauses(node: exp.Expression) -> list[exp.Expression]:
        node = node.unnest()
        return list(node.flatten()) if isinstance(node, exp.And) else [node]

    remaining = clauses(predicate)
    for term in list(remaining):
        if not isinstance(term, exp.GTE) or not isinstance(term.this, exp.Column):
            continue
        column = term.this.name
        expected = _parse(_caliber_dates(source, table, column), source)
        if expected is not None and all(cond in remaining for cond in clauses(expected)):
            for cond in clauses(expected):
                remaining.remove(cond)
            out["date_basis"] = _date(notes, column)
            break
    for field in fields:
        if field.get("required") or field.get("default") != "":
            continue
        slot = "{{ input." + field["name"] + " }}"
        for term in list(remaining):
            if not isinstance(term, exp.Or) or not isinstance(term.expression, exp.EQ):
                continue
            blank, value = term.this, term.expression.expression
            if (isinstance(blank, (exp.EQ, exp.Is)) and isinstance(blank.this, exp.Literal)
                    and blank.this.this == slot and blank.expression.this in ("", None)
                    and isinstance(value, exp.Literal) and value.this == slot):
                remaining.remove(term)
                if label := safe_text(field.get("label"), raw=field["name"]):
                    out["dimensions"].append(label)
                break
    if not remaining:
        out["inclusion"] = "当前权限范围内的全部记录" if has_rls_policies(source) else "全部记录"
    elif _matches_filter(exp.and_(*remaining).sql(), notes.get("valid_filter", {}).get("value"), source):
        out["inclusion"] = "仅计入目录确认的有效记录"


async def _issued_measure(
    session: AsyncSession, source: DataSource, sql: str, field: str, out: dict[str, Any],
    promoted_fields: tuple[dict[str, Any], ...] = (),
) -> None:
    """Only the selected first-row cell can establish the published aggregation."""
    tree = _parse(sql, source)
    if not isinstance(tree, exp.Select):
        return
    columns = [item for item in tree.expressions if item.alias_or_name == field]
    tables = list(tree.find_all(exp.Table))
    if (len(columns) != 1 or len(tables) != 1 or tree.args.get("joins") or tree.args.get("group")
            or tree.args.get("with_") or tree.find(exp.Subquery)):
        return
    value = columns[0]
    calculation, column = _aggregate(value.this if isinstance(value, exp.Alias) else value)
    if not calculation:
        return
    table = tables[0].name
    notes = await _metadata(session, source, table)
    out.update(calculation=calculation, subject=_subject(notes, column, table))
    where = tree.args.get("where")
    if not where and not tree.args.get("having"):
        out["inclusion"] = "当前权限范围内的全部记录" if has_rls_policies(source) else "全部记录"
    elif where and promoted_fields:
        _promoted_scope(source, table, where.this, promoted_fields, notes, out)
    elif where and _matches_filter(where.this.sql(), notes.get("valid_filter", {}).get("value"), source):
        out["inclusion"] = "仅计入目录确认的有效记录"


async def published_definition(
    session: AsyncSession, descriptor: Mapping[str, Any], graph: Mapping[str, Any], metric_id: str,
) -> dict[str, Any]:
    """Read one published card at its pinned version, never the current editable workflow."""
    out = _blank("published", descriptor.get("version"))
    card_id = descriptor.get("card", {}).get("node_id")
    nodes = node_map(graph)
    card = nodes.get(card_id, {}).get("config", {})
    matches = [m for m in card.get("metrics", []) if isinstance(m, Mapping) and m.get("id") == metric_id]
    if len(matches) != 1 or not out["version"] or card.get("caliber_from"):
        return out
    metric = matches[0]
    plan = closure.build(graph, descriptor["workflow_id"], int(out["version"]), card_id, metric_ids=[metric_id])
    report = bindings.analyze(graph, card_id, [metric])
    if plan.unresolved or report.blocked:
        out["notes"].append("已发布的业务定义与取数依据需要重新核对。")
        return out

    rules: list[str] = []
    sources: dict[str, DataSource] = {}
    for query in plan.queries:
        name = source_of_tool(query.tool)
        source = await session.scalar(select(DataSource).filter_by(name=name)) if name else None
        sql = nodes[query.node_id]["config"].get("args", {}).get("sql", "")
        if not source or not source.enabled or not isinstance(sql, str) or _masked(source, sql):
            out["notes"].append("取数来源不可用或涉及受保护字段。")
            return out
        sources[source.id] = source
        rules.append(sql)

    definition = metric.get("definition")
    info = definition if isinstance(definition, Mapping) else {"text": definition}
    out.update(name=safe_text(metric.get("name")), unit=safe_text(metric.get("unit")),
               definition=safe_text(info.get("text") or metric.get("description")),
               owner=safe_text(info.get("owner") or metric.get("business_owner") or metric.get("owner")),
               source="、".join(title for src in sources.values() if (title := safe_text(src.name))))
    if scope := safe_text(info.get("scope")):
        out["notes"].append(f"适用范围为{scope}。")
    if isinstance(info.get("exclusions"), list):
        out["notes"].extend(f"不包含{item}。" for raw in info["exclusions"] if (item := safe_text(raw)))
    if len(plan.queries) == 1:
        field = _plain_cell(str(metric.get("expression") or ""), plan.queries[0].node_id)
        if field:
            origin = card.get("semantic_metric_source")
            promoted = (isinstance(origin, Mapping) and origin.get("key") == metric_id == field
                        and origin.get("source_id") in sources)
            await _issued_measure(session, next(iter(sources.values())), rules[0], field, out,
                                  plan.required_entry_fields if promoted else ())
    constants = [field.get("default") for field in plan.required_entry_fields]
    if isinstance(metric.get("params"), Mapping):
        constants.extend(metric["params"].values())
    meaning = _bound_semantics(metric, plan)
    if meaning:
        description = safe_text(meaning.aggregation)
        if description.startswith(("含", "包含", "仅计", "计入", "排除", "不含", "只计")):
            out["inclusion"] = description
        elif description:
            out["calculation"] = description
        out["grain"] = safe_text(meaning.grain)
        if meaning.time:
            out["date_basis"] = safe_text(meaning.time.description)
            if "day" in meaning.time.periods:
                # semantic.interval resolves relative days by local date. Event attribution is separate.
                out["calendar"] = _question_calendar(meaning.time.timezone, 0)
            else:
                out["notes"].append("此口径只接受指定月份，不使用相对日期。")
        out["dimensions"] = [label for entity in meaning.entities if (label := safe_text(entity.label))]
        constants.extend(member.value for entity in meaning.entities for member in entity.members)
    elif metric.get("semantic"):
        out["notes"].append("业务说明未启用或与当前参数不一致。")
    if report.aligned:
        for name, value in report.metric_values.get(metric_id, {}).items():
            spec = bindings.FIELDS[name]
            if value in spec.values():
                out["date_basis" if name == "time_role" else "inclusion"] = spec.label_of(value)
    if not out["grain"]:
        grain = safe_text(metric.get("grain"))
        out["grain"] = _GRAINS.get(grain, grain)
    if out["grain"]:
        out["notes"].append("可用的统计粒度由此发布版本固定。")
    return _protect(out, *rules, constants=tuple(constants))
