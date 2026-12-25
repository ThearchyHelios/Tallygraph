"""Finite predicates. A tree refers to occurrences, never to deduplicated fields."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal

from ..contracts import Contract, Refusal, exact, number, require

Kind = Literal["number", "text", "code", "identity", "boolean", "date"]
INVERSE = {"eq": "ne", "gt": "le", "lt": "ge", "in": "not_in", "present": "is_null"}
INVERSE.update({b: a for a, b in INVERSE.items()})


class Domain(Contract):
    kind: Kind
    physical: str

    def read(self, raw, *, literal=False):
        if raw is None:
            return None
        if not literal:
            family = storage(self.physical)
            require({"text": isinstance(raw, str), "number": type(raw) in (int, Decimal),
                     "boolean": type(raw) is bool, "date": type(raw) in (date, str)}[family],
                    "physical_type", f"实收类型不符合 {self.physical}，请核对列类型和精度。")
        if self.kind == "number":
            require(type(raw) in (int, str, Decimal) and (literal or "/" not in str(raw)),
                    "numeric_type", "精确数值仅接受整数、十进制文本或精确小数。")
            return number(raw)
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


def storage(physical):
    name = physical.upper().partition("(")[0].strip()
    if name in {"INT", "INTEGER", "SMALLINT", "BIGINT", "TINYINT", "DECIMAL", "NUMERIC", "NUMBER"}:
        return "number"
    if name in {"TEXT", "VARCHAR", "STRING", "CHAR", "NVARCHAR", "CHARACTER VARYING"}:
        return "text"
    if name in {"BOOL", "BOOLEAN"}:
        return "boolean"
    if name == "DATE":
        return "date"
    raise Refusal("physical_type", f"尚不能无损绑定 {physical}，请使用精确且可核对的来源。")


def domain(physical, kind=None):
    family = storage(physical)
    kind = kind or family
    require(kind == family or (family == "text" and kind in {"code", "identity", "number", "boolean", "date"})
            or (family == "number" and kind in {"code", "identity", "boolean"}),
            "unsafe_cast", f"不能将 {physical} 作为 {kind} 使用。")
    return Domain(kind=kind, physical=physical)


def literals(atom, spec):
    require(atom.op not in ("gt", "ge", "lt", "le") or spec.kind in ("number", "date"),
            "unordered_type", f"{atom.field} 不具备已确认的数值或日期顺序。")
    return tuple(spec.read(v, literal=True) for v in atom.values)


def compare(atom, raw, spec):
    values = literals(atom, spec)
    if atom.op == "is_null":
        return raw is None
    if atom.op == "present":
        return raw is not None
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
