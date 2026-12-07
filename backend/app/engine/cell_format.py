"""查询结果里哪几列是标识列：报告里显示这几列的数不分千位（evidence.render_cell 的 plain，单元格显示规则 3 版起）。

部署上撞过：产线编码这类数值型的编码列（编码 1203）在报告的表格里写成「1,203」，读的人以为是个量。千分位只该给量用。
按序看三样信号，第一样说得出的算数；都说不出的照旧分千位：

1. 查询当时冻结的数据目录（查询快照的 schema_artifact 指向的表结构快照里的 catalog）给源列标的度量类型：identifier
   （标识）、status（状态）、attribute（属性）不分千位；flow（流量）、stock（存量）、ratio（比率）是量，分千位；
2. 结果列取自的源列名像编码、编号：CODE、ID、NO 整个词或者在结尾（STATION_CODE、order_id、userNo），带「编码」「编号」
   「代码」的；
3. 结果列是分组键（GROUP BY 里有它，写列、写别名、写序号都算），不是聚合。

SUM、COUNT、AVG 这类聚合出来的列是量，分千位，不看后面几样；MIN、MAX 取的是那一列本身的值，按那一列判。SQL 解析不了、
结果列在 SQL 里找不到（SELECT *、UNION）的，只按结果列名本身和目录里唯一那张表判。

只看查询快照（SQL、列名）和它指向的表结构快照（都按内容寻址、不会变）：同一份快照什么时候判都是同一个结果，组装、
流式渲染、出口复核一致。离线核对页（bundle/verifier.js）没法解析 SQL，照引用上记下的 plain 渲染（见 evidence._resolve_cell）。
"""
from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any

from app.data.names import name_key

#: 目录里不是量的度量类型：这些列的数是编号、码值、属性，不分千位
PLAIN_MEASURES = frozenset({"identifier", "status", "attribute"})
#: 目录里是量的度量类型
COUNTED_MEASURES = frozenset({"flow", "stock", "ratio"})
#: 列名像编码、编号：CODE / ID / NO 整个词、或者以 _CODE、_ID、_NO 结尾（不分大小写）；驼峰的 stationCode、orderId、userNo；
#: 带「编码」「编号」「代码」的
_CODE_NAME = re.compile(r"(?i:(?:^|_)(?:code|id|no)$)|[a-z0-9](?:Code|Id|ID|No|NO)$|编码|编号|代码")
#: 解析 SQL 按这几种读法依次试（快照里没记是哪种库）：先通用读法，读不通再换，取第一种读得通的——同一条 SQL 结果固定
_READINGS = (None, "mysql", "postgres", "oracle", "sqlite")


def code_like(name: Any) -> bool:
    """列名像编码、编号（_CODE_NAME）。"""
    return isinstance(name, str) and bool(_CODE_NAME.search(name.strip()))


def plain_columns(snapshot: Mapping[str, Any], schema: Callable[[str], Any] | None = None) -> frozenset[str]:
    """查询快照里要按标识列显示（数不分千位）的结果列名（照快照 columns 的写法）。

    schema 取表结构快照的内容（参数是 schema_artifact，取不到返回 None），用来读冻结的数据目录；不给就不看目录。
    不抛异常：分析出了意外就当判断不了（照旧分千位）。"""
    columns = [str(c) for c in snapshot.get("columns") or []]
    if not columns:
        return frozenset()
    try:
        catalog = _frozen_catalog(snapshot, schema)
        select = _outer_select(snapshot.get("sql"))
        return frozenset(c for c in columns if _plain(c, select, catalog))
    except Exception:  # noqa: BLE001 - 判断不了就照旧分千位，不能让报告渲染崩掉
        return frozenset()


def _frozen_catalog(snapshot: Mapping[str, Any], schema: Callable[[str], Any] | None) -> dict[str, dict[str, str]]:
    """冻结的数据目录里各列的度量类型：{表名的 name_key: {列名的 name_key: 度量类型}}。表名带库名的，最后一段也记一份。"""
    artifact = snapshot.get("schema_artifact")
    content = schema(artifact) if schema is not None and isinstance(artifact, str) and artifact else None
    frozen = content.get("catalog") if isinstance(content, dict) else None
    out: dict[str, dict[str, str]] = {}
    for table, entry in (frozen or {}).items() if isinstance(frozen, dict) else ():
        notes = entry.get("notes") if isinstance(entry, dict) else None
        cols = notes.get("columns") if isinstance(notes, dict) else None
        measures = {name_key(str(c)): str(item["measure"]["value"]) for c, item in (cols or {}).items()
                    if isinstance(item, dict) and isinstance(item.get("measure"), dict)
                    and isinstance(item["measure"].get("value"), str)}
        if measures:
            for key in {name_key(str(table)), name_key(str(table).rsplit(".", 1)[-1])}:
                out.setdefault(key, {}).update(measures)
    return out


