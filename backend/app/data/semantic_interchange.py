"""语义指标开放互操作（Open Semantic Interchange / dbt MetricFlow）与受管口径晋升转换器。

支持能力：
1. `promote_metric_to_caliber`：将单条 `SemanticMetric` 转换为标准口径卡规范（`caliber_card_spec`）、
   可直接挂载到画布的 `metrics` 节点配置以及完整四节点只读工作流草稿（`input -> fetch -> caliber -> output`）。
2. `export_semantic_interchange`：将 `SemanticMetric` 列表导出为 **OSI（Open Semantic Interchange）JSON** 或
   **dbt MetricFlow（`semantic_models` + `metrics`）JSON / YAML**。
3. `import_semantic_interchange`：支持从 **OSI JSON** 或 **dbt MetricFlow JSON / YAML（含多文档 `---`）** 双向解析并落库为
   `SemanticMetric`，自动还原 `ref('table')`、`simple / ratio / derived` 度量聚合表达式与 `Dimension(...)` 过滤条件。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
import yaml

from app.data.entities import list_entities
from app.data.semantic_metrics import (
    TIME_GRAINS,
    MetricConflict,
    MetricInvalid,
    _normalize_metric_payload,
    compile_metric_sql,
    create_metric,
    infer_aggregation_type,
    list_metrics,
    metric_to_dict,
    normalize_metric_key,
    to_caliber_card_spec,
    update_metric,
)
from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.tools.datasource import QUERY_PREFIX

INTERCHANGE_FORMATS = ("osi", "metricflow", "metricflow_yaml", "yaml")

_DBT_REF_RE = re.compile(r"ref\(\s*['\"]([^'\"]+)['\"]\s*\)", re.IGNORECASE)
_DBT_SOURCE_RE = re.compile(r"source\(\s*['\"][^'\"]+['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)", re.IGNORECASE)
_MF_DIM_JINJA_RE = re.compile(
    r"\{\{\s*(?:Dimension|TimeDimension|Entity)\(\s*['\"]([^'\"]+)['\"]\s*\)\s*\}\}",
    re.IGNORECASE,
)
_AGG_TO_METRICFLOW: dict[str, str] = {
    "sum": "sum",
    "count": "count",
    "count_distinct": "count_distinct",
    "avg": "average",
    "max": "max",
    "min": "min",
}
_INNER_AGG_COL_RE = re.compile(
    r"^\s*(?:SUM|COUNT|AVG|MAX|MIN)\s*\(\s*(?:DISTINCT\s+)?([A-Za-z0-9_.`\"]+|\*)\s*\)\s*$",
    re.IGNORECASE,
)


def _slug_identifier(raw: str, *, fallback: str = "metric_item") -> str:
    tokens = re.findall(r"[a-z0-9]+", str(raw or "").lower())
    if not tokens:
        return fallback
    joined = "_".join(tokens)[:60].strip("_")
    if not joined:
        return fallback
    if not joined[0].isalpha():
        joined = f"m_{joined}"
    return joined[:64]


def _extract_measure_expr(sql_expression: str) -> str:
    clean = str(sql_expression or "").strip()
    m = _INNER_AGG_COL_RE.match(clean)
    if m:
        tok = m.group(1).strip().strip('`"')
        return "1" if tok == "*" else tok
    return clean or "1"


def _conjunction(parts: Sequence[str]) -> str:
    terms = [term for term in parts if term]
    if len(terms) <= 1:
        return terms[0] if terms else ""
    return " AND ".join(f"({term})" for term in terms)


def _clean_metricflow_filter(raw_filter: Any, model: Mapping[str, Any] | None = None) -> str:
    if raw_filter is None:
        return ""
    if isinstance(raw_filter, list):
        parts = [_clean_metricflow_filter(item, model) for item in raw_filter]
        if not all(parts):
            raise MetricInvalid("筛选条件缺少有效的表达式", field="filter")
        return _conjunction(parts)
    if isinstance(raw_filter, Mapping):
        if set(raw_filter) == {"where_filters"} and isinstance(raw_filter["where_filters"], list):
            return _clean_metricflow_filter(raw_filter["where_filters"], model)
        if (set(raw_filter) == {"where_sql_template"} and isinstance(raw_filter["where_sql_template"], str)
                and raw_filter["where_sql_template"].strip()):
            return _clean_metricflow_filter(raw_filter["where_sql_template"], model)
        raise MetricInvalid("筛选条件格式无法准确转换，请核对条件表达式", field="filter")
    if not isinstance(raw_filter, str):
        raise MetricInvalid("筛选条件需要明确的表达式", field="filter")

    def _repl(match: re.Match[str]) -> str:
        name = match[1].strip().split("__", 1)[-1].strip()
        fields = [d for group in ("dimensions", "entities") for d in (model or {}).get(group) or []
                  if isinstance(d, Mapping) and d.get("name") == name]
        if len(fields) > 1:
            raise MetricInvalid(f"筛选字段「{name}」存在多个定义", field="filter")
        column = str(fields[0].get("expr") or name).strip() if fields else name
        if not column.isidentifier():
            raise MetricInvalid(f"无法确定筛选字段「{name}」的来源列", field="filter")
        return column

    cleaned = _MF_DIM_JINJA_RE.sub(_repl, raw_filter.strip())
    if "{{" in cleaned or "}}" in cleaned:
        raise MetricInvalid("筛选模板包含无法准确转换的参数", field="filter")
    return cleaned


def _derived_formula(expression: str, aliases: Mapping[str, str]) -> str:
    """Resolve only parsed operands, never names inside literals or other measures."""
    import sqlglot
    from sqlglot import exp

    try:
        tree = sqlglot.parse_one(expression)
        columns = list(tree.find_all(exp.Column))
        if {col.name for col in columns} != aliases.keys() or any(col.table for col in columns):
            raise MetricInvalid("派生指标的度量与表达式不匹配", field="measure")
        # Integer amounts and counts must yield the same quotient as a ratio measure.
        for division in tree.find_all(exp.Div):
            division.set("this", exp.Mul(this=exp.Paren(this=division.this), expression=exp.Literal.number("1.0")))
            division.set("expression", exp.Nullif(this=division.expression, expression=exp.Literal.number(0)))
        operands = {key: exp.Paren(this=sqlglot.parse_one(sql)) for key, sql in aliases.items()}
        return tree.transform(lambda node: operands[node.name].copy() if isinstance(node, exp.Column) else node).sql()
    except sqlglot.errors.SqlglotError as exc:
        raise MetricInvalid("派生指标表达式无法解析", field="measure") from exc


def _measure_to_sql(measure: Mapping[str, Any]) -> str:
    agg = str(measure.get("agg") or "").strip().lower()
    raw_expr = measure.get("expr")
    name = str(measure.get("name") or "").strip()
    expr = str(raw_expr if raw_expr not in (None, "") else (name or "1")).strip()

    if agg == "count_distinct":
        return f"COUNT(DISTINCT {expr})"
    if agg == "count":
        return "COUNT(1)" if expr in ("1", "*", "true", "True") else f"COUNT({expr})"
    if agg in ("average", "avg"):
        return f"AVG({expr})"
    if agg == "max":
        return f"MAX({expr})"
    if agg == "min":
        return f"MIN({expr})"
    if agg == "sum_boolean":
        return f"SUM(CASE WHEN {expr} THEN 1 ELSE 0 END)"
    if agg == "sum":
        return f"SUM({expr})"
    raise MetricInvalid(f"度量「{name}」的汇总方式「{agg or '未指定'}」无法准确转换，请提供明确的计算定义",
                        field="agg")


def _resolve_measure_expression(
    kind: str, params: Mapping[str, Any], index: Mapping[str, tuple[Mapping[str, Any], Mapping[str, Any]]],
    duplicates: set[str], explicit: str,
) -> tuple[str, Mapping[str, Any], str, str]:
    """Only combine measures on the same physical table and the same business clock."""
    selected: Mapping[str, Any] | None = None
    extra_filter = ""
    dates: set[str] = set()

    def measure(ref: Any) -> str:
        nonlocal selected, extra_filter
        name = str(ref.get("name") if isinstance(ref, Mapping) else ref or "").strip()
        if name not in index or name in duplicates:
            raise MetricInvalid(f"度量「{name}」缺失或重名，无法确定来源", field="measure")
        obj, model = index[name]
        if selected is not None and selected is not model:
            raise MetricInvalid("跨表计算需提供明确的关联与计算规则", field="measure")
        selected = model
        defaults = model.get("defaults") if isinstance(model.get("defaults"), Mapping) else {}
        date_key = str(obj.get("agg_time_dimension") or defaults.get("agg_time_dimension") or "").strip()
        if not date_key:
            available = [str(d["name"]).strip() for d in model.get("dimensions") or []
                         if isinstance(d, Mapping) and d.get("name") and str(d.get("type")).lower() == "time"]
            if len(available) == 1:
                date_key = available[0]
        dates.add(date_key)
        if len(dates) > 1:
            raise MetricInvalid("复合指标各度量的统计日期不一致，请核对后再导入", field="date_column")
        if isinstance(ref, Mapping):
            if set(ref) - {"name", "alias", "filter"}:
                raise MetricInvalid(f"度量「{name}」包含不支持的引用参数", field="measure")
            if "filter" in ref:
                if kind != "simple":
                    raise MetricInvalid("复合指标的局部筛选无法转为全局条件", field="filter")
                extra_filter = _clean_metricflow_filter(ref["filter"], model)
        if obj.get("non_additive_dimension") or obj.get("agg_params") or obj.get("filter"):
            raise MetricInvalid(f"度量「{name}」包含无法直接转换的计算条件", field="measure")
        return explicit or _measure_to_sql(obj)

    accepted = {"simple": {"measure"}, "ratio": {"numerator", "denominator"}, "derived": {"measures", "expr"}}
    if kind not in accepted or params.keys() - accepted[kind]:
        raise MetricInvalid(f"指标类型「{kind}」或其计算参数无法准确转换", field="type")
    if kind == "simple":
        expr = measure(params.get("measure"))
    elif kind == "ratio":
        num, den = measure(params.get("numerator")), measure(params.get("denominator"))
        expr = explicit or f"({num}) * 1.0 / NULLIF(({den}), 0)"
    else:
        expr = str(params.get("expr") or "").strip()
        refs = params.get("measures")
        if not expr or not isinstance(refs, list) or not refs:
            raise MetricInvalid("派生指标缺少表达式或引用的度量", field="measure")
        aliases: dict[str, str] = {}
        for ref in refs:
            name = (ref.get("alias") or ref.get("name")) if isinstance(ref, Mapping) else ref
            alias = str(name or "").strip()
            if not alias or alias in aliases:
                raise MetricInvalid("派生指标的度量别名缺失或重复", field="measure")
            aliases[alias] = measure(ref)
        expr = explicit or _derived_formula(expr, aliases)
    assert selected is not None
    return expr, selected, extra_filter, dates.pop()


def _caliber_dates(ds: DataSource, table: str, column: str) -> str:
    """业务日期两端均包含，使用次日零点作上界，兼容文本存储的时间戳。"""
    from app.data.semantic_metrics import _column_temporal_kind, _format_col_ref

    col = _format_col_ref(ds, table, column)
    start, end = "'{{ input.date_from }}'", "'{{ input.date_to }}'"
    kind = ds.kind.lower()
    if kind == "sqlite":
        after = f"DATE({end}, '+1 day')"
    elif kind in {"mysql", "mariadb", "starrocks", "doris"}:
        after = f"DATE_ADD({end}, INTERVAL 1 DAY)"
    elif kind in {"postgresql", "postgres", "oracle"}:
        after = f"DATE {end} + 1"
        if _column_temporal_kind(ds, table, column) == "text":
            after = f"TO_CHAR({after}, 'YYYY-MM-DD')"
        else:
            start = f"DATE {start}"
    else:
        raise MetricInvalid("当前数据源暂不支持按业务日期创建受管口径", field="date_column")
    return f"{col} >= {start} AND {col} < {after}"


def _caliber_template(ds: DataSource, spec: Mapping[str, Any], *, filtered: bool) -> str:
    """把计算中使用的日期也绑定到表单，防止编译时退回空日期或数据实际覆盖天数。"""
    from app.data.semantic_metrics import _SLOT_TOKEN_RE

    template = spec["sql_template"]
    slots = {s.lower() for s in _SLOT_TOKEN_RE.findall(template)}
    outer = not slots and spec["sql_expression"] and not spec["sql_expression"].startswith("[多表模板]")
    if filtered and not outer and not slots.intersection({"where", "and_where"}):
        raise MetricInvalid("模板没有可承接筛选条件的位置，无法保留日期、维度或固定条件", field="sql_template")
    if not slots.intersection({"date_from", "date_to", "period_days"}):
        return template
    if not spec["date_column"]:
        raise MetricInvalid("模板使用了日期参数，请先指定业务日期列", field="date_column")
    first, last = "'{{ input.date_from }}'", "'{{ input.date_to }}'"
    if ds.kind == "sqlite":
        days = f"CAST(JULIANDAY({last}) - JULIANDAY({first}) AS INTEGER) + 1"
    elif ds.kind in {"postgres", "postgresql", "oracle"}:
        days = f"DATE {last} - DATE {first} + 1"
    else:
        days = f"DATEDIFF({last}, {first}) + 1"
    replacements = {"date_from": first, "date_to": last, "period_days": f"({days})"}
    return _SLOT_TOKEN_RE.sub(lambda m: replacements.get(m[1].lower(), m[0]), template)


def _caliber_dimension_value(
    ds: DataSource, table: str, dim: Mapping[str, Any], entity: Any, value: str,
) -> str:
    """固化已确认的成员映射，只写入当前源的编码，避免发布后依赖可变的实体目录。"""
    from app.data.entities import confirmed_bindings, translate_entity_value
    from app.data.names import name_key
    from app.data.semantic_metrics import _sql_literal

    if entity is None or not entity.members:
        return value
    column = name_key(dim["column"].split(".")[-1])
    bindings = confirmed_bindings(entity, source_name=ds.name, table_name=table)
    if not any(name_key(b["column_name"]) == column and b.get("source_id") in (None, "", ds.id) for b in bindings):
        raise MetricInvalid(f"请先确认维度「{dim['label']}」与业务对象的来源绑定", field="dimensions")
    codes: dict[str, str] = {}
    for member in entity.members:
        translated = translate_entity_value({"members": [member]}, member.get("value"), to_source=ds.name)
        if not translated:
            raise MetricInvalid(f"维度「{dim['label']}」存在未确认的业务编码", field="dimensions")
        target = translated["target_value"]
        for term in [target, translated["canonical"], translated["label"], *member.get("aliases", [])]:
            token = term.strip().lower()
            if "{{" in token or "}}" in token or codes.setdefault(token, target) != target:
                raise MetricInvalid(f"维度「{dim['label']}」的成员名称无法唯一映射，请核对别名", field="dimensions")
    cases = " ".join(
        f"WHEN {_sql_literal(term, ds.kind)} THEN {_sql_literal(code, ds.kind)}" for term, code in codes.items()
    )
    return f"CASE LOWER(TRIM({value})) {cases} ELSE {value} END"


def _caliber_sql(ds: DataSource, spec: dict[str, Any], entities: Sequence[Any]) -> str:
    """只增加表单谓词，沿用指标编译器的表达式、模板插槽、物理列和源方言。"""
    import sqlglot

    from app.data.semantic_metrics import _dimension_entities, _format_col_ref
    from app.data.sqlcheck import dialect_of
    from app.ledger import params
    from app.ledger.semantic_sql import scalar_problem

    table = spec["table_name"]
    predicates = [f"({spec['filter_sql']})"] if spec["filter_sql"] else []
    if spec["date_column"]:
        predicates.append(_caliber_dates(ds, table, spec["date_column"]))
    by_dim = _dimension_entities(ds, table, spec["calc_mode"], spec["dimensions"], entities)
    for dim in spec["dimensions"]:
        if dim.get("contribution_only"):
            continue
        col = _format_col_ref(ds, table, dim["column"])
        value = "'{{ input." + dim["key"] + " }}'"
        blank = "IS NULL" if ds.kind == "oracle" else "= ''"
        if ds.kind in {"postgresql", "postgres"}:
            col = f"CAST({col} AS TEXT)"
        resolved = _caliber_dimension_value(ds, table, dim, by_dim.get(dim["key"]), value)
        predicates.append(f"({value} {blank} OR {col} = {resolved})")

    definition = {**spec, "filter_sql": " AND ".join(predicates)}
    if spec["calc_mode"] == "sql_template":
        definition["sql_template"] = _caliber_template(ds, spec, filtered=bool(predicates))
    sql, _ = compile_metric_sql(definition, source=ds)
    dialect = dialect_of(ds.kind) or ds.kind
    try:
        bindings = params.slots_of(sql, dialect=dialect)
    except params.ParameterRefused as exc:
        raise MetricInvalid(str(exc), field="sql_template") from exc
    if ({slot.field for slot in bindings} != {f["name"] for f in spec["entry_fields"]}
            or any(slot.context != "quoted" for slot in bindings)):
        raise MetricInvalid("入口参数无法完整用于取数，请核对日期和维度筛选", field="sql_template")
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except sqlglot.errors.SqlglotError as exc:
        raise MetricInvalid("受管口径无法解析取数规则，请核对指标定义", field="sql_template") from exc
    if problem := scalar_problem(tree.sql()):
        raise MetricInvalid(problem, field="sql_template")
    if [expr.alias_or_name for expr in tree.expressions].count(spec["key"]) != 1:
        raise MetricInvalid("查询结果缺少唯一的指标同名列，无法确定口径取值", field="sql_template")
    return sql


async def promote_metric_to_caliber(
    session: AsyncSession,
    row: SemanticMetric,
) -> dict[str, Any]:
    """将 `SemanticMetric` 晋升转换为标准口径卡规范、工作流 `metrics` 节点载荷与可执行工作流图草稿。"""
    ds = await session.get(DataSource, row.source_id) if row.source_id else None
    if ds is None or not ds.enabled:
        raise MetricInvalid("请先启用指标所用的数据源，再创建受管口径", field="source_id")
    if row.status != "enabled":
        raise MetricInvalid("请先确认并启用指标，再创建受管口径", field="status")
    source_name = ds.name
    spec = to_caliber_card_spec(row)
    compiled_sql = _caliber_sql(ds, spec, await list_entities(session))
    fetch_tool = f"{QUERY_PREFIX}{source_name}"
    metrics_node = {
        "id": "caliber",
        "type": "metrics",
        "position": {"x": 600, "y": 160},
        "data": {
            "label": row.name,
            "config": dict(spec["card"]),
        },
    }
    fetch_node = {
        "id": "fetch",
        "type": "tool",
        "position": {"x": 340, "y": 160},
        "data": {
            "label": f"取数：{row.name}",
            "config": {
                "tool": fetch_tool,
                "args": {"sql": compiled_sql},
            },
        },
    }
    input_node = {
        "id": "in1",
        "type": "input",
        "position": {"x": 80, "y": 160},
        "data": {
            "label": "口径参数入口",
            "config": {"fields": list(spec.get("entry_fields") or [])},
        },
    }
    output_node = {
        "id": "out1",
        "type": "output",
        "position": {"x": 860, "y": 160},
        "data": {
            "label": "标准口径输出",
            "config": {
                "fields": [
                    {
                        "name": row.key,
                        "label": row.name,
                        "value": "{{ nodes.caliber.metrics[0].value }}",
                    }
                ],
                "metrics_from": ["caliber"],
            },
        },
    }
    graph_draft = {
        "nodes": [input_node, fetch_node, metrics_node, output_node],
        "edges": [
            {"id": "in1->fetch", "source": "in1", "target": "fetch"},
            {"id": "fetch->caliber", "source": "fetch", "target": "caliber"},
            {"id": "caliber->out1", "source": "caliber", "target": "out1"},
        ],
    }

    return {
        "metric": metric_to_dict(row, source_name=source_name),
        "caliber_spec": spec,
        "metrics_node": metrics_node,
        "caliber_draft": {
            "title": row.name,
            "datasource_id": row.source_id,
            "source_name": source_name,
            "sql": compiled_sql,
            "entry_fields": list(spec.get("entry_fields") or []),
            "metrics": list(spec.get("metrics") or []),
            "card": dict(spec["card"]),
            "graph_draft": graph_draft,
        },
    }


async def export_semantic_interchange(
    session: AsyncSession,
    *,
    fmt: str = "osi",
    source_id: str | None = None,
    status: str | None = None,
    metric_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """将语义指标库导出为 OSI JSON 或 dbt MetricFlow（JSON / YAML）标准结构。"""
    norm_fmt = str(fmt or "osi").strip().lower()
    if norm_fmt not in INTERCHANGE_FORMATS:
        allowed = "、".join(INTERCHANGE_FORMATS)
        raise MetricInvalid(f"不支持的语义互操作导出格式「{fmt}」，支持：{allowed}", field="format")

    rows = await list_metrics(session, source_id=source_id, status=status)
    if metric_ids:
        wanted = {str(x).strip() for x in metric_ids if str(x).strip()}
        rows = [r for r in rows if r.id in wanted or r.key in wanted]

    src_ids = {r.source_id for r in rows if r.source_id}
    sources_by_id: dict[str, DataSource] = {}
    if src_ids:
        ds_rows = (await session.execute(select(DataSource).where(DataSource.id.in_(src_ids)))).scalars().all()
        sources_by_id = {ds.id: ds for ds in ds_rows}

    if norm_fmt == "osi":
        models_map: dict[tuple[str, str], dict[str, Any]] = {}
        osi_metrics: list[dict[str, Any]] = []
        for r in rows:
            ds = sources_by_id.get(r.source_id)
            src_name = ds.name if ds is not None else ""
            dialect = ds.kind if ds is not None else "sqlite"
            tbl = r.table_name or "_template"
            model_key = (r.source_id or "", tbl)
            model_name = _slug_identifier(f"{src_name}_{tbl}" if src_name else tbl, fallback="semantic_model")

            if model_key not in models_map:
                models_map[model_key] = {
                    "name": model_name,
                    "datasource": {
                        "id": r.source_id,
                        "name": src_name,
                        "dialect": dialect,
                    },
                    "table_name": tbl,
                    "primary_time_dimension": r.date_column or None,
                    "dimensions": [],
                    "measures": [],
                }
            sm = models_map[model_key]
            if r.date_column and not sm["primary_time_dimension"]:
                sm["primary_time_dimension"] = r.date_column

            existing_dim_keys = {d["key"] for d in sm["dimensions"]}
            for d in r.dimensions or []:
                if isinstance(d, Mapping) and d.get("key") and d["key"] not in existing_dim_keys:
                    sm["dimensions"].append(
                        {
                            "key": str(d["key"]),
                            "label": str(d.get("label") or d["key"]),
                            "column": str(d.get("column") or d["key"]),
                            "type": "categorical",
                            "entity_key": str(d.get("entity_key") or ""),
                        }
                    )
                    existing_dim_keys.add(str(d["key"]))

            agg_type = infer_aggregation_type(r.sql_expression)
            sm["measures"].append(
                {
                    "name": f"{r.key}_measure",
                    "agg": _AGG_TO_METRICFLOW.get(agg_type, "sum"),
                    "expr": _extract_measure_expr(r.sql_expression),
                    "sql_expression": r.sql_expression,
                }
            )

            osi_metrics.append(
                {
                    "key": r.key,
                    "name": r.name,
                    "label": r.name,
                    "description": r.description or "",
                    "unit": r.unit or "",
                    "aliases": list(r.aliases or []),
                    "semantic_model": model_name,
                    "source_id": r.source_id,
                    "source_name": src_name,
                    "table_name": r.table_name,
                    "calc_mode": r.calc_mode or "expression",
                    "aggregation_type": agg_type,
                    "expression": r.sql_expression,
                    "sql_template": r.sql_template or "",
                    "time_dimension": r.date_column or "",
                    "default_time_grain": r.default_time_grain or "day",
                    "filter": r.filter_sql or "",
                    "dimensions": list(r.dimensions or []),
                    "links": list(getattr(r, "links", None) or []),
                    "status": r.status or "enabled",
                }
            )

        doc = {
            "osi_version": "1.0",
            "format": "osi",
            "vendor": "agentlab",
            "semantic_models": list(models_map.values()),
            "metrics": osi_metrics,
        }
        return {"format": "osi", "count": len(osi_metrics), "document": doc}

    # dbt MetricFlow 格式（semantic_models + metrics）
    mf_models_map: dict[tuple[str, str], dict[str, Any]] = {}
    mf_metrics: list[dict[str, Any]] = []

    for r in rows:
        ds = sources_by_id.get(r.source_id)
        src_name = ds.name if ds is not None else ""
        tbl = r.table_name or "custom_query"
        model_key = (r.source_id or "", tbl)
        model_name = _slug_identifier(tbl, fallback="semantic_model")

        if model_key not in mf_models_map:
            sm_obj: dict[str, Any] = {
                "name": model_name,
                "description": f"物理表 {tbl} 的语义模型",
                "model": f"ref('{tbl}')",
                "defaults": {"agg_time_dimension": r.date_column} if r.date_column else {},
                "entities": [],
                "dimensions": [],
                "measures": [],
                "meta": {
                    "source_id": r.source_id,
                    "source_name": src_name,
                    "table_name": r.table_name,
                },
            }
            if r.date_column:
                grain = r.default_time_grain if r.default_time_grain in TIME_GRAINS and r.default_time_grain != "none" else "day"
                sm_obj["dimensions"].append(
                    {
                        "name": r.date_column,
                        "type": "time",
                        "expr": r.date_column,
                        "type_params": {"time_granularity": grain},
                    }
                )
            mf_models_map[model_key] = sm_obj

        sm_entry = mf_models_map[model_key]
        existing_dims = {d["name"] for d in sm_entry["dimensions"]}
        existing_ents = {e["name"] for e in sm_entry["entities"]}

        for d in r.dimensions or []:
            if not isinstance(d, Mapping) or not d.get("key"):
                continue
            d_key = str(d["key"])
            d_col = str(d.get("column") or d_key)
            ent_key = str(d.get("entity_key") or "").strip()
            if ent_key and ent_key not in existing_ents:
                sm_entry["entities"].append(
                    {
                        "name": ent_key,
                        "type": "foreign",
                        "expr": d_col,
                    }
                )
                existing_ents.add(ent_key)
            if d_key not in existing_dims:
                sm_entry["dimensions"].append(
                    {
                        "name": d_key,
                        "label": str(d.get("label") or d_key),
                        "type": "categorical",
                        "expr": d_col,
                        **({"meta": {"entity_key": ent_key}} if ent_key else {}),
                    }
                )
                existing_dims.add(d_key)

        agg_type = infer_aggregation_type(r.sql_expression)
        measure_name = f"{r.key}_measure"
        is_simple = (r.calc_mode or "expression") == "expression" and agg_type in _AGG_TO_METRICFLOW
        if is_simple:
            sm_entry["measures"].append(
                {
                    "name": measure_name,
                    "agg": _AGG_TO_METRICFLOW[agg_type],
                    "expr": _extract_measure_expr(r.sql_expression),
                    "description": r.description or r.name,
                }
            )
            metric_type = "simple"
            type_params: dict[str, Any] = {"measure": measure_name}
        else:
            sm_entry["measures"].append(
                {
                    "name": measure_name,
                    "agg": "sum",
                    "expr": "1",
                    "description": r.description or r.name,
                }
            )
            metric_type = "derived"
            type_params = {
                "expr": r.sql_expression,
                "measures": [{"name": measure_name}],
            }

        mf_metric: dict[str, Any] = {
            "name": r.key,
            "label": r.name,
            "description": r.description or "",
            "type": metric_type,
            "type_params": type_params,
            "meta": {
                "unit": r.unit or "",
                "aliases": list(r.aliases or []),
                "calc_mode": r.calc_mode or "expression",
                "sql_expression": r.sql_expression,
                "sql_template": r.sql_template or "",
                "default_time_grain": r.default_time_grain or "day",
                "source_id": r.source_id,
                "source_name": src_name,
                "table_name": r.table_name,
                "date_column": r.date_column or "",
                "links": list(getattr(r, "links", None) or []),
            },
        }
        if r.filter_sql:
            mf_metric["filter"] = r.filter_sql
        mf_metrics.append(mf_metric)

    mf_doc = {
        "semantic_models": list(mf_models_map.values()),
        "metrics": mf_metrics,
    }
    yaml_text = yaml.safe_dump(mf_doc, allow_unicode=True, sort_keys=False)
    return {
        "format": "metricflow_yaml" if norm_fmt in ("metricflow_yaml", "yaml") else "metricflow",
        "count": len(mf_metrics),
        "document": mf_doc,
        "yaml": yaml_text,
    }


def _parse_raw_interchange_input(
    document: Mapping[str, Any] | None,
    content: str | None,
) -> dict[str, Any]:
    if isinstance(document, Mapping) and document:
        return dict(document)

    raw_text = str(content or "").strip()
    if not raw_text:
        raise MetricInvalid("请提供待导入的 JSON 或 YAML 内容（document 或 content）", field="content")

    try:
        parsed_json = json.loads(raw_text)
        if isinstance(parsed_json, Mapping):
            return dict(parsed_json)
        if isinstance(parsed_json, list):
            return {"metrics": parsed_json}
    except ValueError:
        pass

    try:
        docs = [d for d in yaml.safe_load_all(raw_text) if isinstance(d, Mapping)]
    except yaml.YAMLError as exc:
        raise MetricInvalid(f"无法解析导入的 JSON 或 YAML 文档：{exc}", field="content") from exc

    if not docs:
        raise MetricInvalid("导入文档内容为空或结构不合法，需包含 semantic_models 或 metrics", field="content")

    merged: dict[str, Any] = {"semantic_models": [], "metrics": []}
    for d in docs:
        for k, v in d.items():
            if k in ("semantic_models", "metrics") and isinstance(v, list):
                merged[k].extend(v)
            elif k not in merged:
                merged[k] = v
    return merged


def _parse_table_from_model_ref(sm: Mapping[str, Any]) -> str:
    meta = sm.get("meta") if isinstance(sm.get("meta"), Mapping) else {}
    if meta.get("table_name"):
        return str(meta["table_name"]).strip()
    if sm.get("table_name"):
        return str(sm["table_name"]).strip()
    model_str = str(sm.get("model") or sm.get("node_relation", {}).get("alias") or "").strip()
    if model_str:
        m_ref = _DBT_REF_RE.search(model_str)
        if m_ref:
            return m_ref.group(1).strip()
        m_src = _DBT_SOURCE_RE.search(model_str)
        if m_src:
            return m_src.group(1).strip()
        return model_str.strip("'\"` ")
    return str(sm.get("name") or "").strip()


async def _resolve_target_datasource(
    session: AsyncSession,
    *,
    explicit_source_id: str | None,
    candidate_hints: Sequence[str],
    all_sources: Sequence[DataSource],
) -> DataSource:
    by_id = {ds.id: ds for ds in all_sources}
    by_name_lower = {ds.name.lower(): ds for ds in all_sources}

    if explicit_source_id:
        clean = explicit_source_id.strip()
        ds = by_id.get(clean) or by_name_lower.get(clean.lower())
        if ds is None:
            raise MetricInvalid(f"找不到指定的数据源「{clean}」", field="source_id")
        return ds

    for hint in candidate_hints:
        h = str(hint or "").strip()
        if not h:
            continue
        ds = by_id.get(h) or by_name_lower.get(h.lower())
        if ds is not None:
            return ds

    enabled_sources = [ds for ds in all_sources if ds.enabled]
    if len(enabled_sources) == 1:
        return enabled_sources[0]
    if len(all_sources) == 1:
        return all_sources[0]

    raise MetricInvalid("导入文档未匹配到唯一数据源，请在请求中指定目标数据源（source_id）", field="source_id")


def _extract_candidate_metric_defs(
    parsed_doc: Mapping[str, Any],
    *,
    fmt: str,
) -> tuple[str, list[dict[str, Any]]]:
    norm_fmt = str(fmt or "auto").strip().lower()
    raw_models = parsed_doc.get("semantic_models") if isinstance(parsed_doc.get("semantic_models"), list) else []
    raw_metrics = parsed_doc.get("metrics") if isinstance(parsed_doc.get("metrics"), list) else []

    is_osi = (
        norm_fmt == "osi"
        or bool(parsed_doc.get("osi_version"))
        or str(parsed_doc.get("format") or "").lower() == "osi"
        or any(isinstance(m, Mapping) and ("expression" in m or "sql_expression" in m) and "type_params" not in m for m in raw_metrics)
    )
    if norm_fmt in ("metricflow", "metricflow_yaml", "yaml"):
        is_osi = False

    if is_osi:
        models_by_name = {
            str(sm.get("name") or "").strip(): sm
            for sm in raw_models
            if isinstance(sm, Mapping) and sm.get("name")
        }
        items: list[dict[str, Any]] = []
        for m in raw_metrics:
            if not isinstance(m, Mapping):
                continue
            sm = models_by_name.get(str(m.get("semantic_model") or "").strip(), {})
            ds_info = sm.get("datasource") if isinstance(sm.get("datasource"), Mapping) else {}
            raw_key = str(m.get("key") or m.get("name") or "").strip()
            key = _slug_identifier(raw_key, fallback="osi_metric")
            name = str(m.get("label") or m.get("name") or key).strip()
            table_name = str(m.get("table_name") or sm.get("table_name") or "").strip()
            dims_in = m.get("dimensions") if isinstance(m.get("dimensions"), list) else sm.get("dimensions")
            dims_out: list[dict[str, str]] = []
            for d in dims_in or []:
                if isinstance(d, Mapping) and (d.get("column") or d.get("key") or d.get("name")):
                    d_col = str(d.get("column") or d.get("expr") or d.get("key") or d.get("name")).strip()
                    d_key = _slug_identifier(str(d.get("key") or d.get("name") or d_col), fallback="dim")
                    dims_out.append(
                        {
                            "key": d_key,
                            "label": str(d.get("label") or d_key),
                            "column": d_col,
                            "entity_key": str(d.get("entity_key") or ""),
                        }
                    )
            try:
                osi_filter = _clean_metricflow_filter(m.get("filter", m.get("filter_sql")))
            except MetricInvalid as exc:
                items.append({"key": key, "_error": str(exc)})
                continue
            grain = str(m.get("default_time_grain") or "day").strip().lower()
            if grain not in TIME_GRAINS:
                items.append({"key": key, "_error": f"无法转换统计粒度「{grain}」"})
                continue
            items.append(
                {
                    "key": key,
                    "name": name,
                    "aliases": [str(a).strip() for a in (m.get("aliases") or []) if str(a).strip()],
                    "description": str(m.get("description") or "").strip(),
                    "unit": str(m.get("unit") or "").strip(),
                    "calc_mode": str(m.get("calc_mode") or ("sql_template" if m.get("sql_template") else "expression")).strip(),
                    "table_name": table_name,
                    "sql_expression": str(m.get("expression") or m.get("sql_expression") or "").strip(),
                    "sql_template": str(m.get("sql_template") or "").strip(),
                    "date_column": str(m.get("time_dimension") or m.get("date_column") or sm.get("primary_time_dimension") or "").strip(),
                    "filter_sql": osi_filter,
                    "dimensions": dims_out,
                    "links": [dict(lk) for lk in (m.get("links") or []) if isinstance(lk, Mapping)],
                    "default_time_grain": grain,
                    "_source_hints": [
                        m.get("source_id"),
                        m.get("source_name"),
                        m.get("datasource_name"),
                        ds_info.get("id"),
                        ds_info.get("name"),
                    ],
                }
            )
        return "osi", items

    # 解析 dbt MetricFlow（semantic_models + metrics）
    duplicate_measures: set[str] = set()
    measure_index: dict[str, tuple[Mapping[str, Any], Mapping[str, Any]]] = {}
    models_list: list[Mapping[str, Any]] = [sm for sm in raw_models if isinstance(sm, Mapping)]
    for sm in models_list:
        for ms in sm.get("measures") or []:
            if isinstance(ms, Mapping) and ms.get("name"):
                name = str(ms["name"]).strip()
                if name in measure_index:
                    duplicate_measures.add(name)
                measure_index[name] = (ms, sm)

    def _model_metadata(
        sm: Mapping[str, Any], agg_time: str,
    ) -> tuple[str, str, str, list[dict[str, str]], list[Any]]:
        tbl = _parse_table_from_model_ref(sm)
        date_col = ""
        grain = "none"
        cat_dims: list[dict[str, str]] = []

        entity_by_expr: dict[str, str] = {}
        for ent in sm.get("entities") or []:
            if isinstance(ent, Mapping) and ent.get("name"):
                ent_type = str(ent.get("type") or "").lower()
                ent_expr = str(ent.get("expr") or ent["name"]).strip()
                if ent_type in ("foreign", "primary", "unique", "natural"):
                    entity_by_expr[ent_expr.lower()] = str(ent["name"]).strip()

        for d in sm.get("dimensions") or []:
            if not isinstance(d, Mapping) or not d.get("name"):
                continue
            d_type = str(d.get("type") or "categorical").strip().lower()
            d_name = str(d["name"]).strip()
            d_expr = str(d.get("expr") or d_name).strip()
            if d_type == "time":
                if agg_time and d_name != agg_time:
                    continue
                if date_col:
                    raise MetricInvalid("有多个统计日期，请明确指定唯一的时间维度", field="date_column")
                date_col = d_expr
                tp = d.get("type_params") if isinstance(d.get("type_params"), Mapping) else {}
                grain = str(tp.get("time_granularity") or "day").strip().lower()
                if not date_col or grain not in TIME_GRAINS or grain == "none":
                    raise MetricInvalid(f"时间维度「{d_name}」无有效的时间列或粒度", field="date_column")
            else:
                d_meta = d.get("meta") if isinstance(d.get("meta"), Mapping) else {}
                ent_key = str(d_meta.get("entity_key") or entity_by_expr.get(d_expr.lower()) or "").strip()
                cat_dims.append(
                    {
                        "key": _slug_identifier(d_name, fallback="dim"),
                        "label": str(d.get("label") or d.get("description") or d_name).strip(),
                        "column": d_expr,
                        "entity_key": ent_key,
                    }
                )

        if not date_col and agg_time:
            raise MetricInvalid(f"找不到声明的时间维度「{agg_time}」", field="date_column")
        sm_meta = sm.get("meta") if isinstance(sm.get("meta"), Mapping) else {}
        hints = [sm_meta.get("source_id"), sm_meta.get("source_name")]
        return tbl, date_col, grain, cat_dims, hints

    items = []
    # 同时支持 semantic_models 里声明了 create_metric: true 的内联度量
    for sm in models_list:
        for ms in sm.get("measures") or []:
            if isinstance(ms, Mapping) and ms.get("create_metric") is True and ms.get("name"):
                raw_metrics = [
                    *raw_metrics,
                    {
                        "name": ms["name"],
                        "label": ms.get("label") or ms["name"],
                        "description": ms.get("description") or "",
                        "type": "simple",
                        "type_params": {"measure": ms["name"]},
                    },
                ]

    seen_keys: set[str] = set()
    for m in raw_metrics:
        if not isinstance(m, Mapping) or not (m.get("name") or m.get("key")):
            continue
        raw_name = str(m.get("name") or m.get("key")).strip()
        key = _slug_identifier(raw_name, fallback="mf_metric")
        if key in seen_keys:
            continue
        seen_keys.add(key)

        label = str(m.get("label") or raw_name).strip()
        desc = str(m.get("description") or "").strip()
        m_type = str(m.get("type") or "simple").strip().lower()
        tp = m.get("type_params") if isinstance(m.get("type_params"), Mapping) else {}
        m_meta = m.get("meta") if isinstance(m.get("meta"), Mapping) else {}

        try:
            sql_expr, primary_sm, extra_filter, agg_time = _resolve_measure_expression(
                m_type, tp, measure_index, duplicate_measures, str(m_meta.get("sql_expression") or "").strip(),
            )
            tbl, sm_date_col, sm_grain, sm_dims, sm_hints = _model_metadata(primary_sm, agg_time)
            top_filter = _clean_metricflow_filter(m.get("filter"), primary_sm)
        except MetricInvalid as exc:
            items.append({"key": key, "_error": str(exc)})
            continue

        table_name = str(m_meta.get("table_name") or tbl).strip()
        date_column = str(m_meta.get("date_column", sm_date_col) or "").strip()
        # Native round trips can carry several clocks for a shared physical table.
        # A bare metadata hint must not replace a declared measure time dimension.
        native = m_meta.get("sql_expression") and m_meta.get("source_id") and m_meta.get("table_name")
        if date_column != sm_date_col and not native:
            items.append({"key": key, "_error": "指标日期与度量来源的时间维度不一致"})
            continue
        grain = str(m_meta.get("default_time_grain") or sm_grain or "day").strip().lower()
        if grain not in TIME_GRAINS:
            items.append({"key": key, "_error": f"无法转换统计粒度「{grain}」"})
            continue

        merged_filter = _conjunction([top_filter, extra_filter])

        items.append(
            {
                "key": key,
                "name": label,
                "aliases": [str(a).strip() for a in (m_meta.get("aliases") or []) if str(a).strip()],
                "description": desc,
                "unit": str(m_meta.get("unit") or "").strip(),
                "calc_mode": str(m_meta.get("calc_mode") or ("sql_template" if m_meta.get("sql_template") else "expression")).strip(),
                "table_name": table_name,
                "sql_expression": sql_expr,
                "sql_template": str(m_meta.get("sql_template") or "").strip(),
                "date_column": date_column,
                "filter_sql": merged_filter,
                "dimensions": sm_dims,
                "links": [dict(lk) for lk in (m_meta.get("links") or []) if isinstance(lk, Mapping)],
                "default_time_grain": grain,
                "_source_hints": [
                    m_meta.get("source_id"),
                    m_meta.get("source_name"),
                    *sm_hints,
                ],
            }
        )

    return "metricflow", items


async def import_semantic_interchange(
    session: AsyncSession,
    *,
    document: Mapping[str, Any] | None = None,
    content: str | None = None,
    fmt: str = "auto",
    source_id: str | None = None,
    overwrite: bool = True,
    status: str = "enabled",
    dry_run: bool = False,
    actor: str | None = None,
) -> dict[str, Any]:
    """导入 OSI JSON 或 dbt MetricFlow（JSON / YAML）语义模型与指标定义，自动对齐数据源并持久化。"""
    parsed_doc = _parse_raw_interchange_input(document, content)
    detected_format, candidates = _extract_candidate_metric_defs(parsed_doc, fmt=fmt)
    if not candidates:
        raise MetricInvalid("导入文档中未找到可识别的语义指标定义（metrics）", field="metrics")

    all_sources = list((await session.execute(select(DataSource))).scalars().all())
    existing_rows = await list_metrics(session)
    existing_by_key = {r.key: r for r in existing_rows}

    created: list[dict[str, Any]] = []
    updated: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []

    for item in candidates:
        raw_key = str(item.get("key") or "metric").strip()
        if item.get("_error"):
            skipped.append({"key": raw_key, "reason": item["_error"]})
            continue
        hints = list(item.pop("_source_hints", []) or [])
        try:
            key = normalize_metric_key(raw_key)
            ds = await _resolve_target_datasource(
                session,
                explicit_source_id=source_id,
                candidate_hints=hints,
                all_sources=all_sources,
            )
            payload = {
                **item,
                "key": key,
                "source_id": ds.id,
                "status": status if status in ("enabled", "draft", "disabled") else "enabled",
                "source": "human",
            }
            existing = existing_by_key.get(key)
            if existing is not None and not overwrite:
                skipped.append({"key": key, "reason": f"指标标识「{key}」已存在，未开启覆盖选项"})
                continue
            if dry_run:
                if existing is not None:
                    from app.data.metric_governance import metric_consumers

                    (await metric_consumers(session, [existing]))[existing.key].require_unused()
                _, checked = await _normalize_metric_payload(session, payload, existing=existing)
                target = updated if existing is not None else created
                target.append({**checked, "source_name": ds.name})
                continue

            async with session.begin_nested():
                if existing is not None:
                    row, resolved_ds = await update_metric(session, existing.id, payload, actor=actor)
                    updated.append(metric_to_dict(row, source_name=resolved_ds.name))
                else:
                    row, resolved_ds = await create_metric(session, payload, actor=actor)
                    existing_by_key[row.key] = row
                    created.append(metric_to_dict(row, source_name=resolved_ds.name))
        except (MetricInvalid, MetricConflict) as exc:
            skipped.append({"key": raw_key, "reason": str(exc)})

    if not dry_run:
        await session.commit()

    return {
        "detected_format": detected_format,
        "dry_run": dry_run,
        "created": created,
        "updated": updated,
        "skipped": skipped,
        "total_processed": len(candidates),
    }
