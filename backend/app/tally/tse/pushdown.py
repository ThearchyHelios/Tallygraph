"""SQLGlot lowering. Only validated identifiers and generated bind names enter SQL text."""
from __future__ import annotations

from copy import copy
from datetime import UTC, timedelta
from typing import Literal

from pydantic import TypeAdapter, ValidationError
from sqlglot import exp as sql, parse

from app.data.guard import check

from ..contracts import Refusal, digest, number, require
from ..tsm.binding import Table
from ..v2_contracts import (
    CompiledStatement, DefinitionGraph, LogicalPlan, PhysicalPlan, PushdownDecision, RuleCompiler, TypedParam,
)
from .calendar import cut, instant_key, native_boundary
from .facts import UNKNOWN_MEMBER
from .planner_v2 import Branch, branches, filter_terms, validate_grain, verified_dispatch
from .planning import v2_source_requirements
from .projection import boolean_encoding, fixed_width_text, integer_type, storage

Dialect = Literal["sqlite", "postgres", "mysql", "oracle"]
_TABLE = TypeAdapter(Table)
_COMPARE = {"eq": sql.EQ, "ne": sql.NEQ, "gt": sql.GT, "ge": sql.GTE, "lt": sql.LT, "le": sql.LTE}
_SQL_LIMIT = 65536


class _ScheduleBudget(Exception):
    """The schedule fits the IR but needs local evaluation for this statement."""


def split_table(table: str) -> tuple[str | None, str]:
    try:
        checked = _TABLE.validate_python(table)
    except ValidationError:
        raise Refusal("table_mismatch", "不合法的表名或命名空间。") from None
    schema, _, name = checked.rpartition(".")
    return schema or None, name


def func(name, *arguments):
    return sql.Anonymous(this=name, expressions=list(arguments))


def _unpad(expr, physical):
    # Apply the same conversion before SQL comparisons and before either
    # driver cursor reaches Python. VARCHAR/TEXT trailing spaces are data.
    return func("RTRIM", expr) if fixed_width_text(physical) else expr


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

    def statement(self, query, source_id, nodes, *, scheduled=False):
        rendered = query.sql(dialect=self.dialect)
        if scheduled and len(rendered) > _SQL_LIMIT:
            raise _ScheduleBudget
        rendered = check(rendered, readonly=True, dialect=self.dialect)
        trees = parse(rendered, read=self.dialect)
        require(len(trees) == 1 and isinstance(trees[0], sql.Select) and not trees[0].find(sql.Literal),
                "unsafe_sql", "读取计划必须是单个无内联值的查询。")
        names = {p.name for p in trees[0].find_all(sql.Placeholder)}
        params = [p for p in self._params.values() if p.name in names]
        require(len(params) == len(names), "parameter_mismatch", "SQL 参数未经编译。")
        if scheduled and len(params) > 1000:
            raise _ScheduleBudget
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

    def visible(self, known_column, as_of, calendar, physical=""):
        known = self.col(known_column)
        at = as_of.astimezone(UTC)
        if self.dialect == "sqlite":
            return func("TG_KNOWN", known) <= self.bind(instant_key(at, calendar), "timestamp")
        at = native_boundary(at, calendar, self.dialect, physical)
        return known <= self.bind(at.isoformat(), "timestamp")

    def true_only(self, expression):
        # Guard only the complete tree. Guarding leaves would turn NOT UNKNOWN into TRUE.
        return choose(expression, self.bind(1), self.bind(0)).eq(self.bind(1))

    def key(self, value, kind):
        """Use one equivalence relation for revision partitions, assurance and GROUP BY."""
        if self.dialect == "sqlite":
            if kind == "number":
                # Canonical exact text has no SQLite integer width or REAL rounding.
                return func("TG_KEY_NUM", value)
            if kind == "boolean":
                return func("TG_KEY_BOOL", value)
        if kind in {"text", "code", "identity"}:
            return self.text(value)
        return value


