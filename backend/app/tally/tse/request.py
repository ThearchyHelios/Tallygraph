"""Executable logical scope shared by binding, planning, evaluation and replay."""
from __future__ import annotations

from pydantic import Field, JsonValue

from ..contracts import Request as BasicRequest, require
from ..tsm.predicates import conjunction, validate


class Request(BasicRequest):
    logic: JsonValue = Field(default=None, exclude_if=lambda v: v is None)


def tree(q):
    root = getattr(q, "logic", None)
    if root is None:
        require(not q.question or len(q.filters) < 2, "missing_logic", "多个自然语言条件缺少连接和作用范围。")
        root = conjunction(list(range(len(q.filters))))
    return validate(root, len(q.filters))


def scope(q):
    root = tree(q)
    return {"logic": root, "atoms": [{"dimension": f.dimension, "op": f.op,
                                     "members": sorted(set(f.members))} for f in q.filters]}


def member_scope(q, program):
    """Canonical membership for endpoint equality, separate from verbatim occurrence routes."""
    from ..tsm.identity import predicate, slots
    from ..tsm.knowledge import Test
    from ..contracts import digest
    refs = slots(program)
    def visit(node):
        if type(node) is int:
            f = q.filters[node]
            col = program.roles[f.dimension]
            test = Test(field=col, op="in" if f.op == "in" else "not_in", values=f.members)
            return digest(predicate(test, program.domains[col], refs[col]))
        if "not" in node:
            return digest(["not", visit(node["not"])])
        op, children = next(iter(node.items()))
        return digest([op, sorted(set(map(visit, children)))])
    root = tree(q)
    return visit(root) if root is not None else None


def explain(q, model):
    def show(node):
        if type(node) is int:
            f = q.filters[node]
            return (model.dimensions[f.dimension].label + (" 属于 " if f.op == "in" else " 排除 ")
                    + "、".join("「" + v + "」" for v in f.members))
        if "not" in node:
            return "非（" + show(node["not"]) + "）"
        op, children = next(iter(node.items()))
        return "（" + (" 且 " if op == "all" else " 或 ").join(map(show, children)) + "）"
    return show(tree(q)) if q.filters else "无额外筛选"


def parse(tokens):
    """Reduce quoted logical connectors. No precedence guessed for mixed operations."""
    pos = 0
    def group(depth=0):
        nonlocal pos
        require(depth <= 12, "logic_limit", "条件嵌套过深。")
        items, op = [], None
        while True:
            negate = False
            while pos < len(tokens) and tokens[pos] == "not":
                pos += 1
                negate = not negate
            require(pos < len(tokens), "missing_operand", "逻辑运算缺少条件。")
            item = tokens[pos]
            pos += 1
            if item == "open":
                item = group(depth+1)
                require(pos < len(tokens) and tokens[pos] == "close", "unclosed", "条件分组缺少结束位置。")
                pos += 1
            else:
                require(type(item) is int, "missing_operand", "请明确每个连接两侧的条件。")
            items.append({"not": item} if negate else item)
            if pos >= len(tokens) or tokens[pos] == "close":
                break
            current = tokens[pos]
            require(current in ("and", "or"), "missing_operator",
                    "两个筛选条件之间缺少逻辑运算。请把连接原话独立分段，use 为 and 或 or，不能标作 connective。")
            require(op is None or op == current, "ambiguous_scope",
                    "同层混用了合取与析取，请按原文明确分组。无明确依据须追问。")
            op = current
            pos += 1
        return items[0] if op is None else {"all" if op == "and" else "any": items}
    root = group() if tokens else None
    require(pos == len(tokens), "unmatched_group", "逻辑条件分组不匹配。")
    return root


def obligations(d, q):
    return {"release": q.release_id, "period": q.period.wire(), "reference": q.reference.wire() if q.reference else None,
            "operations": q.operations, "preferred": q.preferred, "groups": q.groups, "roster": "day_key_equality", "population": d.program.rule.wire()["population"],
            "query": scope(q), "roles": {f.dimension: d.program.roles.get(f.dimension) for f in q.filters},
            "types": {k: v.wire() for k, v in d.program.domains.items()},
            "inputs": {k: v.wire() for k, v in d.program.rule.inputs().items()}}
