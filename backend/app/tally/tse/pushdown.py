"""SQLGlot lowering. Only validated identifiers and generated bind names enter SQL text."""
from __future__ import annotations

from datetime import UTC, timedelta
from typing import Literal

from pydantic import TypeAdapter, ValidationError
from sqlglot import exp as sql, parse

from app.data.guard import check

from ..contracts import Refusal, digest, number, require
from ..tsm.binding import Table
from ..v2_contracts import (
    CompiledStatement, DefinitionGraph, LogicalPlan, PhysicalPlan, PushdownDecision, TypedParam,
)
from .calendar import cut, instant_key
from .planner_v2 import Branch, branches, verify_logical_plan
from .planning import v2_source_requirements

Dialect = Literal["sqlite", "postgres", "mysql", "oracle"]
_TABLE = TypeAdapter(Table)
_COMPARE = {"eq": sql.EQ, "ne": sql.NEQ, "gt": sql.GT, "ge": sql.GTE, "lt": sql.LT, "le": sql.LTE}


def split_table(table: str) -> tuple[str | None, str]:
    try:
        checked = _TABLE.validate_python(table)
    except ValidationError:
        raise Refusal("table_mismatch", "不合法的表名或命名空间。") from None
    schema, _, name = checked.rpartition(".")
    return schema or None, name


def func(name, *arguments):
    return sql.Anonymous(this=name, expressions=list(arguments))


def negate(expr):
    return sql.Not(this=sql.Paren(this=expr))


def choose(predicate, value, default=None):
    if predicate is None:
        return value
    case = sql.case().when(predicate, value)
    return case.else_(default) if default is not None else case


class SQL:
    """A statement-local parameter namespace shared by all operators of a branch."""

    def __init__(self, dialect: Dialect):
        self.dialect = dialect
        self._params = {}

    def bind(self, value, kind=None):
        kind = kind or {int: "int", str: "text", bool: "boolean"}[type(value)]
        key = (kind, value)
        if key not in self._params:
            self._params[key] = TypedParam(name=f"p{len(self._params)}", kind=kind, value=value)
        # SQLAlchemy owns final driver placeholder rendering (including asyncpg's $n).
        return sql.Var(this=":" + self._params[key].name)

    def statement(self, query, source_id, nodes):
        rendered = check(query.sql(dialect=self.dialect), readonly=True, dialect=self.dialect)
        trees = parse(rendered, read=self.dialect)
        require(len(trees) == 1 and isinstance(trees[0], sql.Select) and not trees[0].find(sql.Literal),
                "unsafe_sql", "读取计划必须是单个无内联值的查询。")
        names = {p.name for p in trees[0].find_all(sql.Placeholder)}
        params = [p for p in self._params.values() if p.name in names]
        require(len(params) == len(names), "parameter_mismatch", "SQL 参数未经编译。")
        signature = digest([source_id, self.dialect, nodes, rendered, [p.wire() for p in params]])
        return CompiledStatement(source_id=source_id, dialect=self.dialect, sql=rendered, params=params,
                                 statement_digest=signature, node_ids=nodes)

    def identifier(self, name):
        # Unquoted Oracle catalogue identifiers are normalized to lowercase by SQLAlchemy.
        return name.upper() if name and self.dialect == "oracle" and name.islower() else name

    def table(self, table, alias="f"):
        namespace, name = split_table(table)
        if self.dialect == "sqlite":
            require(namespace in {None, "main"}, "table_mismatch", "只允许读取主库中的表。")
        return sql.table_(self.identifier(name), db=self.identifier(namespace), quoted=True).as_(alias, quoted=True)

    def col(self, name, alias="f"):
        return sql.column(self.identifier(name), table=alias, quoted=True)

    def text(self, expr):
        if self.dialect == "oracle":
            return func("TO_CHAR", expr)
        text = sql.cast(expr, "TEXT")
        if self.dialect == "mysql":
            return sql.cast(text, "BINARY")
        return sql.Collate(this=text, expression=sql.to_identifier("C" if self.dialect == "postgres" else "BINARY",
                                                                   quoted=True))

    def day(self, name, kind):
        value = self.col(name)
        if kind == "business_date":
            return value
        require(self.dialect == "sqlite", "native_clock", "跨时区日键需使用已核对的业务日视图。")
        return func("TG_" + kind.upper(), value)

    def window(self, day, period):
        return sql.and_(day >= self.bind(period.start.isoformat(), "date"),
                        day < self.bind(period.end.isoformat(), "date"))

    def true_only(self, expression):
        # Guard only the complete tree. Guarding leaves would turn NOT UNKNOWN into TRUE.
        return choose(expression, self.bind(1), self.bind(0)).eq(self.bind(1))