class FactSQL(SQL):
    def __init__(self, graph: DefinitionGraph, branch: Branch, dialect: Dialect):
        super().__init__(dialect)
        self.graph, self.branch = graph, branch
        self.binding = graph.binding.facts[branch.scan.fact_id]
        self.fact = graph.facts[branch.scan.fact_id]
        self.verified_types: dict[str, str] = {}
        self.sqlite_range_guard = False
        self.control_types = dict(self.binding.physical_types)
        self.lookup_types = {}
        self.fields = {t: self.col(c) for t, c in self.binding.term_columns.items()}
        self.fields[self.fact.day_term], self.period_gate = self._clock()
        self.edges, self.lookup_keys = [], []
        for index, node in enumerate(branch.joins):
            edge = graph.binding.relations[node.edge_id]
            if node.right_id:
                self.lookup_keys.extend(left for left, _ in edge.join_keys if left not in self.lookup_keys)
                continue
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

    def fork(self):
        """Keep proof-statement parameters separate from the aggregate compiler."""
        builder = copy(self)
        builder._params = self._params.copy()
        return builder

    def term(self, term):
        value = self.source_value(term)
        kind = self.graph.glossary.terms[term].value_kind
        if kind == "number" and self.dialect == "sqlite":
            return func("TG_NUM", value)
        if kind == "boolean":
            return self.boolean_column(value, self.binding.term_columns.get(term))
        if kind in {"text", "code", "identity"}:
            return self.text(value)
        return value

    def source_value(self, term):
        """Normalize padded strings and decode PostgreSQL MONEY before driver conversion."""
        value = self.fields[term].copy()
        if (self.dialect == "postgres" and self.graph.glossary.terms[term].value_kind == "number"
                and self.physical(term).upper() == "MONEY"):
            return sql.cast(value, "DECIMAL")
        return _unpad(value, self.physical(term))

    def physical(self, term):
        if term in self.verified_types:
            return self.verified_types[term]
        column = self.binding.term_columns.get(term)
        if column:
            return self.binding.physical_types.get(column, "")
        for node in self.branch.joins:
            edge = self.graph.binding.relations[node.edge_id]
            if term in edge.exposed_terms:
                return edge.physical_types.get(edge.exposed_terms[term], "")
        return ""

    def boolean_column(self, value, column):
        if self.dialect == "sqlite":
            return func("TG_BOOL", value)
        encoding = self.boolean_encoding(column)
        require(encoding, "boolean_type", "布尔字段缺少可核验的物理类型。")
        return self.text(func("LOWER", value)) if encoding == "text" else value

    def boolean_param(self, column, value):
        encoding = "int" if self.dialect == "sqlite" else self.boolean_encoding(column)
        require(encoding, "boolean_type", "布尔字段缺少可核验的物理类型。")
        return self.bind({"boolean": value, "int": int(value), "text": str(value).lower()}[encoding])

    def boolean_encoding(self, column):
        if column and column == self.binding.cancelled_column:
            # Preview may lack a declaration. Live metadata always refines this
            # before dispatch (including native BOOLEAN and MySQL TINYINT).
            return boolean_encoding(self.control_types.get(column, "INTEGER"))
        return boolean_encoding(self.binding.physical_types.get(column))

    def revision_keys(self):
        validate_grain(self.fact, self.binding)
        day = [self.fields[self.fact.day_term]] if self.fact.moved_day_policy == "day_scoped" else []
        return [*day, *self.grain_keys()]

    def invalid_revision(self, revision):
        if self.dialect == "sqlite":
            # SQLite integer affinity still permits mixed runtime storage.
            return func("TYPEOF", revision).neq(self.bind("integer"))
        if self.dialect == "postgres":
            specials = [self.bind(v) for v in ("NaN", "Infinity", "-Infinity", "infinity", "-infinity")]
            return sql.or_(revision.is_(sql.Null()), sql.In(this=sql.cast(revision, "TEXT"), expressions=specials))
        return revision.is_(sql.Null())

    def visibility(self):
        scan = self.branch.scan
        if not scan.as_of:
            return []
        known = self.binding.known_at_column
        require(known, "unsupported_as_of", "无法还原知识时点。")
        return [self.visible(known, scan.as_of, self.graph.binding.calendar, self.control_types.get(known, ""))]

    def moved_day_query(self):
        validate_grain(self.fact, self.binding)
        # Group the entire visible history by entity *without* a period
        # restriction. Even a move across either endpoint invalidates the key.
        day = self.fields[self.fact.day_term]
        inside = sql.Count(this=choose(self.period_gate, day))
        different = sql.Count(this=sql.Distinct(expressions=[day])) > self.bind(1)
        moved = sql.or_(different, inside.neq(sql.Count(this=sql.Star())))
        keys = sql.select(self.bind(1)).from_(self.table(self.binding.table))
        if where := self.visibility():
            keys = keys.where(*where)
        keys = keys.group_by(*self.grain_keys()).having(sql.and_(inside > self.bind(0), moved))
        return sql.select(sql.Count(this=sql.Star())).from_(keys.subquery("moved"))

    def group_key(self, term):
        kind = self.graph.glossary.terms[term].value_kind
        if self.dialect == "sqlite" or kind in {"identity", "code", "text"}:
            return self.key(self.source_value(term), kind)
        return self.term(term)

    def grain_keys(self):
        return [self.group_key(t) for t in self.fact.grain_terms]

    def needs_key_stream(self):
        """Native equality cannot implement decimal-text parsing or policy rounding."""
        if self.dialect == "sqlite":
            return False  # TG_KEY_* already uses the exact ingest functions
        for term in self.fact.grain_terms:
            kind = self.graph.glossary.terms[term].value_kind
            physical = self.physical(term)
            if kind == "boolean" and not boolean_encoding(physical):
                return True
            if kind == "number":
                if self.graph.numeric.mode == "bounded_decimal":
                    if not integer_type(physical):
                        return True
                elif physical and storage(physical) == "text":
                    return True
        return False

    def validation_counts(self):
        """Force checks on all effective inputs before P, even if no operand uses that row.

        An aggregate over the unfiltered grain cannot be optimized away like an
        unused projection in a subquery. SQLite uses the same parser as reference
        ingest. PostgreSQL NUMERIC admits non-finite values and even NaN = NaN.
        """
        numeric, flags = [], []
        for term in sorted(set(self.detail_terms()) | set(self.fact.grain_terms)):
            if term not in self.fields:
                continue  # Exact local lookup values are ingested before P.
            kind = self.graph.glossary.terms[term].value_kind
            raw = self.fields[term]
            if kind == "number":
                if self.dialect == "sqlite":
                    numeric.append(func("TG_VALIDATE_NUM", raw).eq(self.bind(0)))
                elif self.dialect == "postgres":
                    if (term not in self.binding.term_columns or self.graph.numeric.mode == "bounded_decimal"
                            or self.physical(term) and storage(self.physical(term)) == "text"):
                        # Never cast untrusted text in SQL. Exact streaming ingests
                        # these driver values before evaluating any predicate.
                        continue
                    value = self.source_value(term)
                    spelling = sql.cast(value, "TEXT")
                    # number() bounds the driver's decimal spelling to 128
                    # characters and the absolute exponent to 120. PostgreSQL
                    # NUMERIC expands positive powers and retains fractional scale.
                    numeric.extend([
                        sql.In(this=spelling, expressions=[self.bind(v) for v in ("NaN", "Infinity", "-Infinity")]),
                        func("LENGTH", spelling) > self.bind(128),
                        func("SCALE", sql.cast(value, "DECIMAL")) > self.bind(120),
                    ])
            elif kind == "boolean":
                if self.dialect != "sqlite" and (term not in self.binding.term_columns
                                                 or not boolean_encoding(self.physical(term))):
                    continue  # unknown native representations use exact streaming
                col = self.binding.term_columns.get(term)
                allowed = [self.boolean_param(col, v) for v in (False, True)]
                flags.append(negate(sql.In(this=self.term(term), expressions=allowed)))

        def violations(tests):
            if not tests:
                return self.bind(0)
            return sql.Count(this=choose(sql.or_(*tests), self.bind(1)))

        return violations(numeric), violations(flags)

    def reserved_count(self):
        """Only the grouping layer can introduce the missing-member token."""
        terms = set(self.detail_terms()) | set(self.fact.grain_terms)
        tests = [self.text(self.source_value(t)).eq(self.bind(UNKNOWN_MEMBER)) for t in sorted(terms & self.fields.keys())
                 if self.graph.glossary.terms[t].value_kind in {"identity", "code", "text"}]
        return sql.Count(this=choose(sql.or_(*tests), self.bind(1))) if tests else self.bind(0)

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

        def param(value):
            if kind == "boolean":
                return self.boolean_param(self.binding.term_columns.get(atom.term_id), value)
            return self.bind(value, "date" if kind == "date" else "text")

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
                right = param(value)
            return _COMPARE[op](this=left, expression=right)

        if atom.op in {"in", "not_in"}:
            if kind == "number":
                test = sql.or_(*(comparison(value) for value in atom.values))
            else:
                test = sql.In(this=column, expressions=[param(v) for v in atom.values])
            return negate(test) if atom.op == "not_in" else test
        return comparison(atom.values[0])

    def source(self, *, joins=False, proof=False, before_cancellation=False):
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
        where = self.visibility()
        if self.fact.revision_mode == "latest":
            # DENSE_RANK keeps every tied winner for the separate pre-cancel proof.
            # Day-scoped identities are invariant under the period gate. With
            # entity-scoped identities it must stay outside the window.
            if self.fact.moved_day_policy == "day_scoped":
                where.append(gate)
            revision = self.col(binding.revision_column)
            # Keep malformed ordinals visible to the conflict check.
            # MySQL's emulated NULLS FIRST would inject unbound 1/0 literals.
            missing = choose(self.invalid_revision(revision), self.bind(1), self.bind(0))
            rank = sql.Window(this=sql.DenseRank(), partition_by=self.revision_keys(),
                              order=sql.Order(expressions=[missing.desc(), revision.desc()]))
            projected = {binding.term_columns[t] for t in scan.projected_terms}
            projected.add(binding.revision_column)
            projected.update(k for _, edge in self.edges for k, _ in edge.join_keys)
            projected.update(self.lookup_keys)
            if binding.cancelled_column:
                projected.add(binding.cancelled_column)
            sub = sql.select(*(self.col(c) for c in sorted(projected)),
                             rank.as_("tg_revision_rank", quoted=True)).from_(source)
            if where:
                sub = sub.where(*where)
            source = sub.subquery(sql.to_identifier("f", quoted=True))
            where = [sql.column("tg_revision_rank", table="f", quoted=True).eq(self.bind(1))]
            if self.fact.moved_day_policy == "reject_moved_day":
                where.append(gate)
        else:
            where.append(gate)
        if binding.cancelled_column and not before_cancellation:
            col = binding.cancelled_column
            where.append(self.boolean_column(self.col(col), col).eq(self.boolean_param(col, False)))
        query = sql.select().from_(source)
        if joins:
            for alias, edge in self.edges:
                tests = []
                right_types = self.lookup_types.get(edge.edge_id, edge.physical_types)
                for a, b in edge.join_keys:
                    kind = self.control_types.get(a)
                    left = _unpad(self.col(a), kind)
                    right = _unpad(self.col(b, alias), right_types.get(b))
                    # Live metadata verifies both sides have the same family.
                    # Text equality must not inherit NOCASE or accent folding.
                    if self.dialect == "sqlite":
                        # SQLite affinity permits text even in numeric columns.
                        left = sql.Collate(this=left, expression=sql.to_identifier("BINARY", quoted=True))
                    elif not kind or storage(kind) == "text":
                        left, right = self.text(left), self.text(right)
                    tests.append(left.eq(right))
                condition = sql.and_(*tests)
                query = query.join(self.table(edge.to_table, alias), on=condition, join_type="LEFT")
        return query.where(*where) if where else query

    def filter_gate(self, predicate, schedule):
        gate = self.predicate(predicate) if predicate else None
        if schedule is None:
            return gate
        day = self.term(schedule.day_term)
        case = sql.case()
        for item in schedule.slices:
            period, expr = item.period, item.effective_predicate
            inside = (day.eq(self.bind(period.start.isoformat(), "date")) if period.days == 1
                      else self.window(day, period))
            case = case.when(inside, self.predicate(expr) if expr else self.bind(True), copy=False)
        # Only the complete gate is tested for TRUE, never an inner NOT operand.
        selected = sql.and_(negate(day.is_(sql.Null())), self.window(day, schedule.period),
                            case.else_(self.bind(False), copy=False))
        return sql.and_(gate, selected) if gate is not None else selected

    def _typed_zero(self, op):
        return op.missing == "zero" and self.dialect != "sqlite"

    def accumulator(self, spec):
        """Return value, qualified support, non-null support and invalid-domain count."""
        op = self.graph.operands[spec.operand_id]
        gate = self.filter_gate(spec.filter_expr, spec.rule_schedule)
        one, zero = self.bind(1), self.bind(0)
        qualified = sql.Count(this=choose(gate, one)) if gate is not None else sql.Count(this=sql.Star())
        if spec.op == "count" and not spec.measure_term:
            return [qualified, qualified, qualified, zero]
        raw = self.term(spec.measure_term)
        # Keep the original column for NULL checks. No conversion is needed here.
        valid = sql.Count(this=choose(gate, self.fields[spec.measure_term]))
        missing_value = zero
        if self._typed_zero(op):
            kind = self.graph.glossary.terms[spec.measure_term].value_kind
            if kind == "boolean":
                missing_value = self.boolean_param(self.binding.term_columns.get(spec.measure_term), False)
            elif kind != "number":
                # The reference zero is numeric, distinct from every text key
                # (including "0"). COALESCE(text, 0) either coerces or fails.
                if spec.op == "distinct":
                    keys = sql.Count(this=sql.Distinct(expressions=[choose(gate, raw)]))
                    return [keys + choose(qualified > valid, one, zero), qualified, valid, zero]
                if spec.op == "count":
                    return [qualified, qualified, valid, zero]
        value = sql.Coalesce(this=raw, expressions=[missing_value]) if op.missing == "zero" else raw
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
        query = self.source(joins=True)
        # Native timestamp calendars have a CASE per day. Repeating that CASE
        # for each rule boundary is quadratic. Project it once, without changing
        # any existing statement that already fits the contract.
        if self.graph.rule_layers and isinstance(self.fields[self.fact.day_term], sql.Case):
            branch = self.branch
            if not any(n and n.rule_schedule for n in (branch.population, *branch.aggregate.accumulators)):
                original = self._aggregate(query)
                if len(original.sql(dialect=self.dialect)) <= _SQL_LIMIT:
                    return original
            outer = copy(self)
            aliases = {t: f"v{i}" for i, t in enumerate(self.detail_terms())}
            inner = query.select(*(self.fields[t].as_(alias, quoted=True) for t, alias in aliases.items()))
            outer.fields = {t: self.col(alias) for t, alias in aliases.items()}
            return outer._aggregate(sql.select().from_(inner.subquery(sql.to_identifier("f", quoted=True))))
        return self._aggregate(query)

    def _aggregate(self, query):
        node = self.branch.aggregate
        if self.branch.population:
            population = self.branch.population
            query = query.where(self.true_only(self.filter_gate(population.predicate, population.rule_schedule)))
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
            # MySQL native prepared statements assign different parameter slots
            # to SELECT and GROUP BY occurrences. Test the 0/1 level directly
            # there so ONLY_FULL_GROUP_BY recognizes the identical expression.
            child = level if self.dialect == "mysql" else level.eq(self.bind(1))
            keys = [level, *(choose(child, self.group_key(t)) for t in node.group_terms)]
            query = query.group_by(*keys)
        values = [v for spec in node.accumulators for v in self.accumulator(spec)]
        return query.select(*keys, sql.Count(this=sql.Star()), *values)

    def detail_terms(self, *, include_groups=True):
        node = self.branch.aggregate
        terms = set(node.group_terms) if include_groups else set()
        if population := self.branch.population:
            terms.update(filter_terms(population.predicate, population.rule_schedule))
        for op in node.accumulators:
            if op.measure_term:
                terms.add(op.measure_term)
            terms.update(filter_terms(op.filter_expr, op.rule_schedule))
            if op.op == "latest":
                terms.add(self.fact.day_term)
        return sorted(terms)

    def scan_terms(self):
        terms = set(self.detail_terms()) & self.fields.keys()
        if self.branch.lookups:
            terms.add(self.fact.day_term)
        return sorted(terms)

    def lookup_statement(self, lookup, dialect):
        edge = self.graph.binding.relations[lookup.edge_id]
        b = SQL(dialect)
        types = self.lookup_types.get(edge.edge_id, edge.physical_types)
        fields = [sql.cast(b.col(col), "DECIMAL") if dialect == "postgres" and types.get(col, "").upper() == "MONEY"
                  else _unpad(b.col(col), types.get(col)) for col in lookup.projected_columns]
        query = sql.select(*fields).from_(b.table(lookup.table))
        if lookup.as_of and edge.known_at_col:
            query = query.where(b.visible(edge.known_at_col, lookup.as_of, self.graph.binding.calendar,
                                          types.get(edge.known_at_col, "")))
        return b.statement(query, lookup.source_id, [lookup.node_id])

    def compile(self, *, reference=False):
        if self.fact.revision_mode in {"latest", "increments"} or self.fact.moved_day_policy == "reject_moved_day":
            require(not self.needs_key_stream(), "revision_grain",
                    "修订键必须能在来源端无损分组，请绑定已规范化的业务键或生效视图。")
        if reference:
            fields = [self.source_value(t) for t in self.scan_terms()]
            fields.extend(_unpad(self.col(c), self.control_types.get(c)) for c in self.lookup_keys)
            fields = fields or [self.bind(1)]
            query = self.source(joins=True).select(*fields)
            nodes = [self.branch.scan.node_id, *(j.node_id for j in self.branch.joins if not j.right_id)]
        else:
            query, nodes = self.aggregate_query(), self.branch.nodes
        return self.statement(query, self.branch.scan.source_id, nodes,
                              scheduled=not reference and bool(self.graph.rule_layers))