def _outer_select(sql: Any) -> Any:
    """最外层的 SELECT（sqlglot 的节点）；解析不了、最外层不是一个 SELECT（UNION 这类）的为 None。"""
    from sqlglot import exp

    from app.data.sql_semantics import _parse

    for read in _READINGS:
        root, _ = _parse(sql, read)
        if root is not None:
            return root if isinstance(root, exp.Select) else None
    return None


def _plain(column: str, select: Any, catalog: dict[str, dict[str, str]]) -> bool:
    from sqlglot import exp

    item = _projection(select, column) if select is not None else None
    if item is None:
        # SELECT *、UNION、解析不了：只看结果列名本身，目录按唯一那张表找
        tables = _tables(select) if select is not None else {}
        measure = _measure(catalog, next(iter(tables.values())) if len(tables) == 1 else None, column)
        return measure in PLAIN_MEASURES if measure else code_like(column)
    value = _unwrap(item.unalias())
    if isinstance(value, exp.AggFunc) and not isinstance(value, (exp.Min, exp.Max, exp.AnyValue)):
        return False                                   # SUM / COUNT / AVG……：量
    if isinstance(value, (exp.Min, exp.Max, exp.AnyValue)):
        value = _unwrap(value.this)
    if isinstance(value, exp.Column):
        tables = _tables(select)
        table = tables.get(name_key(value.table)) if value.table else \
            (next(iter(tables.values())) if len(tables) == 1 else None)
        measure = _measure(catalog, table, value.name)
        if measure in PLAIN_MEASURES:
            return True
        if measure in COUNTED_MEASURES:
            return False
        if code_like(value.name):
            return True
    return _grouped(select, item)


def _unwrap(node: Any) -> Any:
    from sqlglot import exp

    while isinstance(node, (exp.Paren, exp.Cast, exp.TryCast)):
        node = node.this
    return node


def _projection(select: Any, column: str) -> Any:
    """结果列 column 对应的那一项选取（按别名或列名，先一字不差、再按 name_key）。找不到、或者对上不止一项的为 None。"""
    items = [p for p in select.expressions if p.alias_or_name]
    for same in (lambda a: a == column, lambda a: name_key(a) == name_key(column)):
        hits = [p for p in items if same(p.alias_or_name)]
        if hits:
            return hits[0] if len(hits) == 1 else None
    return None


def _tables(select: Any) -> dict[str, str]:
    """这一层 FROM / JOIN 里的实表：{别名或表名的 name_key: 表名（带库名的照写）}。子查询、CTE 不算实表。"""
    from sqlglot import exp

    with_ = select.args.get("with_") or select.args.get("with")
    ctes = {name_key(c.alias_or_name) for c in with_.expressions} if with_ is not None else set()
    sources = [(select.args.get("from_") or select.args.get("from"))]
    sources += [j for j in select.args.get("joins") or []]
    out: dict[str, str] = {}
    for source in sources:
        table = getattr(source, "this", None)
        if not isinstance(table, exp.Table) or name_key(table.name) in ctes:
            continue
        name = ".".join(p for p in (table.db, table.name) if p)
        out[name_key(table.alias_or_name)] = name
    return out


def _measure(catalog: dict[str, dict[str, str]], table: str | None, column: str) -> str | None:
    if not table or not catalog:
        return None
    for key in (name_key(table), name_key(table.rsplit(".", 1)[-1])):
        if key in catalog:
            return catalog[key].get(name_key(column))
    return None


