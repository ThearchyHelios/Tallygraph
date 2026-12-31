"""Finite predicates. A tree refers to occurrences, never to deduplicated fields."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, time
from decimal import Decimal
from fractions import Fraction
from functools import cached_property, lru_cache
from typing import Literal
from uuid import UUID

from pydantic import Field

from ..contracts import Contract, Json, Refusal, exact, number, require
from .binding import Calendar, DateKind, Predicate
from ..v2_contracts.tsm_ir import NumericPolicy, PredicateExpr

Kind = Literal["number", "text", "code", "identity", "boolean", "date"]
INVERSE = {"eq": "ne", "gt": "le", "lt": "ge", "in": "not_in", "present": "is_null"}
INVERSE.update({b: a for a, b in INVERSE.items()})


class Domain(Contract):
    kind: Kind
    physical: str
    date_kind: DateKind = Field(default="business_date", exclude_if=lambda v: v == "business_date")
    calendar: Calendar | None = Field(default=None, exclude_if=lambda v: v is None)
    numeric: NumericPolicy | None = Field(default=None, exclude_if=lambda v: v is None)

    def read(self, raw, *, literal=False):
        family = storage(self.physical, self.numeric)
        if literal or self.kind != "number" or not self.numeric or self.numeric.mode == "strict_exact":
            reject_float(raw)
        if raw is None:
            return None
        if not literal:
            if isinstance(raw, UUID) and self.physical.upper() == "UUID":
                raw = str(raw)
            if isinstance(raw, time) and self.physical.upper().startswith("TIME"):
                raw = raw.isoformat()
            if self.date_kind != "business_date" or family == "timestamp":
                from ..tse.calendar import locate
                check_clock(self.physical, self.date_kind, self.calendar)
                require(self.kind == "date", "clock_required", "时间戳仅支持按声明归入业务日。")
                return locate(raw, self.date_kind, self.calendar)[0]
            # Native DECIMAL is sealed as lossless decimal text after driver-type verification.
            numeric = type(raw) in (int, Decimal, float) or (isinstance(raw, str) and decimal_type(self.physical))
            require({"text": isinstance(raw, str), "number": numeric,
                     "boolean": type(raw) is bool, "date": type(raw) in (date, str)}[family],
                    "physical_type", f"实收类型不符合 {self.physical}，请核对列类型和精度。")
        if self.kind == "number":
            require(type(raw) in (int, str, Decimal, float) and (literal or "/" not in str(raw)),
                    "numeric_type", "精确数值仅接受整数、十进制文本或精确小数。")
            return number(raw) if literal else quantize_numeric(raw, self.numeric)
        if self.kind == "date":
            try:
                value = date.fromisoformat(str(raw))
                if value.isoformat() == str(raw):
                    return value
            except ValueError:
                pass
            raise Refusal("invalid_date", "业务日期须为有效的 ISO 年月日。")
        if self.kind == "boolean":
            if type(raw) is bool:
                return raw
            if raw in ("true", "false"):
                return raw == "true"
            if storage(self.physical) == "number" and type(raw) is int and raw in (0, 1):
                return bool(raw)
            raise Refusal("boolean_type", "布尔值须为真假值、true/false 或经确认的整数 0/1。")
        if self.kind in ("code", "identity"):
            require(type(raw) in (int, str), "invalid_code", "编码和身份只支持整数或不透明文本。")
            return str(raw)
        require(isinstance(raw, str), "text_type", "文本比较要求文本常量，不隐式转换数值或布尔。")
        return raw

    def key(self, raw):
        value = self.read(raw)
        if value is None:
            return None
        if self.kind == "number":
            return exact(value)
        if self.kind == "boolean":
            return "true" if value else "false"
        return str(value)


FLOAT_REMEDY = "不接收 FLOAT、REAL 或 DOUBLE。二进制浮点不能证明十进制精度，请在上游以原始精确值提供 DECIMAL、整数或经确认的十进制文本。"


def reject_float(value):
    require(not isinstance(value, float), "binary_precision", FLOAT_REMEDY)


def quantize_numeric(value, policy: NumericPolicy | None = None) -> Fraction:
    """The one ingest rounding point. Exact quotient/remainder avoids context and double rounding."""
    if policy is None or policy.mode == "strict_exact":
        reject_float(value)
        return number(value)
    # number parses a finite float via its shortest round-trip decimal spelling.
    raw = number(value)
    scale = 10 ** policy.decimal_scale
    units, remainder = divmod(abs(raw.numerator) * scale, raw.denominator)
    if 2 * remainder > raw.denominator or (
            2 * remainder == raw.denominator and (policy.rounding == "HALF_UP" or units % 2)):
        units += 1
    return Fraction(-units if raw < 0 else units, scale)


def decimal_type(physical):
    return physical.upper().partition("(")[0].strip().removesuffix(" UNSIGNED") in {
        "DECIMAL", "NUMERIC", "NUMBER", "DEC", "FIXED", "MONEY"}


def storage(physical, numeric: NumericPolicy | None = None):
    require(isinstance(physical, str) and 0 < len(physical) <= 256, "physical_type", "缺少可核对的列类型。")
    return _storage(physical, numeric is not None and numeric.mode == "bounded_decimal")


@lru_cache(maxsize=256)
def _storage(physical, bounded):
    spec = " ".join(physical.upper().split())
    if re.fullmatch(r"(?:REAL|DOUBLE(?: PRECISION)?|FLOAT[48]?|BINARY_DOUBLE|BINARY_FLOAT)"
                    r"(?:\([0-9]+(?:, *[0-9]+)?\))?(?: UNSIGNED)?", spec):
        require(bounded, "binary_precision", FLOAT_REMEDY)
        return "number"
    # Parse storage declarations, including the zone suffix after a precision. Never
    # accept an unknown type merely because it starts with a supported type name.
    if re.fullmatch(r"(?:(?:TIMESTAMPTZ|DATETIME)(?:\([0-6]\))?|"
                    r"TIMESTAMP(?:\([0-6]\))?(?: WITH(?:OUT)? TIME ZONE)?)", spec):
        return "timestamp"
    if re.fullmatch(r"(?:INT[248]?|INTEGER|SMALLINT|BIGINT|TINYINT|MEDIUMINT)(?:\([0-9]+\))?(?: UNSIGNED)?", spec):
        return "number"
    if spec == "MONEY" or re.fullmatch(
            r"(?:DECIMAL|NUMERIC|NUMBER|DEC|FIXED)(?:\([0-9]+(?:, *-?[0-9]+)?\))?(?: UNSIGNED)?", spec):
        return "number"
    if spec == "UUID" or re.fullmatch(r"TIME(?:\([0-6]\))?(?: WITH(?:OUT)? TIME ZONE)?", spec):
        return "text"  # A bare time of day is opaque. It has no business date.
    if re.fullmatch(r"(?:TEXT|LONGTEXT|MEDIUMTEXT|TINYTEXT|VARCHAR2?|STRING|CHAR|NCHAR|NVARCHAR2?|"
                    r"BPCHAR|CHARACTER(?: VARYING)?)(?:\([0-9]+(?: CHAR| BYTE)?\))?", spec):
        return "text"
    if spec in {"BOOL", "BOOLEAN"}:
        return "boolean"
    if spec == "DATE":
        return "date"
    raise Refusal("physical_type", "尚不能无损绑定此列类型，请使用精确且可核对的来源。")


def check_clock(physical, date_kind, calendar):
    family = storage(physical)
    if date_kind == "business_date":
        require(family in {"date", "text"}, "clock_required",
                "业务日须为日期。TIMESTAMP 需声明 local_time 或 instant 转换及业务日历时区。")
        return
    require(date_kind in {"local_time", "instant"} and calendar and "zone" in calendar.model_fields_set
            and family in {"timestamp", "text"}, "clock_required", "时间戳须声明转换方式和业务日历时区。")
    declared = " ".join(physical.upper().split())
    if " WITH TIME ZONE" in declared or declared.startswith("TIMESTAMPTZ"):
        require(date_kind == "instant", "unsafe_cast", "带时区时间戳须按实际时刻转换。")
    if " WITHOUT TIME ZONE" in declared or declared.startswith("DATETIME"):
        require(date_kind == "local_time", "unsafe_cast", "无偏移时间戳须明确本地日历时区。")


def domain(physical, kind=None, *, date_kind="business_date", calendar=None, numeric: NumericPolicy | None = None):
    family = storage(physical, numeric)
    if family == "timestamp" or date_kind != "business_date":
        check_clock(physical, date_kind, calendar)
        require(kind == "date", "clock_required", "时间戳仅可显式转换为业务日。")
        return Domain(kind=kind, physical=physical, date_kind=date_kind, calendar=calendar)
    kind = kind or family
    require(kind == family or (family == "text" and kind in {"code", "identity", "number", "boolean", "date"})
            or (family == "number" and kind in {"code", "identity", "boolean"}),
            "unsafe_cast", f"不能将 {physical} 作为 {kind} 使用。")
    return Domain(kind=kind, physical=physical, numeric=numeric if kind == "number" else None)


@dataclass(frozen=True, slots=True)
class _SourceDomain:
    """tse/2 source predicates use each literal's type, including lexical order.

    Only the manual binding adapter can select this conversion. Scoped fields
    always use their declared Domain, even when a literal has a different type.
    """
    text: bool

    def read(self, raw, *, literal=False):
        reject_float(raw)
        if raw is None:
            return None
        if self.text:
            return str(raw)
        return number(int(raw) if isinstance(raw, bool) else raw)


def literals(atom, spec):
    require(atom.op not in ("gt", "ge", "lt", "le")
            or isinstance(spec, _SourceDomain) or spec.kind in ("number", "date"),
            "unordered_type", f"{atom.field} 不具备已确认的数值或日期顺序。")
    return tuple(spec.read(v, literal=True) for v in atom.values)


@dataclass(frozen=True)
class _Term:
    field: str
    op: str
    values: tuple
    domain: Domain | _SourceDomain

    @cached_property
    def constants(self):
        # Bound once per occurrence and execution. Keep short-circuited branches lazy.
        parsed = literals(self, self.domain)
        return frozenset(parsed) if self.op in ("in", "not_in") else parsed

    def raw(self, row):
        require(self.field in row, "missing_field", "缺少条件字段，不能代作空值。")
        return row[self.field]


def compare(atom, raw, spec):
    require(atom.op in INVERSE, "logic_op", "未知的比较运算。")
    if isinstance(spec, _SourceDomain) and raw is None and atom.op not in ("is_null", "present"):
        # A source WHERE on NULL never attempts numeric conversion.
        return None
    values = atom.constants if isinstance(atom, _Term) and atom.domain is spec else literals(atom, spec)
    if atom.op in ("is_null", "present"):
        if raw is not None and isinstance(spec, Domain) and spec.kind == "number":
            spec.read(raw)  # Invalid numeric material cannot establish even a presence claim.
        return (raw is None) == (atom.op == "is_null")
    value = spec.read(raw)
    if value is None:
        return None
    if atom.op in ("gt", "ge", "lt", "le"):
        ref = values[0]
        return {"gt": value > ref, "ge": value >= ref, "lt": value < ref, "le": value <= ref}[atom.op]
    return (value in values) == (atom.op in ("eq", "in"))


def conjunction(ids):
    return ids[0] if len(ids) == 1 else {"all": ids} if ids else None


def validate(tree, count):
    """Each leaf must have one route. Represent negation explicitly, including its extent."""
    seen = []
    def visit(node, depth):
        require(depth <= 12 and len(seen) <= count, "logic_limit", "条件嵌套过深或引用重复。")
        if type(node) is int:
            seen.append(node)
            return
        require(isinstance(node, dict) and len(node) == 1, "logic_shape", "逻辑节点须有唯一运算。")
        op, children = next(iter(node.items()))
        if op == "not":
            visit(children, depth+1)
            return
        require(op in ("all", "any") and isinstance(children, list) and 2 <= len(children) <= count,
                "logic_arity", "合取和析取至少需要两个明确操作数。")
        for child in children:
            visit(child, depth+1)
    if tree is not None:
        visit(tree, 0)
    require(sorted(seen) == list(range(count)), "logic_coverage", "每段限制必须恰好使用一次。")
    return tree


def evaluate(tree, leaf):
    if tree is None:
        return True
    if type(tree) is int:
        return leaf(tree)
    if "not" in tree:
        value = evaluate(tree["not"], leaf)
        return None if value is None else not value
    op, children = next(iter(tree.items()))
    decisive = op == "any"
    unknown = False
    for child in children:
        value = evaluate(child, leaf)
        if value is decisive:
            return decisive
        unknown |= value is None
    return None if unknown else not decisive


def expression(branches):
    """Lift the stored disjunction of conjunctions into the same tree as questions."""
    atoms, terms = [], []
    for branch in branches:
        terms.append(conjunction(list(range(len(atoms), len(atoms) + len(branch)))))
        atoms.extend(branch)
    return ({"any": terms} if len(terms) > 1 else conjunction(terms)), atoms


def normalize(value, negate=False, depth=0):
    """Bounded conversion of model expressions to stored normal form, preserving SQL unknown."""
    require(depth <= 12 and isinstance(value, dict), "logic_shape", "请显式标明 all、any、not 和原子条件。")
    if "field" in value:
        if not negate:
            return [[value]]
        require(value.get("op") in INVERSE, "logic_op", "不支持该条件的否定。")
        return [[{**value, "op": INVERSE[value["op"]]}]]
    require(len(value) == 1, "logic_shape", "请为每组限制明确一种逻辑运算。")
    op, children = next(iter(value.items()))
    if op == "not":
        return normalize(children, not negate, depth+1)
    require(op in ("any", "all") and isinstance(children, list) and 1 <= len(children) <= 32,
            "logic_shape", "all 或 any 必须带有非空的条件数组。")
    product = (op == "all") != negate
    result = [[]] if product else []
    for child in children:
        terms = normalize(child, negate, depth+1)
        result = [a+b for a in result for b in terms] if product else result + terms
        require(len(result) <= 32 and all(len(t) <= 32 for t in result), "logic_limit", "组合超出可核验范围，需拆分。")
    return result


@dataclass(frozen=True, slots=True)
class PredicateTree:
    """One occurrence per leaf. Preserve UNKNOWN until the whole tree is decided."""
    logic: int | Json | None
    terms: tuple[_Term, ...]

    def __post_init__(self):
        validate(self.logic, len(self.terms))

    def truth(self, row: Json) -> bool | None:
        def leaf(i):
            term = self.terms[i]
            return compare(term, term.raw(row), term.domain)

        return evaluate(self.logic, leaf)

    def matches(self, row: Json) -> bool:
        result = self.truth(row)
        require(result is not None, "unknown_membership", "条件依赖的值缺失，不能按不符合处理。请补值或说明空值语义。")
        return result


def source_condition(predicate: Predicate) -> PredicateTree:
    """Lower a manual source test without treating NULL as the complement of a match."""
    field, op, values = predicate.column, predicate.op, predicate.values
    if op in ("in", "not_in") and not all(isinstance(v, str) for v in values):
        # A list may mix strings and integers. Retain ordered, lazy conversions
        # so a match does not attempt to parse later literals against this row.
        terms = tuple(_Term(field, "eq", (v,), _SourceDomain(isinstance(v, str))) for v in values)
        root = 0 if len(terms) == 1 else {"any": list(range(len(terms)))}
        return PredicateTree({"not": root} if op == "not_in" else root, terms)
    spec = _SourceDomain(bool(values) and isinstance(values[0], str))
    return PredicateTree(0, (_Term(field, op, tuple(values), spec),))


def condition(branches, domains: dict[str, Domain]) -> PredicateTree:
    root, atoms = expression(branches)
    require(all(isinstance(domains.get(a.field), Domain) for a in atoms),
            "untyped_release", "条件字段缺少已确认类型。")
    return PredicateTree(root, tuple(_Term(a.field, a.op, tuple(a.values), domains[a.field]) for a in atoms))


def condition_expr(expr: PredicateExpr | None, domains: dict[str, Domain]) -> PredicateTree:
    """Lower logical term IDs directly, preserving NOT, leaf occurrences and SQL UNKNOWN."""
    terms = []

    def lower(node):
        if node.op == "leaf":
            atom = node.leaf
            spec = domains.get(atom.term_id)
            require(spec, "untyped_release", "条件词条缺少已确认类型。")
            kinds = {"boolean": (bool,), "number": (int, str)}.get(spec.kind, (str,))
            require(all(type(v) in kinds for v in atom.values), "literal_type", "条件取值与词条类型不符。")
            terms.append(_Term(atom.term_id, atom.op, tuple(atom.values), spec))
            return len(terms) - 1
        children = [lower(child) for child in node.children]
        if node.op == "not":
            return {"not": children[0]}
        return children[0] if len(children) == 1 else {node.op: children}

    return PredicateTree(lower(expr) if expr else None, tuple(terms))


# A manual role has already been resolved to an opaque member ID. It is not
# the raw source column and must not acquire numeric or calendar conversions.
_MEMBER = domain("TEXT")


def member_filter(filters, logic=None, *, program=None) -> PredicateTree:
    if logic is None:
        logic = conjunction(list(range(len(filters))))
    terms = []
    for f in filters:
        require(f.op in ("in", "exclude"), "logic_op", "未知的成员筛选运算。")
        if program is None:
            field, spec = f.dimension, _MEMBER
        else:
            field = program.roles.get(f.dimension)
            require(field, "unknown_role", "限定条件缺少已绑定的角色。")
            spec = program.domains.get(field)
            require(isinstance(spec, Domain), "untyped_release", "限定字段缺少已确认类型。")
        op = "in" if f.op == "in" else "not_in"
        terms.append(_Term(field, op, tuple(f.members), spec))
    return PredicateTree(logic, tuple(terms))


def fixed_population(population: dict[str, list[str]]) -> PredicateTree:
    terms = tuple(_Term(k, "in", tuple(members), _MEMBER) for k, members in population.items())
    return PredicateTree(conjunction(list(range(len(terms)))), terms)


@dataclass(frozen=True, slots=True)
class Membership:
    """Resolve the statistical population before deciding the question's scope."""
    population: PredicateTree
    scope: PredicateTree

    def classify(self, row: Json) -> tuple[bool, bool]:
        if not self.population.matches(row):
            return False, False
        selected = self.scope.truth(row)
        require(selected is not None, "unknown_scope", "限定条件结果未知，缺少必要的角色值。")
        return True, selected
