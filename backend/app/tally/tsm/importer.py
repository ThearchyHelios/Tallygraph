"""Conservative translators. Unknown aggregations, windows and SQL never become SUM."""
from __future__ import annotations

from typing import Any

import sqlglot
from sqlglot import exp

from ..contracts import Json, Refusal, digest, number, require
from .binding import Definition


def signature(metric: Any) -> str:
    return digest({name: getattr(metric, name) for name in
                   ("id", "source_id", "key", "name", "description", "unit", "dimensions", "sql_expression",
                    "sql_template", "table_name", "date_column", "filter_sql", "calc_mode", "default_time_grain")})


def _column(node: exp.Expression) -> str:
    require(isinstance(node, exp.Column) and not node.table and not node.db and not node.catalog,
            "expression_column", "暂不能自动证明派生列或跨表列的事实身份，请逐列确认。")
    return node.name


def predicates(tree: exp.Expression) -> list[Json]:
    if isinstance(tree, exp.Paren):
        return predicates(tree.this)
    if isinstance(tree, exp.And):
        return predicates(tree.this) + predicates(tree.expression)
    ops = {exp.EQ: "eq", exp.NEQ: "ne", exp.GT: "gt", exp.GTE: "ge", exp.LT: "lt", exp.LTE: "le",
           exp.In: "in", exp.Is: "is_null"}
    require(type(tree) in ops, "filter_manual", "此过滤表达式需手工映射，不能忽略。")
    args = tree.expressions if isinstance(tree, exp.In) else [tree.expression]
    values = []
    for v in args:
        if isinstance(tree, exp.Is) and isinstance(v, exp.Null):
            continue
        require(isinstance(v, exp.Literal) and (v.is_string or v.is_int),
                "filter_manual", "仅自动转换文字、整数和空值条件。")
        values.append(str(v.this) if v.is_string else int(v.this))
    require(not isinstance(tree, exp.In) or values, "filter_subquery", "子查询不能当作成员枚举。")
    return [{"column": _column(tree.this), "op": ops[type(tree)], "values": values}]


def parse(raw: str, dialect: str) -> exp.Expression:
    try:
        trees = sqlglot.parse(raw, read={"postgresql": "postgres"}.get(dialect, dialect))
    except (ValueError, sqlglot.errors.SqlglotError) as exc:
        raise Refusal("expression_parse", "无法将当前 SQL 无损转换为有序公式。") from exc
    require(len(trees) == 1 and trees[0] and len(list(trees[0].walk())) <= 100,
            "expression_complexity", "只接受单个有界表达式。")
    return trees[0]


def native(metric: Any, dialect: str, *, owner: str) -> Json:
    require(metric.calc_mode == "expression" and metric.date_column and metric.table_name,
            "manual_binding", "参数化模板或无业务日期指标需要显式绑定，未自动提取事实。")
    fields, measures, formulas = {}, {}, {}
    operators = {exp.Mul: "multiply", exp.Div: "divide", exp.Add: "add", exp.Sub: "subtract"}
    aggs = {exp.Sum: "sum", exp.Min: "min", exp.Max: "max", exp.Count: "count"}
    memo = {}

    def visit(node: exp.Expression) -> str:
        if isinstance(node, exp.Paren):
            return visit(node.this)
        if node.sql() in memo:
            return memo[node.sql()]
        if type(node) in aggs:
            key = f"m{len(measures) + 1}"
            op = aggs[type(node)]
            if op == "count" and isinstance(node.this, exp.Distinct) and len(node.this.expressions) == 1:
                op = "distinct"
                fields[key] = _column(node.this.expressions[0])
            elif op == "count":
                require(isinstance(node.this, exp.Star), "nullable_count", "COUNT(列) 的空值规则需单独确认。")
            else:
                fields[key] = _column(node.this)
            measures[key] = {"label": node.sql(), "fact": "source", "state": op, "missing": "skip"}
        elif type(node) in operators:
            rhs = node.expression
            if isinstance(node, exp.Div) and isinstance(rhs, exp.Nullif):
                require(isinstance(rhs.expression, exp.Literal) and rhs.expression.this == "0",
                        "manual_domain", "特殊空值约定需单独确认。")
                rhs = rhs.this
            args = [visit(node.this), visit(rhs)]
            key = f"f{len(formulas) + 1}"
            formulas[key] = {"label": node.sql(), "op": operators[type(node)], "inputs": args}
        elif isinstance(node, exp.Literal) and not node.is_string:
            key = f"f{len(formulas) + 1}"
            number(node.this)
            formulas[key] = {"label": node.this, "op": "constant", "value": node.this}
        else:
            raise Refusal("manual_expression", "此聚合、窗口或表达式需人工建模。原生实现仍可独立使用。")
        memo[node.sql()] = key
        return key

    root = parse(metric.sql_expression, dialect)
    percent = metric.unit.strip() in {"%", "％"}
    if percent and isinstance(root, exp.Mul):
        if isinstance(root.this, exp.Literal) and number(root.this.this) == 100:
            root = root.expression
        elif isinstance(root.expression, exp.Literal) and number(root.expression.this) == 100:
            root = root.this
    output = visit(root)
    dims = {d["key"]: {"label": d["label"] or d["key"], "entity": d.get("entity_key") or d["key"],
                       "role": d["key"]} for d in metric.dimensions}
    roles = {d["key"]: {"column": d["column"]} for d in metric.dimensions}
    where = predicates(parse(metric.filter_sql, dialect)) if metric.filter_sql.strip() else []
    definition = Definition.model_validate({
        "model": {"object_id": metric.key, "name": metric.name, "description": metric.description,
                  "owner": owner, "basis": f"原生指标 {metric.key}", "population": "通过批准筛选条件的来源行",
                  "aliases": metric.aliases, "unit": metric.unit, "dimensions": dims,
                  "format": "percent" if percent else "number",
                  "policy": {"compare": "percentage_points" if percent else "difference"},
                  "measures": measures, "formulas": formulas, "output": output,
                  "facts": {"source": {"label": metric.name, "grain": "来源行"}}},
        "binding": {"basis": f"独立指标修订 {metric.version}", "implementations": [{
            "kind": "tables", "key": "native", "native_metric": {
                "id": metric.id, "revision": metric.version, "definition_hash": signature(metric)},
            "facts": {"source": {"source_id": metric.source_id, "table": metric.table_name, "fields": fields,
                                 "date_column": metric.date_column, "roles": roles, "predicates": where}}}]}})
    notes = ["请确认来源行是否为计入单元、日期列语义、空值处理、单位与分母定义域。"]
    if percent:
        notes.append("按 0.56 表示 56% 保存，请核对原表达式是否需要移除百分制乘数。")
    if metric.links:
        notes.append("原指标关系仅作为建模线索，未自动升级为公式或因果依据。")
    return {"definition": definition.wire(), "status": "review", "notes": notes}