class FactSQL(SQL):
    def __init__(self, graph: DefinitionGraph, branch: Branch, dialect: Dialect):
        super().__init__(dialect)
        self.graph, self.branch = graph, branch
        self.binding = graph.binding.facts[branch.scan.fact_id]
        self.fact = graph.facts[branch.scan.fact_id]
        self.fields = {t: self.col(c) for t, c in self.binding.term_columns.items()}
        self.fields[self.fact.day_term], self.period_gate = self._clock()
        self.edges = []
        for index, node in enumerate(branch.joins):
            edge = graph.binding.relations[node.edge_id]
            alias = f"j{index}"
            self.edges.append((alias, edge))
            self.fields.update({t: self.col(c, alias) for t, c in edge.exposed_terms.items()})

    def _clock(self):
        column, kind = self.binding.day_column, self.binding.day_kind
        period = self.branch.scan.period
        if kind == "business_date" or self.dialect == "sqlite":
            day = self.day(column, kind)
            return day, self.window(day, period)
        # Keep predicates on the native indexed timestamp. Bind each calendar
        # boundary separately so that gaps, DST and cutoff exceptions survive.
        require(period.days <= 490, "parameter_budget", "时间戳逐日核验超过绑定参数预算。")
        clock = self.col(column)

        def boundary(day):
            edge = cut(day, self.graph.binding.calendar)
            if kind == "instant":
                edge = edge.astimezone(UTC)
            if kind == "local_time" or self.dialect != "postgres":
                edge = edge.replace(tzinfo=None)
            return self.bind(edge.isoformat(), "timestamp")

        day = sql.case()
        for i in range(period.days):
            current = period.start + timedelta(days=i)
            day = day.when(clock < boundary(current + timedelta(days=1)),
                           self.bind(current.isoformat(), "date"), copy=False)
        return day, sql.and_(clock >= boundary(period.start), clock < boundary(period.end))

    def term(self, term):
        value = self.fields[term].copy()
        kind = self.graph.glossary.terms[term].value_kind
        if kind == "number" and self.dialect == "sqlite":
            return func("TG_NUM", value)
        if kind == "boolean" and self.dialect == "sqlite":
            return func("TG_BOOL", value)
        if kind in {"text", "code", "identity"}:
            return self.text(value)
        return value

    def predicate(self, expr):
        if expr.op == "not":
            return negate(self.predicate(expr.children[0]))
        if expr.op != "leaf":
            combine = sql.and_ if expr.op == "all" else sql.or_
            return combine(*(self.predicate(c) for c in expr.children))
        atom = expr.leaf
        column = self.term(atom.term_id)
        if atom.op in {"present", "is_null"}:
            test = column.is_(sql.Null())
            return negate(test) if atom.op == "present" else test
        kind = self.graph.glossary.terms[atom.term_id].value_kind
        op = atom.op if atom.op in _COMPARE else "eq"

        def comparison(value):
            left = column.copy()
            if kind == "number":
                parameter = self.bind(value, "int" if type(value) is int else "decimal")
                if self.dialect == "sqlite":
                    scaled = number(value) * 10 ** (self.graph.numeric.decimal_scale or 0)
                    if scaled.denominator == 1 and -(2**63) <= scaled < 2**63:
                        # Native integer comparison when the threshold lies on the
                        # ingest grid. Never round a literal to put it on that grid.
                        right = parameter if scaled == number(value) else self.bind(scaled.numerator)
                    else:
                        left, right = func("TG_CMP", left, parameter), self.bind(0)
                else:
                    rational = number(value)
                    if "/" in str(value):
                        left = left * self.bind(str(rational.denominator), "decimal")
                        right = self.bind(str(rational.numerator), "decimal")
                    else:
                        right = parameter
            else:
                right = self.bind(value, kind if kind in {"date", "boolean"} else "text")
            return _COMPARE[op](this=left, expression=right)

        if atom.op in {"in", "not_in"}:
            if kind == "number":
                test = sql.or_(*(comparison(value) for value in atom.values))
            else:
                test = sql.In(this=column, expressions=[self.bind(v, kind if kind in {"date", "boolean"} else "text")
                                                        for v in atom.values])
            return negate(test) if atom.op == "not_in" else test
        return comparison(atom.values[0])

    def source(self, *, joins=False, proof=False):
        """The same revision and period population feeds proofs and observations."""
        binding, scan = self.binding, self.branch.scan
        source = self.table(binding.table)
        gate = self.period_gate
        if proof:
            # A malformed day has no provable window. It must reach the grain
            # validator instead of disappearing as an UNKNOWN/out-of-range row.
            day = self.col(binding.day_column)
            invalid = day.is_(sql.Null())
            if self.dialect == "sqlite" and binding.day_kind == "business_date":
                canonical = func("DATE", day, self.bind("+0 days"))
                invalid = sql.or_(invalid, canonical.is_(sql.Null()), canonical.neq(day))
            gate = sql.or_(gate, invalid)
        where = [gate]
        if scan.as_of:
            at = scan.as_of.astimezone(UTC)
            known = self.col(binding.known_at_column)
            if self.dialect == "sqlite":
                known = func("TG_KNOWN", known)
            if self.dialect in {"mysql", "oracle"}:
                at = at.replace(tzinfo=None)
            value = instant_key(at, self.graph.binding.calendar) if self.dialect == "sqlite" else at.isoformat()
            where.append(known <= self.bind(value, "timestamp"))
        if self.fact.revision_mode == "latest":
            # Retain ties for the pre-P duplicate check.
            rank = sql.Window(this=sql.DenseRank(), partition_by=[
                self.fields[self.fact.day_term], *(self.fields[k] for k in self.fact.grain_terms)],
                order=sql.Order(expressions=[self.col(binding.revision_column).desc()]))
            projected = {binding.term_columns[t] for t in scan.projected_terms}
            projected.update(k for _, edge in self.edges for k, _ in edge.join_keys)
            if binding.cancelled_column:
                projected.add(binding.cancelled_column)
            sub = sql.select(*(self.col(c) for c in sorted(projected)),
                             rank.as_("tg_revision_rank", quoted=True)).from_(source).where(*where)
            source = sub.subquery(sql.to_identifier("f", quoted=True))
            where = [sql.column("tg_revision_rank", table="f", quoted=True).eq(self.bind(1))]
            if binding.cancelled_column:
                where.append(self.col(binding.cancelled_column).eq(self.bind(False)))
        query = sql.select().from_(source)
        if joins:
            for alias, edge in self.edges:
                condition = sql.and_(*(self.col(a).eq(self.col(b, alias)) for a, b in edge.join_keys))
                query = query.join(self.table(edge.to_table, alias), on=condition, join_type="LEFT")
        return query.where(*where) if where else query

    def accumulator(self, spec):
        """Return value, qualified support, non-null support and invalid-domain count."""
        op = self.graph.operands[spec.operand_id]
        gate = self.predicate(spec.filter_expr) if spec.filter_expr else None
        one, zero = self.bind(1), self.bind(0)
        qualified = sql.Count(this=choose(gate, one)) if gate is not None else sql.Count(this=sql.Star())
        if spec.op == "count" and not spec.measure_term:
            return [qualified, qualified, qualified, zero]
        raw = self.term(spec.measure_term)
        value = sql.Coalesce(this=raw, expressions=[zero]) if op.missing == "zero" else raw
        # Keep the original column for NULL checks. No conversion is needed here.
        valid = sql.Count(this=choose(gate, self.fields[spec.measure_term]))
        bad = zero
        if op.domain != "signed":
            invalid = value < zero if op.domain == "nonnegative" else value <= zero
            bad = sql.Count(this=choose(sql.and_(gate, invalid) if gate is not None else invalid, one))
        eligible = choose(gate, value)
        if spec.op in {"sum", "avg"}:
            result = sql.Sum(this=choose(gate, value, zero))
        elif spec.op == "distinct":
            result = sql.Count(this=sql.Distinct(expressions=[eligible]))
        elif spec.op == "count":
            result = sql.Count(this=eligible)
        elif spec.op in {"min", "max"}:
            result = (sql.Min if spec.op == "min" else sql.Max)(this=eligible)
        else:
            raise Refusal("unsupported_state", "该状态需要精确流式归并。")
        return [result, qualified, valid, bad]

    def aggregate_query(self):
        node = self.branch.aggregate
        query = self.source(joins=True)
        if self.branch.population:
            query = query.where(self.true_only(self.predicate(self.branch.population.predicate)))
        keys = []
        if node.group_terms:
            # Portable GROUPING SETS ((), (groups)). CROSS JOIN after the fact keeps
            # SQLite's outer loop on the single base scan. The discriminator separates
            # a real NULL key from the independent parent.
            levels = [sql.select(self.bind(i).as_("lvl", quoted=True)) for i in (0, 1)]
            if self.dialect == "oracle":
                levels = [level.from_(sql.table_("DUAL")) for level in levels]
            both = levels[0].union(levels[1], distinct=False).subquery(sql.to_identifier("levels", quoted=True))
            query = query.join(both, join_type="CROSS")
            level = sql.column("lvl", table="levels", quoted=True)
            keys = [level, *(choose(level.eq(self.bind(1)), self.term(t)) for t in node.group_terms)]
            query = query.group_by(*keys)
        values = [v for spec in node.accumulators for v in self.accumulator(spec)]
        return query.select(*keys, sql.Count(this=sql.Star()), *values)

    def detail_terms(self):
        node = self.branch.aggregate
        terms = set(node.group_terms)
        if self.branch.population:
            terms.update(self.branch.population.predicate.referenced_terms())
        for op in node.accumulators:
            if op.measure_term:
                terms.add(op.measure_term)
            if op.filter_expr:
                terms.update(op.filter_expr.referenced_terms())
            if op.op == "latest":
                terms.add(self.fact.day_term)
        return sorted(terms)

    def compile(self, *, reference=False):
        if reference:
            fields = [self.fields[t] for t in self.detail_terms()] or [self.bind(1)]
            query = self.source(joins=True).select(*fields)
            nodes = [self.branch.scan.node_id, *(j.node_id for j in self.branch.joins)]
        else:
            query, nodes = self.aggregate_query(), self.branch.nodes
        return self.statement(query, self.branch.scan.source_id, nodes)


