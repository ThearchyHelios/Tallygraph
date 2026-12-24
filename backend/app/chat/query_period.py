"""核对问数的日期与粒度。直写 SQL 限单表单层，登记模板另核对主表和关联条件。"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import date
from functools import lru_cache

import sqlglot
from sqlglot import exp

from app.data import catalog, coverage, sql_semantics
from app.data.names import name_key
from app.data.sqlcheck import _conjuncts, _unparen, dialect_of


_LABELS = {"day": "日", "week": "周", "month": "月", "quarter": "季度", "year": "年", "hour": "小时"}
_COMPLEX = "无法核对这条 SQL 的时间范围，请用单表单层 SELECT，在 WHERE 中明确给出业务日期的起止条件。"
_MISSING_FILTER = "该指标的计算规则未接入对象筛选，无法按指定范围查询。请联系指标维护者核对。"


def template_filters_problem(metric, filters: Mapping | None) -> str:
    """Reject a missing filter slot before planning. Check the compiled predicates again at execution."""
    from app.data.semantic_metrics import supports_dimension_filters

    if filters and getattr(metric, "calc_mode", None) == "sql_template" and not supports_dimension_filters(metric):
        return _MISSING_FILTER
    return ""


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


def _date_only(table: exp.Table, column: str, read: str, schema_cache: Mapping | None) -> bool:
    """有源上下文时，只有这张表的纯 DATE 可以不换算直接按日比较、分组。"""
    if schema_cache is None:
        # 无数据源的语法检查仅能排除明显含时刻的列名。执行入口一律传入实际结构或空字典。
        return not _datetime_column(column)
    # SQLite DATE 声明没有强制约束，Oracle DATE 本身带时刻。
    if read in ("sqlite", "oracle"):
        return False
    qualified = name_key(".".join(part.name for part in table.parts))
    tables = schema_cache.get("tables") or {}
    matches = [info for name, info in tables.items() if name_key(name) == qualified or (
        len(table.parts) == 1 and name_key(name.rsplit(".", 1)[-1]) == qualified)]
    if len(matches) != 1:
        return False
    cols = [c for c in matches[0].get("columns") or [] if name_key(c.get("name")) == column]
    return len(cols) == 1 and str(cols[0].get("type")).strip().lower() == "date"


def _bucket(expr: exp.Expression, column: str, read: str) -> str | None:
    expr = _unparen(expr)
    if {name_key(c.name) for c in expr.find_all(exp.Column)} != {column}:
        return None
    if isinstance(expr, exp.Column):
        return "day"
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


def _window(query: exp.Select, column: str, read: str, start: date | None, end: date | None, *,
            date_only: bool, sqlite_text: bool, verified_filters: set[str]) -> str:
    """每个日期谓词都必须成立。OR、NOT、移动日期、额外收窄日期的条件均不能充当边界。"""
    where = query.args.get("where")
    lower = upper = None
    hint = f"请用业务日期列「{column}」筛选 {start or '不限'} 至 {end or '不限'}（含首尾），不要改查最新日期。"
    for cond in _conjuncts(where.this if where else None):
        if not any(name_key(c.name) == column for c in cond.find_all(exp.Column)):
            # A business identifier can look like a year. Only exempt the exact compiled object condition.
            if not sql_semantics._window_like(cond) or sql_semantics._fingerprint(cond) in verified_filters:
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
            if (sqlite_text and isinstance(value, exp.Literal) and len(value.this) > 10
                    and op in (">=", "<")):
                return "文本日期请使用不带时刻的 YYYY-MM-DD 边界，避免漏取纯日期或多取次日。" + hint
            if op in ("=", "<=") and bare and not date_only:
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


def period_count(start: date, end: date, grain: str) -> int:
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


def _grouping(query: exp.Select, column: str, read: str, start: date | None, end: date | None, grain: str,
              *, date_only: bool) -> str:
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
    if not date_only and isinstance(_unparen(key), exp.Column):
        return "日期列可能含有时刻，请先提取日历日期，不能直接按原值分组。" + tip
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
        needed = period_count(start, end, grain) if start and end else 2
        if not limit.expression or not limit.expression.is_int or int(limit.expression.this) < needed:
            return "请返回整个范围内的各期数据，行数限制可能截断查询结果。"
    return ""


def _time_names(query: exp.Select) -> set[str]:
    return {name_key(c.name) for part in [*query.expressions, query.args.get("where")] if part
            for c in part.find_all(exp.Column) if sql_semantics._timeish_name(c.name) or name_key(c.name) == "d"}


def sqlite_day_query(sql: str, query: exp.Expression | None, column: str | None, grain: str | None) -> str:
    """仅包裹已认定业务日期的裸列，保留其他条件、聚合、列别名和原始 SQL 写法。候选仍须整体复核。"""
    if not isinstance(query, exp.Select) or (column is not None and not isinstance(column, str)):
        return sql
    names = {name_key(column.rsplit(".", 1)[-1])} if column else _time_names(query)
    if len(names) != 1:
        return sql
    edits: dict[tuple[int, int], str] = {}

    def wrap(node: exp.Expression, *, keep_label: bool = False) -> None:
        if not isinstance(node, exp.Column) or name_key(node.name) not in names:
            return
        start, end = node.parts[0].meta.get("start"), node.parts[-1].meta.get("end")
        if start is None or end is None:
            return
        text = f"SUBSTR({sql[start:end + 1]}, 1, 10)"
        if keep_label:
            text += " AS " + node.parts[-1].sql(dialect="sqlite")
        edits[start, end + 1] = text

    where = query.args.get("where")
    for condition in _conjuncts(where.this if where else None):
        parsed = coverage._condition(condition)
        if parsed and any(op in ("=", "<=") for op, _ in parsed[2]):
            wrap(_unparen(parsed[1]))
    group = query.args.get("group")
    if grain == "day" and group and len(group.expressions) == 1:
        wrap(_unparen(group.expressions[0]))
        for item in query.expressions:
            wrap(item.unalias(), keep_label=isinstance(item, exp.Column))
    for (start, stop), replacement in sorted(edits.items(), reverse=True):
        sql = sql[:start] + replacement + sql[stop:]
    return sql


def _rollup_date(inner: exp.Select, field: str) -> bool:
    """The final rollup must project its own day, with adjustments joined for that same day."""
    source = inner.args.get("from_")
    columns = [c.unalias() for c in inner.expressions if name_key(c.alias_or_name) == field]
    if (not source or not isinstance(source.this, exp.Table) or any(c.is_star for c in inner.expressions)
            or len(columns) != 1 or not isinstance(columns[0], exp.Column) or name_key(columns[0].name) != field):
        return False
    owner = name_key(source.this.alias_or_name)
    joins = inner.args.get("joins") or []
    if (joins or columns[0].table) and name_key(columns[0].table) != owner:
        return False
    for join in joins:
        peer = name_key(join.this.alias_or_name)
        if not isinstance(join.this, exp.Table) or not peer or peer == owner:
            return False
        same_day = False
        for condition in _conjuncts(join.args.get("on")):
            if (not isinstance(condition, exp.EQ) or not isinstance(condition.left, exp.Column)
                    or not isinstance(condition.right, exp.Column)
                    or {name_key(condition.left.table), name_key(condition.right.table)} != {peer, owner}):
                return False
            names = {name_key(condition.left.name), name_key(condition.right.name)}
            if names == {field}:
                same_day = True
            elif field in names or sql_semantics._window_like(condition):
                return False
        if not same_day:
            return False
    # Only the column equalities verified above are exempt from the extra-window check.
    if joins:
        inner = inner.copy()
        inner.set("joins", None)
    return not sql_semantics._window_like(inner)


def _template_scope(query: exp.Select, source: exp.Table, column: str) -> str:
    """登记指标可以关联维表或预聚合明细。时间筛选和分桶必须都落在最外层事实表。"""
    owner, _, field = column.rpartition(".")
    alias = name_key(source.alias_or_name)
    # The modeling compiler aggregates a single final CTE with an unqualified date column.
    # Its output must project that column exactly once. A join still requires an explicit owner.
    ctes = query.ctes
    projections = [cte for cte in ctes if name_key(cte.alias_or_name) == name_key(source.name)]
    rollup = projections[0] if projections else None
    if rollup and (len(projections) != 1 or rollup is not ctes[-1] or query.args.get("joins")
                   or len(source.parts) != 1 or rollup.alias_column_names):
        return _COMPLEX
    if (not owner and not rollup) or (owner and name_key(owner) != alias) or not field:
        return "跨表指标请在业务日期列中明确指定主表别名。"
    with_clause = query.args.get("with_")
    if len(list(query.find_all(exp.Select))) != 1 + len(ctes):
        return _COMPLEX
    if with_clause:
        if with_clause.args.get("recursive") or len(list(query.find_all(exp.With))) != 1:
            return _COMPLEX
        for cte in with_clause.expressions:
            inner = cte.this
            if (not isinstance(inner, exp.Select) or inner.args.get("limit") or sql_semantics._now_based(inner)
                    or (cte is rollup and not _rollup_date(inner, field))
                    or (cte is not rollup and sql_semantics._window_like(inner))):
                return "指标模板的关联数据不能另外限定统计期或截取部分记录。"
    for join in query.args.get("joins") or []:
        if not isinstance(join.this, exp.Table) or name_key(join.this.alias_or_name) == alias:
            return _COMPLEX
        for cond in _conjuncts(join.args.get("on")):
            # 允许逐日等值关联，例如调整表.交易日 = 主表.交易日。
            if isinstance(cond, exp.EQ) and all(isinstance(x, exp.Column) for x in (cond.this, cond.expression)):
                continue
            if (sql_semantics._window_like(cond) or sql_semantics._now_based(cond)
                    or any(name_key(c.name) == field for c in cond.find_all(exp.Column))):
                return "指标模板的关联条件不能额外限制统计期。"
    for part in [*query.expressions, query.args.get("where"), query.args.get("group")]:
        if part and any(name_key(c.name) == field and name_key(c.table) != alias and not (rollup and not c.table)
                        for c in part.find_all(exp.Column)):
            return "日期筛选和统计分组必须使用指标登记的主表业务日期列。"
    return ""


def _check(query: exp.Select, read: str, column: str, start: date | None, end: date | None, grain: str | None,
           schema_cache: Mapping | None, *, registered_template: bool, verified_filters: set[str]) -> str:
    source = query.args.get("from_")
    if (not source or not isinstance(source.this, exp.Table) or not isinstance(source.this.this, exp.Identifier)
            or query.find(exp.TableSample, exp.Subquery, exp.Window, exp.Having, exp.Offset, exp.Qualify, exp.SetOperation)):
        return _COMPLEX
    if registered_template and (query.args.get("joins") or query.args.get("with_")):
        if problem := _template_scope(query, source.this, column):
            return problem
    elif (query.args.get("joins") or query.find(exp.With) or len(list(query.find_all(exp.Select))) != 1
          or any(c.table and name_key(c.table) != name_key(source.this.alias_or_name) for c in query.find_all(exp.Column))):
        return _COMPLEX
    table, _, column = column.rpartition(".")
    if table and table.rsplit(".", 1)[-1] not in {name_key(source.this.name), name_key(source.this.alias_or_name)}:
        return "业务日期列与查询表不符，请使用指定表的日期列。"
    if not column:
        # 没有目录定义时不凭第一条谓词选列。别名只看定义，避免把 GROUP BY period 当成另一列。
        names = _time_names(query)
        if len(names) != 1 and (start or end or grain not in (None, "total")):
            return "无法确定唯一的业务日期列，请明确使用同一列筛选和分组。"
        column = next(iter(names), "")
    date_only = _date_only(source.this, column, read, schema_cache)
    if start or end:
        if problem := _window(query, column, read, start, end, date_only=date_only,
                              sqlite_text=read == "sqlite" and schema_cache is not None,
                              verified_filters=verified_filters):
            return problem
        for item in query.expressions:
            conditional_time = any(name_key(c.name) == column for cond in item.find_all(exp.If, exp.Filter, exp.Case)
                                   for c in cond.find_all(exp.Column))
            if conditional_time or sql_semantics._window_like(item) or sql_semantics._now_based(item):
                return "聚合表达式不能另设日期条件，请只在 WHERE 使用指定日期范围。"
    return _grouping(query, column, read, start, end, grain, date_only=date_only) if grain else ""


def period_mismatch(sql: str, *, dialect: str, date_column: str | None, start: str | None,
                    end: str | None, grain: str | None, schema_cache: Mapping | None = None,
                    registered_template: bool = False, filter_predicates: Sequence[str] = ()) -> str:
    """对照问题的闭区间和时间分组。空串表示匹配，其他返回值是给调用方的修正说明。"""
    if not (start or end or grain or filter_predicates):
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
        verified_filters = set()
        if filter_predicates:
            # A slot inside a LEFT JOIN, CASE or one branch of an OR need not restrict fact rows.
            # Match the compiler's resolved columns and values, never the original business alias.
            where = query.args.get("where")
            conditions = {sql_semantics._fingerprint(c) for c in _conjuncts(where.this if where else None)}
            verified_filters = {sql_semantics._fingerprint(sqlglot.parse_one(p, read=read)) for p in filter_predicates}
            if not verified_filters.issubset(conditions):
                return _MISSING_FILTER
        first = date.fromisoformat(start) if start else None
        last = date.fromisoformat(end) if end else None
        if first and last and first > last:
            return "日期范围无效，起始日不能晚于结束日。"
        column = name_key((date_column or "").strip())
        return _check(query, read, column, first, last, grain, schema_cache, registered_template=registered_template,
                      verified_filters=verified_filters)
    except (ValueError, sqlglot.errors.SqlglotError, RecursionError):
        return "无法解析日期条件，请检查日期和 SQL 写法，使用 YYYY-MM-DD 的起止日期。"
