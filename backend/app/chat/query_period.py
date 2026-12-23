"""问数直写 SQL 的日期与粒度核对。只接受能从单层 SELECT 证明的时间条件，不执行 SQL。"""
from __future__ import annotations

import re
from datetime import date
from functools import lru_cache

import sqlglot
from sqlglot import exp

from app.data import catalog, coverage, sql_semantics
from app.data.names import name_key
from app.data.sqlcheck import _conjuncts, _unparen, dialect_of


_LABELS = {"day": "日", "week": "周", "month": "月", "quarter": "季度", "year": "年", "hour": "小时"}
_COMPLEX = "无法核对这条 SQL 的时间范围，请用单表单层 SELECT，在 WHERE 中明确给出业务日期的起止条件。"


def _shape(expr: exp.Expression) -> str:
    """单表且已确认列名后，忽略列的引号、表别名和函数名大小写，保留运算与格式串。"""
    def normalize(node: exp.Expression) -> exp.Expression:
        if isinstance(node, exp.Column):
            return exp.column("d")
        if isinstance(node, exp.Anonymous):
            node.set("this", node.name.upper())
        return node

    return sql_semantics._fingerprint(expr.transform(normalize))


@lru_cache(maxsize=8)
def _buckets(read: str) -> dict[str, str]:
    """与指标编译器共用分桶定义，并识别常见的手写等价形式。比较语法树，避免只看函数名。"""
    from app.data.semantic_metrics import _date_bucket_expr

    rules = {g: [_date_bucket_expr("d", g, read, temporal_kind=kind) for kind in ("date", "text")]
             for g in _LABELS}
    if read == "sqlite":
        rules["week"] += ["date(d,'weekday 0','-6 days')", "date(d,'-6 days','weekday 1')",
                          "strftime('%G-%V',d)", "strftime('%G-W%V',d)"]
        rules["calendar_week"] = ["strftime('%Y-%W',d)", "strftime('%Y-W%W',d)", "strftime('%W',d)"]
        rules["month"] += ["date(d,'start of month')"]
        rules["year"] += ["date(d,'start of year')"]
    if read in ("sqlite", "mysql", "doris", "starrocks"):
        fmt = "strftime('{0}',d)" if read == "sqlite" else "date_format(d,'{0}')"
        rules["hour_of_day"] = [fmt.format("%H"), fmt.format("%H:00")]
        for g, mask in (("year", "%Y"), ("month", "%Y-%m"), ("day", "%Y-%m-%d"), ("hour", "%Y-%m-%d %H")):
            rules[g].append(fmt.format(mask))
        rules["hour"] += [fmt.format("%Y-%m-%d %H:00"), fmt.format("%Y-%m-%d %H:00:00")]
    if read == "mysql":
        rules["week"] += ["yearweek(d,3)", "date_format(d,'%x-%v')", "date_format(d,'%x-W%v')",
                          "date_sub(date(d), interval weekday(d) day)"]
        rules["hour_of_day"].append("hour(d)")
        rules["year"].append("year(d)")
    if read in ("doris", "starrocks"):
        for g in _LABELS:
            rules[g].append(f"date_trunc('{g}',d)")
    if read == "postgres":
        for g in _LABELS:
            rules[g].append(f"date_trunc('{g}',d)")
            if g != "hour":
                rules[g].append(f"date_trunc('{g}',d)::date")
        rules["week"] += ["to_char(d,'IYYY-IW')", "to_char(d,'IYYY-\"W\"IW')"]
        rules["year"].append("extract(year from d)")
        rules["hour_of_day"] = ["extract(hour from d)"]
    if read == "oracle":
        rules["day"].append("trunc(d)")
        for g, unit in (("week", "IW"), ("month", "MM"), ("quarter", "Q"), ("year", "YYYY"), ("hour", "HH24")):
            rules[g].append(f"trunc(d,'{unit}')")
    else:
        rules["day"].append("date(d)")
        if read != "sqlite":  # SQLite 的 CAST AS DATE 取到的是年份。
            rules["day"].append("cast(d as date)")
    for grain, width in (("year", 4), ("month", 7), ("day", 10), ("hour", 13)):
        rules[grain].append(f"substr(d,1,{width})")
    return {_shape(sqlglot.parse_one(sql, read=read)): grain for grain, forms in rules.items() for sql in forms}


def _datetime_column(column: str) -> bool:
    words = catalog.name_words(column)
    return bool(words and words[-1] in {"time", "datetime", "timestamp", "ts", "at"}) or column.endswith(("时间", "时刻"))


def _bucket(expr: exp.Expression, column: str, read: str) -> str | None:
    expr = _unparen(expr)
    if {name_key(c.name) for c in expr.find_all(exp.Column)} != {column}:
        return None
    if isinstance(expr, exp.Column):
        return None if _datetime_column(column) else "day"
    return _buckets(read).get(_shape(expr))