def _grouped(select: Any, item: Any) -> bool:
    """这一项选取是分组键：GROUP BY 里写了同样的表达式、它的别名，或者它的序号（GROUP BY 1）。"""
    from sqlglot import exp

    group = select.args.get("group")
    if group is None:
        return False
    value = _unwrap(item.unalias())
    position = next((k for k, p in enumerate(select.expressions, start=1) if p is item), None)
    alias = name_key(item.alias) if item.alias else None
    for key in group.expressions:
        key = _unwrap(key)
        if isinstance(key, exp.Literal) and key.is_int and int(key.this) == position:
            return True
        if alias and isinstance(key, exp.Column) and not key.table and name_key(key.name) == alias:
            return True
        if key == value:
            return True
    return False


#: 数学意义上必定落在 [0, 1]（百分数则为 [0, 100]）的占比、合格率、转化率等列名（不含同比/环比/增长率这类可超 100% 的指标）
_BOUNDED_PCT_NAME = re.compile(
    r"(?i:(?:^|_)(?:share|pct_of_total|pass_rate|conversion_rate|retention_rate|occupancy_rate|click_rate|open_rate|hit_rate)(?:$|_))"
    r"|占比|比重|构成比|合格率|良品率|出勤率|入住率|满载率|留存率|转化率|点击率|打开率|覆盖率|渗透率"
)
#: 泛百分比列名（含环比、同比、涨跌幅）：仅在 SQL 显式乘 100，或落库值出现 < -1.0（非负指标比率不可能低于 -100%）时认作百分数
_ANY_PCT_NAME = re.compile(
    r"(?i:(?:^|_)(?:pct|percent|percentage|dod_pct|mom_pct|yoy_pct|wow_pct|chg_pct|change_pct|growth_pct|rate_pct)(?:$|_))"
    r"|百分比|百分数|涨跌幅|增幅|变化率|环比|同比|占比|比重"
)


def already_percent_conv(value: Any) -> str | None:
    """已是百分数刻度（0~100）的数值被误写 `|pct` 时，改用的安全小数位换算（如 `.1` / `.2`），避免非零小值四舍五入成 0。"""
    from decimal import Decimal, InvalidOperation

    if value is None or isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite():
        return None
    if d.is_zero():
        return ".1"
    norm = d.normalize()
    exp = norm.as_tuple().exponent
    frac_digits = max(0, -int(exp)) if isinstance(exp, int) and exp < 0 else 0
    if frac_digits <= 1:
        return ".1"
    if frac_digits == 2:
        return ".2"
    if abs(d) >= Decimal("0.05"):
        return ".1"
    for places in (2, 3, 4):
        if abs(d) >= Decimal(5).scaleb(-(places + 1)):
            return f".{places}"
    return None


def percent_columns(snapshot: Mapping[str, Any]) -> frozenset[str]:
    """查询快照里已经是百分数刻度（如 SQL 已 `* 100`，值为 11.1 代表 11.1% 而非 0.111）的结果列名。

    仅在写作者显式写了 `[[v:Qn.rR.col|pct]]` 时用于防止二次乘以 100（11.1 -> 1,110.0%）：
    1. SQL 语法树里该列（含穿透 CTE / 子查询 / SELECT *）由 `* 100`（且未 `/ 100`）算出 -> True；
    2. SQL 语法树里该列由未乘 100 的除法 `a / b` 算出 -> False（确系 0~1 小数比率，哪怕 >1 如 1.53 也代表 153%）；
    3. 未在 SQL 里现算（直接查底表预存列或无 SQL）时，仅对满足严格数学界限的预存百分数列返回 True。
    """
    columns = [str(c) for c in snapshot.get("columns") or []]
    if not columns:
        return frozenset()
    try:
        sql = snapshot.get("sql")
        root = _parse_any(sql)
        ctes = _collect_ctes(root) if root is not None else {}
        matched: set[str] = set()
        for idx, col in enumerate(columns):
            verdict = _sql_percent_scale(col, root, ctes) if root is not None else None
            if verdict is True:
                matched.add(col)
                continue
            if verdict is False:
                continue
            if root is None and isinstance(sql, str) and _regex_sql_times_100(sql, col):
                matched.add(col)
                continue
            if _stored_percent_values(col, idx, snapshot):
                matched.add(col)
        return frozenset(matched)
    except Exception:  # noqa: BLE001 - 识别异常时保守返回空集，绝不影响正常渲染
        return frozenset()


def _parse_any(sql: Any) -> Any:
    if not isinstance(sql, str) or not sql.strip():
        return None
    from app.data.sql_semantics import _parse

    for read in _READINGS:
        root, _ = _parse(sql, read)
        if root is not None:
            return root
    return None