def _streaming_reason(graph, dialect, builders):
    if any(b.branch.lookups for b in builders):
        return "local pinned lookups with exact temporal and multiplicity checks"
    if dialect == "sqlite" and (graph.numeric.decimal_scale or 0) >= 14:
        return "SQLite decimal scale >= 14 risks scaled integer overflow"
    if any(b.sqlite_range_guard for b in builders):
        return "SQLite exact inputs or sums may exceed scaled integer range"
    if any(op.op == "latest" for op in graph.operands.values()):
        return "latest requires an exact tie check"
    if dialect != "sqlite" and graph.numeric.mode == "bounded_decimal":
        # Native ROUND(float) is neither portable nor an implementation of Decimal.quantize.
        return "driver decimal quantization before predicates"
    for builder in builders:
        for term in sorted(set(builder.detail_terms()) | set(builder.fact.grain_terms)):
            kind, physical = graph.glossary.terms[term].value_kind, builder.physical(term)
            if dialect != "sqlite" and kind == "boolean" and (
                    term not in builder.binding.term_columns or not boolean_encoding(physical)):
                return "boolean physical encoding requires exact streaming"
            if kind == "number" and term not in builder.binding.term_columns:
                return "joined numeric domain requires exact streaming before predicates"
            if kind == "number" and physical and graph.numeric.mode == "strict_exact" and storage(physical) == "text":
                # SQLite's TG_KEY_NUM canonicalizes keys without scaled arithmetic.
                if dialect != "sqlite" or term in builder.detail_terms(include_groups=False):
                    return "lossless decimal text"
    return None