def _streaming_reason(graph, dialect):
    if any(op.op == "latest" for op in graph.operands.values()):
        return "latest requires an exact tie check"
    if dialect != "sqlite" and graph.numeric.mode == "bounded_decimal":
        # Native ROUND(float) is neither portable nor an implementation of Decimal.quantize.
        return "driver decimal quantization before predicates"
    for binding in graph.binding.facts.values():
        if any(graph.glossary.terms[t].value_kind == "number" and
               binding.physical_types.get(col, "").upper().startswith(("TEXT", "CHAR", "VARCHAR"))
               for t, col in binding.term_columns.items() if t in graph.glossary.terms):
            return "lossless decimal text"
    return None


def compile_physical_plan(graph: DefinitionGraph, logical: LogicalPlan, *, dialect: Dialect,
                          source_pins: dict[str, str], actor_domain: str,
                          force_reference_engine: bool = False) -> PhysicalPlan:
    verify_logical_plan(graph, logical)
    expected = v2_source_requirements(graph)
    require(expected.keys() == source_pins.keys(), "source_changed", "事实或完整性依据的来源向量不符。")
    require(all(not pin or pin == source_pins[sid] for sid, pin in expected.items()),
            "snapshot_changed", "事实或独立清单快照不符。")
    reason = "explicit exact reference" if force_reference_engine else _streaming_reason(graph, dialect)
    statements = [FactSQL(graph, b, dialect).compile(reference=bool(reason)) for b in branches(logical)]
    pushed = [nid for statement in statements for nid in statement.node_ids]
    decision = PushdownDecision(
        engine=("python_exact_ref" if force_reference_engine else "hybrid_streaming") if reason else "sql_pushdown",
        dialect=dialect, pushed_node_ids=pushed, local_node_ids=[n for n in logical.nodes if n not in pushed],
        fallback_reason=reason, row_limit_mode="streaming_batched" if reason else "unbounded_pushdown",
        sql_three_valued_guard=True,
    )
    signature = digest([graph.wire(), logical.wire(), decision.wire(), actor_domain, source_pins,
                        [s.statement_digest for s in statements]])
    return PhysicalPlan(plan_id=signature, logical=logical, decision=decision, numeric_policy=graph.numeric,
                        actor_domain=actor_domain, source_pins=source_pins, statements=statements)
