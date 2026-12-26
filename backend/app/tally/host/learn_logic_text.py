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
    r"|(?P<neg>并非|并不是|不满足|不符合|非(?!空)|!(?!=)|\bnot\b)"
    rf"|(?P<exclude>{NEGATIVE})"
    r"|(?P<any>或者?|以及其中之一|\bor\b|\|\||∨)"
    r"|(?P<all>同时|并且|且|以及|并|与|和|\band\b|&&|∧)"
    r"|(?P<open>[(（])|(?P<close>[)）])", re.I)
_QUANTIFIER = re.compile(r"(?P<any>任(?:意)?一|至少一|\bany of\b)|(?P<all>同时满足|全部满足|\ball of\b)", re.I)
_SUBJECT = re.compile(r"(?:的(?:记录|对象|行|项)|者|时|均|全部|一律)\s*$")
_BREAK = re.compile(r"但(?:是)?|\bbut\b", re.I)
_CARDINALITY = re.compile(r"(?:至少|任意?|恰好|至多)\s*(?:[两二三四五六七八九十]|[2-9]\d*)\s*(?:个|条|项)")


def quantified(text):
    return bool(_QUANTIFIER.search(text))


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
    """Lex only *between* occurrences. Preserve predicate verbs until their
    object is known. A logical NOT and an instruction to remove rows do not
    in general have the same extent.
    """
    head = body[:tests[0].span[0]-start]
    tail = body[tests[-1].span[1]-start:]
    quantifier = _QUANTIFIER.search(head)
    if _CARDINALITY.search(head):
        raise ValueError
    # A predicate qualifying the subject of an exclusion is one operand.
    # A negation inside that subject stays local to its own term.
    paired = re.search(r"(?<!排)除(?:了)?\s*$", head) and re.match(r"\s*(?:之|以)?外", tail)
    if paired:
        yield "neg"
        yield "open"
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
        tokens = []
        operators = list(_GLUE.finditer(gap))
        for j, match in enumerate(operators):
            kind = match.lastgroup
            if (not i and kind == "exclude" and tests[0].alternatives and not gap[match.end():].strip()
                    and not _SUBJECT.match(tail.lstrip())):
                # Direct object of the verb is an explicit value list. It
                # terminates at the next predicate, just like a bracketed set.
                kind = "neg"
            if kind == "exclude" and i:
                if not middle or any(m.lastgroup in ("all", "any", "close") for m in operators[j+1:]):
                    kind = "whole" if _SUBJECT.search(gap[:match.start()]) else "post"
                elif _BREAK.search(gap[:match.start()]) or match[0].lower() == "except":
                    tokens.append("break")
            tokens.append(kind)
        if not i:
            # Roles and headings before a predicate are not operands.
            tokens = [k for k in tokens if k not in ("all", "any")]
            if quantifier and tokens and tokens[-1] == "neg" and quantifier.start() > 0:
                tokens[-1] = "exclude"
        if middle and not any(k in ("all", "any", "break") for k in tokens):
            if quantifier and re.fullmatch(r"\s*[、,，]\s*", gap):
                tokens.append(quantifier.lastgroup)
            elif "exclude" in tokens or "neg" in tokens:
                tokens.insert(0, "all")
            else:
                raise ValueError
        yield from tokens
        if i < len(tests):
            yield i
        end = b-start
    if paired:
        yield "close"


def _phrase(items):
    """Resolve exclusions within one pair of brackets, never across a sibling.

    A completed subject ('...的记录') and a row-removal verb each govern a
    predicate. An explicit exception separates two predicates. Ordinary
    conjunction and disjunction still have no implicit relative precedence.
    """
    parts = [[]]
    for token in items:
        if token == "break":
            parts.append([])
        elif token == "exclude" and parts[-1] and parts[-1][-1] == "all":
            parts[-1].pop()
            parts.append([token])
        else:
            parts[-1].append(token)
    result = []
    for part in parts:
        if not part:
            raise ValueError
        if result:
            result.append("and")
        whole = part[-1] == "whole"
        if whole:
            part.pop()
        if part and part[0] == "exclude" and not (len(part) > 1 and isinstance(part[1], list)):
            whole = not whole
            part.pop(0)
        syntax = []
        start = 0
        for token in part:
            if token == "post":
                if not syntax or not (type(syntax[-1]) is int or syntax[-1] == "close"):
                    raise ValueError
                syntax.insert(start, "not")
                continue
            start = len(syntax)
            if isinstance(token, list):
                syntax.extend(["open", *token, "close"])
            else:
                syntax.append({"neg": "not", "exclude": "not", "all": "and", "any": "or"}.get(token, token))
        if whole:
            result.extend(["not", "open", *syntax, "close"])
        elif len(parts) > 1:
            result.extend(["open", *syntax, "close"])
        else:
            result.extend(syntax)
    return result


def _parse(tokens, atoms):
    """Group explicit subexpressions first. TSE parses every resulting path."""
    stack = [[]]
    for token in tokens:
        if token == "open":
            stack.append([])
        elif token == "close":
            if len(stack) == 1:
                raise ValueError
            group = _phrase(stack.pop())
            stack[-1].append(group)
        else:
            stack[-1].append(token)
    if len(stack) != 1:
        raise ValueError
    syntax = _phrase(stack[0])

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