def compile_physical_plan(graph: DefinitionGraph, logical: LogicalPlan, *, dialect: Dialect,
                          source_pins: dict[str, str], actor_domain: str,
                          force_reference_engine: bool = False, rule_compiler: RuleCompiler | None = None,
                          source_dialects: dict[str, Dialect] | None = None) -> PhysicalPlan:
    return verified_physical_plan(graph, logical, dialect, source_pins, actor_domain, force_reference_engine,
                                  rule_compiler, source_dialects)[0]


def verified_physical_plan(graph, logical, dialect, source_pins, actor_domain, force_reference_engine,
                           rule_compiler, source_dialects):
    request, schedules = verified_dispatch(graph, logical, rule_compiler)
    validate_pins(graph, source_pins)
    builders = [FactSQL(graph, b, dialect) for b in branches(logical)]
    plan = lower_verified_plan(graph, logical, builders, source_pins, actor_domain, force_reference_engine,
                               source_dialects=source_dialects)
    return plan, request, schedules, builders


def validate_pins(graph, source_pins):
    expected = v2_source_requirements(graph)
    require(expected.keys() == source_pins.keys() and
            all(isinstance(v, str) and v.strip() for v in source_pins.values()),
            "source_changed", "事实、关联或完整性依据的来源向量不符。")
    require(all(not pin or pin == source_pins[sid] for sid, pin in expected.items()),
            "snapshot_changed", "事实、关联或独立清单快照不符。")


