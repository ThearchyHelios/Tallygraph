"""Recover the operator tree *between* already located source operands.

Leaf positions survive normalisation, including multiple occurrences of the
same field. Only the TSM normalizer distributes products or inverts tests.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace

from ..contracts import Refusal
from ..tse.request import parse
from ..tsm.predicates import normalize
from .learn_sources import NEGATIVE, prose

_GLUE = re.compile(
    r"(?P<invalid>除非|否则|异或|当且仅当|\b(?:unless|xor|iff)\b)"
    rf"|(?P<neg>并非|并不是|不满足|不符合|非(?!空)|!(?!=)|{NEGATIVE})"
    r"|(?P<any>或者?|以及其中之一|\bor\b|\|\||∨)"
    r"|(?P<all>同时|并且|且|以及|并|与|和|\band\b|&&|∧)"
    r"|(?P<open>[(（])|(?P<close>[)）])", re.I)
_QUANTIFIER = re.compile(r"(?P<any>任(?:意)?一|至少一|\bany of\b)|(?P<all>同时满足|全部满足|\ball of\b)", re.I)
_SUBJECT = re.compile(rf"\s*(?:的(?:记录|对象|行|项)|时)(?:均|全部|一律)?\s*(?:{NEGATIVE})")


@dataclass(frozen=True)
class Formula:
    """DNF references occurrence numbers. Never collapse these by field."""
    branches: tuple[tuple[int, ...], ...]
    atoms: tuple[tuple, ...]

    def groups(self, indexed=None):
        atoms = dict(enumerate(self.atoms)) if indexed is None else indexed
        tests = {i: dict(field=f, op=op, values=list(values)) for i, (f, op, values) in atoms.items()}
        return [[tests[i] for i in branch if i in tests] for branch in self.branches]


def operand(need):
    op = need.op
    if need.alternatives:
        op = {"eq": "in", "ne": "not_in"}[op]
    values = () if op in ("present", "is_null") else (need.value, *need.alternatives)
    return need.field, op, values


def _tokens(tests, body, start):
    """Negation is prefix on a leaf or group, or postfixed to a completed one."""
    head = body[:tests[0].span[0]-start]
    tail = body[tests[-1].span[1]-start:]
    quantifier = _QUANTIFIER.search(head)
    # A predicate qualifying the subject of an exclusion is one operand.
    # A negation inside that subject stays local to its own term.
    paired = re.search(r"(?<!排)除(?:了)?\s*$", head) and re.match(r"\s*(?:之|以)?外", tail)
    if paired:
        yield "neg"
        yield "open"
    scoped = False
    end = 0
    for i in range(len(tests)+1):
        a, b = tests[i].span if i < len(tests) else (start+len(body),)*2
        gap = prose(body[end:a-start])
        if re.search(r"[<>=≠≥≤]", gap):
            raise ValueError
        if not i:
            # A complete heading annotation before the first operand cannot
            # be a grouping of operands (e.g. the host's revision marker).
            gap = re.sub(r"[(（][^()（）]+[)）]", "", gap)
        middle = 0 < i < len(tests)
        tokens = [m.lastgroup for m in _GLUE.finditer(gap)]
        if not i:
            # Roles and headings before a predicate are not operands.
            tokens = [k for k in tokens if k not in ("all", "any")]
            if quantifier and tokens and tokens[-1] == "neg":
                tokens.append("open")
                scoped = True
        if middle and not any(k in ("all", "any") for k in tokens):
            if quantifier and re.fullmatch(r"\s*[、,，]\s*", gap):
                tokens.append(quantifier.lastgroup)
            elif "neg" in tokens:
                tokens.insert(0, "all")
            else:
                raise ValueError
        joined = False
        for k in tokens:
            if k == "neg" and i and (i == len(tests) or "all" in tokens or "any" in tokens):
                # Suffixes before the next binary connector bind on the left.
                if not middle or not joined:
                    k = "whole" if not middle and _SUBJECT.match(tail) else "post"
            if k in ("all", "any"):
                joined = True
            yield k
        if i < len(tests):
            yield i
        end = b-start
    if paired or scoped:
        yield "close"


def _parse(tokens, atoms):
    """Move postfix exclusions to the start of their operand. Use the same
    grammar as TSE queries, including refusal of ambiguous mixed scopes.
    """
    syntax, opens = [], []
    start = 0
    for token in tokens:
        if token == "whole":
            syntax = ["not", "open", *syntax, "close"]
            continue
        if token == "post":
            syntax.insert(start, "not")
            continue
        if token == "open":
            opens.append(len(syntax))
        if token == "close":
            if not opens:
                raise ValueError
            start = opens.pop()
        if type(token) is int:
            start = len(syntax)
        syntax.append({"neg": "not", "all": "and", "any": "or"}.get(token, token))

    paths = {}

    def bind(node, path=()):
        if type(node) is int:
            paths[node] = path
            return {"field": node, "op": atoms[node][1]}
        if "not" in node:
            return {"not": bind(node["not"], (*path, "not"))}
        op, children = next(iter(node.items()))
        return {op: [bind(v, (*path, op, i)) for i, v in enumerate(children)]}

    return normalize(bind(parse(syntax))), paths


def assemble(tests, body, start):
    """Return occurrence-aware needs, the legacy connective and a proof gap."""
    if not tests:
        return [], "", ""
    if tests[0].choice and len(tests) > 1:
        # A question contrasts proposals. Each option has its own negation
        # and grouping. Never blend them into a single row disjunction.
        alternatives = list(re.finditer(r"还是|\bversus\b", prose(body), re.I))
        if alternatives:
            resolved = []
            left = 0
            for boundary in [*alternatives, None]:
                right = boundary.start() if boundary else len(body)
                subset = [t for t in tests if start+left <= t.span[0] < start+right]
                group, _, error = assemble(subset, body[left:right], start+left)
                if error or not group:
                    return tests, "", error or "备选条件未能分别定位"
                resolved.extend(group)
                left = boundary.end() if boundary else right
            return resolved, "", ""
    atoms = [operand(t) for t in tests]
    try:
        normal, paths = _parse(_tokens(tests, body, start), atoms)
    except (Refusal, ValueError) as exc:
        if isinstance(exc, Refusal) and exc.code in {"ambiguous_scope", "logic_limit"}:
            return tests, "", exc.message
        return tests, "", "条件分组、否定范围或连接关系无法唯一定位"
    branches = tuple(tuple(a["field"] for a in row) for row in normal)
    ops = {a["field"]: a["op"] for row in normal for a in row}
    formula = Formula(branches, tuple((field, ops[i], values) for i, (field, _, values) in enumerate(atoms)))
    resolved = []
    for i, test in enumerate(tests):
        op = {"in": "eq", "not_in": "ne"}.get(ops[i], ops[i])
        routes = tuple(j for j, row in enumerate(branches) if i in row)
        resolved.append(replace(test, op=op, negated=test.op != op, logic=formula, index=i,
                                path=paths[i], branch=routes, disjunct=len(routes) < len(branches)))
    return resolved, ("any" if len(branches) > 1 else "all") if len(tests) > 1 else "", ""