def _collect_ctes(root: Any) -> dict[str, Any]:
    from sqlglot import exp

    out: dict[str, Any] = {}
    for cte in root.find_all(exp.CTE):
        alias = name_key(cte.alias_or_name)
        if alias and cte.this is not None:
            out[alias] = cte.this
    return out


def _is_hundred_literal(node: Any) -> bool:
    from decimal import Decimal, InvalidOperation
    from sqlglot import exp

    cur = _unwrap(node)
    if isinstance(cur, exp.Literal) and not cur.is_string:
        try:
            return Decimal(str(cur.this)) == Decimal(100)
        except (InvalidOperation, ValueError):
            return False
    return False


def _source_subqueries(select: Any, ctes: Mapping[str, Any]) -> dict[str, Any]:
    """当前 SELECT 的 FROM / JOIN 里可穿透的 CTE 或子查询：{别名 name_key: Select/Union 节点}。"""
    from sqlglot import exp

    local_ctes = dict(ctes)
    with_ = select.args.get("with_") or select.args.get("with")
    if with_ is not None:
        for c in with_.expressions:
            if c.alias_or_name and c.this is not None:
                local_ctes[name_key(c.alias_or_name)] = c.this

    sources = [select.args.get("from_") or select.args.get("from")]
    sources += list(select.args.get("joins") or [])
    out: dict[str, Any] = {}
    for src in sources:
        target = getattr(src, "this", None)
        if isinstance(target, exp.Table):
            t_key = name_key(target.name)
            if t_key in local_ctes:
                out[name_key(target.alias_or_name or target.name)] = local_ctes[t_key]
        elif isinstance(target, exp.Subquery) and target.this is not None:
            alias_key = name_key(target.alias_or_name) or f"__sub_{len(out)}"
            out[alias_key] = target.this
    return out


def _sql_percent_scale(column: str, node: Any, ctes: Mapping[str, Any], depth: int = 0) -> bool | None:
    from sqlglot import exp

    if node is None or depth > 6:
        return None
    if isinstance(node, exp.Subquery):
        return _sql_percent_scale(column, node.this, ctes, depth + 1)
    if isinstance(node, exp.Union):
        left = _sql_percent_scale(column, node.this, ctes, depth + 1)
        right = _sql_percent_scale(column, node.expression, ctes, depth + 1)
        if left is True or right is True:
            return True
        if left is False or right is False:
            return False
        return None
    if not isinstance(node, exp.Select):
        return None

    sub_sources = _source_subqueries(node, ctes)
    item = _projection(node, column)
    if item is None:
        # 处理 SELECT * 或 SELECT base.* 透传 CTE / 子查询列的情况
        star_tables: list[str] = []
        has_bare_star = False
        for expr in node.expressions:
            if isinstance(expr, exp.Star):
                has_bare_star = True
            elif isinstance(expr, exp.Column) and isinstance(expr.this, exp.Star) and expr.table:
                star_tables.append(name_key(expr.table))
        candidates = (
            [sub_sources[t] for t in star_tables if t in sub_sources]
            if star_tables and not has_bare_star
            else list(sub_sources.values()) if (has_bare_star or star_tables) else []
        )
        verdicts = [_sql_percent_scale(column, sub, ctes, depth + 1) for sub in candidates]
        if any(v is True for v in verdicts):
            return True
        if any(v is False for v in verdicts):
            return False
        return None

    scaled_100, divided_100, has_div = _walk_scale_flags(item.unalias(), sub_sources, ctes, depth)
    if divided_100 and not scaled_100:
        return False
    if scaled_100 and not divided_100:
        return True
    if has_div:
        return False
    return None