def plan_signature(graph, logical, decision, actor_domain, source_pins, statement_digests):
    return digest([graph.wire(), logical.wire(), decision, actor_domain, source_pins, statement_digests])


def lower_verified_plan(graph, logical, builders, source_pins, actor_domain, force_reference_engine,
                        *, source_dialects=None):
    """Seal the actual engine, statement and parameters after any live type refinement."""
    dialect = builders[0].dialect
    reason = "explicit exact reference" if force_reference_engine else _streaming_reason(graph, dialect, builders)

    def compile_statements(reference):
        statements = []
        for builder in builders:
            # Keep assurance parameter allocation independent of the selected engine.
            statements.append(builder.fork().compile(reference=reference))
            for lookup in builder.branch.lookups:
                provider = (source_dialects or {}).get(lookup.source_id, dialect)
                statements.append(builder.lookup_statement(lookup, provider))
        return statements

    try:
        statements = compile_statements(bool(reason))
    except _ScheduleBudget:
        # No dispatch yet. All facts must use the same decision, including
        # branches compiled before a large IN list exhausted the bind budget.
        reason = "rule schedule exceeds SQL length or parameter budget"
        statements = compile_statements(True)
    require(len(statements) <= 24, "statement_budget", "事实与关联查询超出语句上限。")
    pushed = [nid for statement in statements for nid in statement.node_ids]
    decision = PushdownDecision(
        engine=("python_exact_ref" if force_reference_engine else "hybrid_streaming") if reason else "sql_pushdown",
        dialect=dialect, pushed_node_ids=pushed, local_node_ids=sorted(logical.nodes.keys() - set(pushed)),
        fallback_reason=reason, row_limit_mode="streaming_batched" if reason else "unbounded_pushdown",
        sql_three_valued_guard=True,
    )
    signature = plan_signature(graph, logical, decision.wire(), actor_domain, source_pins,
                               [s.statement_digest for s in statements])
    return PhysicalPlan(plan_id=signature, logical=logical, decision=decision, numeric_policy=graph.numeric,
                        actor_domain=actor_domain, source_pins=source_pins, statements=statements)