def _bound(expr: exp.Expression, read: str, op: str) -> date | None:
    """只认确定的日期字面量。带时刻的界只接受午夜起点与不含终点的写法。"""
    node = _unparen(expr)
    if isinstance(node, exp.Cast) and read != "sqlite" and node.to.this in {
        exp.DataType.Type.DATE, exp.DataType.Type.TIMESTAMP,
    }:
        node = node.this
    elif isinstance(node, (exp.DateStrToDate, exp.TsOrDsToDate, exp.Date)) and not (
            node.args.get("zone") or node.args.get("expressions") or node.args.get("format")):
        node = node.this
    elif isinstance(node, exp.StrToDate) and node.args.get("format") == exp.Literal.string("%Y-%m-%d"):
        node = node.this
    if not isinstance(node, exp.Literal) or not node.is_string:
        return None
    text = node.this
    if op in (">=", "<"):
        text = re.sub(r"[ T]00:00(?::00(?:\.0+)?)?$", "", text)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return None
    return date.fromisoformat(text)


def _window(query: exp.Select, column: str, read: str, start: date | None, end: date | None) -> str:
    """每个日期谓词都必须成立。OR、NOT、移动日期、额外收窄日期的条件均不能充当边界。"""
    where = query.args.get("where")
    lower = upper = None
    hint = f"请用业务日期列「{column}」筛选 {start or '不限'} 至 {end or '不限'}（含首尾），不要改查最新日期。"
    for cond in _conjuncts(where.this if where else None):
        if not any(name_key(c.name) == column for c in cond.find_all(exp.Column)) and not sql_semantics._window_like(cond):
            continue
        parsed = coverage._condition(cond)
        if not parsed or cond.args.get("symmetric"):
            return "日期条件请使用 AND 连接的明确上下界或 BETWEEN。" + hint
        col, subject, pairs, _ = parsed
        bare = isinstance(_unparen(subject), exp.Column)
        if name_key(col.name) != column or (not bare and _bucket(subject, column, read) != "day"):
            return "日期列或日期换算与问题不符。" + hint
        for op, value in pairs:
            bound = _bound(value, read, op)
            if bound is None or op not in ("=", ">=", "<=", "<"):
                return "请使用 YYYY-MM-DD 的固定日期边界。" + hint
            if op in ("=", "<=") and bare and _datetime_column(column):
                return "时间戳请用 >= 起始日且 < 结束日的次日，避免遗漏末日数据。" + hint
            if op in ("=", ">="):
                if start and bound != start:
                    return "日期下界不符。" + hint
                lower = bound
            if op in ("=", "<=", "<"):
                if end and bound.toordinal() != end.toordinal() + (op == "<"):
                    return "日期上界不符。" + hint
                upper = bound
    if (start and not lower) or (end and not upper):
        return "缺少日期下界或上界。" + hint
    return ""


def _group_key(expr: exp.Expression, outputs: list[exp.Expression], column: str) -> exp.Expression | None:
    expr = _unparen(expr)
    if isinstance(expr, exp.Literal) and expr.is_int:
        n = int(expr.this)
        return outputs[n - 1].unalias() if 1 <= n <= len(outputs) else None
    if isinstance(expr, exp.Column) and not expr.table and name_key(expr.name) != column:
        aliases = [item.this for item in outputs if item.alias and name_key(item.alias) == name_key(expr.name)]
        if aliases:
            return aliases[0] if len(aliases) == 1 else None
    return expr