def _walk_scale_flags(
    expr: Any,
    sub_sources: Mapping[str, Any],
    ctes: Mapping[str, Any],
    depth: int,
) -> tuple[bool, bool, bool]:
    """返回 (scaled_by_100, divided_by_100, has_unscaled_division)。"""
    from sqlglot import exp

    scaled_100 = False
    divided_100 = False
    has_div = False

    def visit(cur: Any) -> None:
        nonlocal scaled_100, divided_100, has_div
        if cur is None:
            return
        cur = _unwrap(cur)
        if isinstance(cur, (exp.Round, exp.Nullif, exp.Abs, exp.Neg)):
            visit(cur.this)
            return
        if isinstance(cur, exp.Coalesce):
            visit(cur.this)
            for arg in cur.expressions or ():
                visit(arg)
            return
        if isinstance(cur, exp.Case):
            for branch in cur.args.get("ifs") or ():
                visit(branch.args.get("true"))
            visit(cur.args.get("default"))
            return
        if isinstance(cur, exp.If):
            visit(cur.args.get("true"))
            visit(cur.args.get("false"))
            return
        if isinstance(cur, (exp.Add, exp.Sub)):
            visit(cur.this)
            visit(cur.expression)
            return
        if isinstance(cur, exp.Mul):
            left_100 = _is_hundred_literal(cur.this)
            right_100 = _is_hundred_literal(cur.expression)
            if left_100 or right_100:
                scaled_100 = True
            if not left_100:
                visit(cur.this)
            if not right_100:
                visit(cur.expression)
            return
        if isinstance(cur, exp.Div) or cur.__class__.__name__ == "SafeDivide":
            if _is_hundred_literal(cur.expression):
                divided_100 = True
            else:
                has_div = True
            visit(cur.this)
            if not _is_hundred_literal(cur.expression):
                visit(cur.expression)
            return
        if isinstance(cur, exp.Column) and depth <= 5:
            target_sub = None
            if cur.table:
                target_sub = sub_sources.get(name_key(cur.table))
            elif len(sub_sources) == 1:
                target_sub = next(iter(sub_sources.values()))
            if target_sub is not None:
                upstream = _sql_percent_scale(cur.name, target_sub, ctes, depth + 1)
                if upstream is True:
                    scaled_100 = True
                elif upstream is False:
                    has_div = True

    visit(expr)
    return scaled_100, divided_100, has_div


def _regex_sql_times_100(sql: str, column: str) -> bool:
    """方言 SQL 无法被 sqlglot 解析时的兜底：匹配 `<含 * 100 的表达式> AS <column>`。"""
    escaped = re.escape(column.strip())
    pattern = re.compile(
        rf"(?is)([^,;()]+?(?:\([^()]*\)[^,;()]*)*)\s+AS\s+[`\"'\[]?{escaped}[`\"'\]]?(?=\s*(?:,|\bFROM\b|$))"
    )
    for m in pattern.finditer(sql):
        expr_txt = m.group(1)
        if re.search(r"\*\s*100(?:\.0+)?\b|\b100(?:\.0+)?\s*\*", expr_txt) and not re.search(
            r"/\s*100(?:\.0+)?\b", expr_txt
        ):
            return True
    return False


def _stored_percent_values(column: str, col_idx: int, snapshot: Mapping[str, Any]) -> bool:
    """底表预存列（SQL 未做除法或乘 100）时的严格数值分布判定。"""
    rows = snapshot.get("rows")
    if not isinstance(rows, list) or not rows:
        return False
    vals: list[float] = []
    for r in rows:
        raw = None
        if isinstance(r, (list, tuple)) and col_idx < len(r):
            raw = r[col_idx]
        elif isinstance(r, Mapping):
            raw = r.get(column)
        if raw is None or isinstance(raw, bool):
            continue
        try:
            v = float(str(raw).strip())
        except ValueError:
            continue
        if v == v and abs(v) != float("inf"):
            vals.append(v)
    if not vals:
        return False

    # 1. 多行非负且总和约等于 100（占比构成列）
    if len(vals) >= 2 and all(0.0 <= v <= 100.01 for v in vals) and max(vals) > 1.05 and 99.0 <= sum(vals) <= 101.0:
        return True
    # 2. 数学上界严格为 1（100%）的占比/合格率/转化率等列名，且实测值落在 (1.5, 100]
    if _BOUNDED_PCT_NAME.search(column) and all(0.0 <= v <= 100.01 for v in vals) and max(vals) > 1.5:
        return True
    # 3. 百分比/涨跌幅列名，出现低于 -1.0（-100%）的跌幅（如 -5.7 代表 -5.7%，在非负基数下比率不可能 < -1）
    if _ANY_PCT_NAME.search(column) and -100.01 <= min(vals) < -1.0001:
        return True
    return False


__all__ = [
    "COUNTED_MEASURES",
    "PLAIN_MEASURES",
    "already_percent_conv",
    "code_like",
    "percent_columns",
    "plain_columns",
]
