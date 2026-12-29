"""Release-level wording derived from execution, without granting access to bindings.

The learning owner can inspect the actual fields, literals and source coordinates.
A catalog reader or tool with only the public release cannot be given those fields.
"""
from __future__ import annotations

from ..tsm.graph import Scoped

VERSION = "tally.execution-view/1.0.0"


def _scope(branches):
    if not branches:
        return "无附加限制"
    if len(branches) == 1:
        return f"须同时满足 {len(branches[0])} 项条件"
    return f"{len(branches)} 组条件中至少满足一组，组内全部满足"


def _term(term):
    return {"sum": "求和", "count": "计数"}[term.op] + "（" + _scope(term.where) + "）"


def describe(definition):
    """Static release conditions only. Caller adds period and query-specific filters."""
    if not isinstance(definition, Scoped):
        return definition.model.description, definition.model.population
    rule = definition.program.rule
    terms = ("分子" + _term(rule.left) + "，分母" + _term(rule.right)
             if rule.right else _term(rule.left))
    population = _scope(rule.population)
    text = "按发布版本执行。总体" + population + "。" + terms + "。"
    if rule.population or any(term.where or term.field for term in rule.inputs().values()):
        text += "这里只列计算结构，具体字段和取值需在有权查看的执行稿中核对。"
    return text, population