def _period_count(start: date, end: date, grain: str) -> int:
    """包括起止日所在的不完整周/月，周一为每周第一天。"""
    days = (end - start).days + 1
    if grain == "hour":
        return days * 24
    if grain == "day":
        return days
    if grain == "week":
        return (days + start.weekday() + 6) // 7
    step = {"month": 1, "quarter": 3, "year": 12}[grain]
    return ((end.year - start.year) * (12 // step) + (end.month - 1) // step - (start.month - 1) // step + 1)


def _grouping(query: exp.Select, column: str, read: str, start: date | None, end: date | None, grain: str) -> str:
    if grain != "total" and grain not in _LABELS:
        return "无法识别要求的时间粒度。"
    # MAX(业务日期) 只能说明更新到哪天，不能充当用户要查的汇总值。
    aggregates = [agg for item in query.expressions for agg in item.find_all(exp.AggFunc)]
    if all(isinstance(agg, (exp.Max, exp.Min)) and any(name_key(c.name) == column for c in agg.find_all(exp.Column))
           for agg in aggregates):
        return "请按要求汇总指标，不能以明细或最近一条记录代替。"
    group = query.args.get("group")
    if group and any(v for k, v in group.args.items() if k != "expressions"):
        return "请使用明确的 GROUP BY 分组键，不要混合多个汇总层级。"
    # 明确要求单一汇总时，只能有对应的一组。另含业务维度的问题传 grain=None，仅核对范围。
    plain = [item.unalias() for item in query.expressions
             if any(c.find_ancestor(exp.AggFunc) is None for c in item.find_all(exp.Column, exp.Star))]
    if grain == "total":
        return "请返回整个时间范围的合计，去掉 GROUP BY 分组和明细列。" if group or plain else ""
    tip = f"请用业务日期列「{column}」按{_LABELS[grain]}分组，并在 SELECT 中展示同一时间粒度。"
    if not group or len(group.expressions) != 1 or not plain:
        return tip
    key = _group_key(group.expressions[0], query.expressions, column)
    if key is None:
        return tip
    actual = _bucket(key, column, read)
    if actual == "calendar_week" and grain == "week":
        if not (start and end and start.year == end.year):
            return "跨年按周统计请用周一日期或 ISO 周年和周号，不能按自然年拆分同一周。"
        actual = "week"
    if actual == "hour_of_day" and start and start == end:
        actual = "hour"
    if actual != grain or any(not _bucket(item, column, read) or _shape(item) != _shape(key) for item in plain):
        return tip
    limit = query.args.get("limit")
    if limit:
        needed = _period_count(start, end, grain) if start and end else 2
        if not limit.expression or not limit.expression.is_int or int(limit.expression.this) < needed:
            return "请返回整个范围内的各期数据，行数限制可能截断查询结果。"
    return ""


def _check(query: exp.Select, read: str, column: str, start: date | None, end: date | None, grain: str | None) -> str:
    source = query.args.get("from_")
    if (not source or not isinstance(source.this, exp.Table) or not isinstance(source.this.this, exp.Identifier)
            or query.args.get("joins") or query.find(exp.TableSample)
            or query.find(exp.With, exp.Subquery, exp.Window, exp.Having, exp.Offset, exp.Qualify)
            or len(list(query.find_all(exp.Select))) != 1):
        return _COMPLEX
    if any(c.table and name_key(c.table) != name_key(source.this.alias_or_name) for c in query.find_all(exp.Column)):
        return _COMPLEX
    table, _, column = column.rpartition(".")
    if table and table.rsplit(".", 1)[-1] not in {name_key(source.this.name), name_key(source.this.alias_or_name)}:
        return "业务日期列与查询表不符，请使用指定表的日期列。"
    if not column:
        # 没有目录定义时不凭第一条谓词选列。别名只看定义，避免把 GROUP BY period 当成另一列。
        names = {name_key(c.name) for part in [*query.expressions, query.args.get("where")] if part
                 for c in part.find_all(exp.Column) if sql_semantics._timeish_name(c.name) or name_key(c.name) == "d"}
        if len(names) != 1 and (start or end or grain not in (None, "total")):
            return "无法确定唯一的业务日期列，请明确使用同一列筛选和分组。"
        column = next(iter(names), "")
    if start or end:
        if problem := _window(query, column, read, start, end):
            return problem
        for item in query.expressions:
            conditional_time = any(name_key(c.name) == column for cond in item.find_all(exp.If, exp.Filter, exp.Case)
                                   for c in cond.find_all(exp.Column))
            if conditional_time or sql_semantics._window_like(item) or sql_semantics._now_based(item):
                return "聚合表达式不能另设日期条件，请只在 WHERE 使用指定日期范围。"
    return _grouping(query, column, read, start, end, grain) if grain else ""


def period_mismatch(sql: str, *, dialect: str, date_column: str | None, start: str | None,
                    end: str | None, grain: str | None) -> str:
    """对照问题的闭区间和时间分组。空串表示匹配，其他返回值是给调用方的修正说明。"""
    if not (start or end or grain):
        return ""
    if date_column is not None and not isinstance(date_column, str):
        return "业务日期列配置无效，请明确业务日期列。"
    kind = (dialect or "").strip().lower()
    read = kind if kind in ("doris", "starrocks") else dialect_of(kind)
    if not read:
        return "无法核对该数据库方言的日期条件，请使用已确认的指标查询。"
    try:
        query = coverage._parse(sql, read)
        if not isinstance(query, exp.Select):
            return _COMPLEX
        first = date.fromisoformat(start) if start else None
        last = date.fromisoformat(end) if end else None
        if first and last and first > last:
            return "日期范围无效，起始日不能晚于结束日。"
        column = name_key((date_column or "").strip())
        return _check(query, read, column, first, last, grain)
    except (ValueError, sqlglot.errors.SqlglotError, RecursionError):
        return "无法解析日期条件，请检查日期和 SQL 写法，使用 YYYY-MM-DD 的起止日期。"
