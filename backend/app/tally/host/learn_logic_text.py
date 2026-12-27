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
from .learn_sources import LIMIT, NEGATIVE, prose

COMPARISONS = {
    "ge": r">=|≥|大于或?等于|至少|不(?:低|小|少)于|at least|greater than or equal to",
    "le": r"<=|≤|小于或?等于|最多|不(?:高|大|多)于|不超过|at most|less than or equal to",
    "present": r"非空|不为空|不是空值?|is not null\b",
    "is_null": r"为空|缺值|是空值?|is null\b",
    "ne": r"!=|<>|≠|不等于|不是|不为|不属于|不在|排除|not equal to|not in\b|is not\b",
    "gt": r">|高于|大于|超过|greater than",
    "lt": r"<|低于|小于|少于|less than",
    "eq": r"==?|＝|等于|为|是|属于|equals?\b|is\b|in\b",
}
OP = re.compile(r"\s*(?:严格(?=[<>大高低小]))?(?:" + "|".join(f"(?P<{k}>{v})" for k, v in COMPARISONS.items()) + r")\s*", re.I)

_GLUE = re.compile(
    r"(?P<invalid>除非|否则|异或|当且仅当|\b(?:unless|xor|iff)\b)"
    r"|(?P<neg>并非|并不是|不满足|不符合|非(?!空)|!(?!=)|\bnot\b)"
    rf"|(?P<exclude>{NEGATIVE})"
    r"|(?P<any>或者?|以及其中之一|\bor\b|\|\||∨)"
    r"|(?P<all>同时|并且|且|以及|并|与|和|\band\b|&&|∧)"
    r"|(?P<open>[(（])|(?P<close>[)）])", re.I)
_QUANTIFIER = re.compile(r"(?P<any>任(?:意)?一|至少一|\bany of\b)|(?P<all>同时满足|全部满足|\ball of\b)", re.I)
_SUBJECT = re.compile(r"(?:的(?:记录|对象|行|项)|者|时|均|全部|一律)[\s，,]*$")
_BREAK = re.compile(r"但(?:是)?|\bbut\b", re.I)
_EXCEPTION = re.compile(r"除外\s*\.?\s*$")
ADMIT = r"纳入|计入|\binclude\w*\b"
_CARDINALITY = re.compile(r"(?:至少|任意?|恰好|至多)\s*(?:[两二三四五六七八九十]|[2-9]\d*)\s*(?:个|条|项)")


def quantified(text):
    return bool(_QUANTIFIER.search(text))


def _admission(text):
    return re.search(ADMIT, text, re.I) and not re.search(rf"{NEGATIVE}|{LIMIT}", text, re.I)


def continuation(before, after):
    """A separated predicate of a subject, or an exception to that subject."""
    return (_SUBJECT.search(before) and re.fullmatch(rf"\s*(?:{NEGATIVE})入?\s*", after, re.I)
            or _BREAK.match(after.lstrip()) and (
                _EXCEPTION.search(after) or re.search(NEGATIVE, before, re.I) and _admission(after)))


def before_connector(text, word, names):
    """A conjunction can also be a character in an unquoted identifier.

    Only cut there if a second operand starts at the other end.
    """
    for match in _GLUE.finditer(word):
        if not match.start() or match.lastgroup not in ("all", "any", "exclude"):
            continue
        rest = text[match.end():].lstrip()
        field = names.match(rest)
        if rest.startswith(("(", "（")) or field and OP.match(rest, field.end()):
            return word[:match.start()]
    return word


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
    head = prose(body[:tests[0].span[0]-start])
    tail = prose(body[tests[-1].span[1]-start:])
    leading = _QUANTIFIER.search(head)
    quantifier = leading or _QUANTIFIER.search(tail)
    if _CARDINALITY.search(head) or _CARDINALITY.search(tail):
        raise ValueError
    subject = _SUBJECT.search(tail.rstrip("."))
    # In a chain "lo <= field < hi" the two independently cited
    # inequalities share exactly the column name. They are one operand.
    chains = set()
    for i, (x, y) in enumerate(zip(tests, tests[1:])):
        if x.span[1] > y.span[0]:
            if x.field != y.field or body[y.span[0]-start:x.span[1]-start] != x.field:
                raise ValueError
            chains.add(i)
    # A predicate qualifying the subject of an exclusion is one operand.
    # A negation inside that subject stays local to its own term.
    paired = re.search(r"(?<!排)除(?:了)?\s*$", head) and re.match(r"\s*(?:之|以)?外", tail)
    if paired:
        yield "neg"
        yield "open"
    end = 0
    for i in range(len(tests)+1):
        a, b = tests[i].span if i < len(tests) else (start+len(body),)*2
        if i-1 in chains:
            yield "all"
            yield i
            yield "close"
            end = b-start
            continue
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
                    and not subject):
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
            if leading and head[:leading.start()].endswith("不"):
                tokens.insert(0, "govern")
            # A completed relative clause fixes the extent even when its
            # first conjunct is itself bracketed. Keep explicit NOT local.
            if tokens and tokens[0] == "exclude" and (subject or quantifier):
                tokens[0] = "govern"
            if tokens and tokens[0] == "neg" and (quantifier or subject and re.search("不满足|不符合", head)):
                tokens[0] = "govern"
        if middle and not any(k in ("all", "any", "break") for k in tokens):
            # An implicit connector comes after the completed left group
            # and before any brackets or negation belonging to the right.
            boundary = next((j for j, op in enumerate(tokens) if op != "close"), len(tokens))
            if quantifier and re.fullmatch(r"\s*[、,，]\s*", gap):
                tokens.append(quantifier.lastgroup)
            elif _BREAK.search(gap) and _EXCEPTION.search(tail):
                tokens.insert(boundary, "except")
            elif (contrast := _BREAK.search(gap)) and _admission(gap[contrast.end():] + tail):
                tokens.insert(boundary, "restore")
            elif "exclude" in tokens or "neg" in tokens:
                tokens.insert(boundary, "all")
            else:
                raise ValueError
        yield from tokens
        if i < len(tests):
            if i in chains:
                yield "open"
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
    if "restore" in items:
        # An independently admitted class overrides this exclusion only.
        # Keep both predicates grouped, including UNKNOWN on either side.
        boundary = items.index("restore")
        if items[0] not in ("govern", "exclude") or items.count("restore") != 1 or "break" in items:
            raise ValueError
        left = _phrase(items[:boundary])
        right = _phrase(items[boundary+1:])
        return ["open", *left, "close", "or", "open", *right, "close"]
    if "except" in items:
        boundary = items.index("except")
        if not boundary or items.count("except") != 1 or items[-1] not in ("post", "whole"):
            raise ValueError
        # An exception narrows its governing predicate. In an exclusion
        # it narrows what is removed, not what remains.
        negative = items[0] in ("govern", "exclude")
        left = _phrase(items[int(negative):boundary])
        right = _phrase(items[boundary+1:-1])
        scope = ["open", *left, "close", "and", "not", "open", *right, "close"]
        return ["not", "open", *scope, "close"] if negative else scope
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
        if part and (part[0] == "govern" or part[0] == "exclude" and not (
                len(part) > 1 and isinstance(part[1], list))):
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
