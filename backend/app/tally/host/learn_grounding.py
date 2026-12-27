"""Bind proposed claims to the original material and the validated TSM wire.

The reference is a locator. Review still audits independent obligations,
supersession and the complete three-valued expression on every submission.
"""
from __future__ import annotations

import re
from collections import Counter
from functools import cache

from ..contracts import Refusal
from . import agent
from .learn_review import COUNT, _AXIS, _compare, _domain, anchors, atom_key, terms
from .learn_sources import OBSERVED, Sources, prose, ref, root


def _locate(text, claim):
    quote = claim["quote"]
    if not quote.strip():
        raise agent.Repair("主张须逐字引用连续的原文。")
    start = claim.get("start")
    if start is None:
        start = text.find(quote)
        if start >= 0 and text.find(quote, start + 1) >= 0:
            raise agent.Repair("主张引文有多处原件位置，请扩充上下文或给出零基码点 start。")
    if type(start) is not int or start < 0 or not text.startswith(quote, start):
        raise agent.Repair("主张引文与原件位置不一致，请核对完整连续原文及 start。")
    return ref(text, start, start + len(quote))


def _variants(claim, count):
    variant = claim.get("variant")
    if variant is None:
        return range(1, count + 1)
    if type(variant) is not int or not 1 <= variant <= count:
        raise agent.Repair("主张的候选号超出本次提议范围。")
    return (variant,)


def _eligible(book, status):
    if status["active"]:
        return True
    # A question can evidence options, including the original of a later
    # selected option. Only the decision ledger can establish a selection.
    # An observation framed as a question remains an observation.
    return status["kind"] == "unresolved" and not any(
        re.search(OBSERVED, prose(book.read(pointer)), re.I) for pointer in status["basis"])


def _candidate_source(book, need):
    # A verbatim quote may span a measure, a question and other clauses.
    # Re-enter the source index at this operand, preserving its own context.
    return not need.background and _eligible(book, book.authority(*(need.span or (need.start, need.end))))


def _supported(book, matches):
    # A single quote pointing at indistinguishable occurrences of different
    # force needs a more precise citation. Other operands have no vote.
    return matches and all(_candidate_source(book, n) for n in matches)


def _values(values):
    # bool and int compare equal in Python. They are distinct TSM literals.
    return Counter((type(value), value) for value in values)


def _on_side(need, role, rule):
    source = root(need.slot)
    return source == role or source in ("condition", "goal") and role == "left" and not rule.get("right")


def _members(book, prop, field, op, values):
    """Pair each literal with its column and effective operator after NOT."""
    spec = _domain(field, book, prop)
    if spec is None:
        raise agent.Repair("该列不在本次事实表内。")
    family = {"eq": "in", "ne": "not_in"}.get(op, op)
    return {(field, family, spec.read(v, literal=True)) for v in values} or {(field, family, None)}


def _routes(book, prop, logic, groups):
    """Prove a clause on its own atoms, then join occurrences to DNF rows.

    Source and candidate branch order can differ. Intersecting members
    permits set/disjunction rewrites only after a whole three-valued proof.
    Independent clauses remain the responsibility of Review.check.
    """
    try:
        atoms = [_members(book, prop, *atom) for atom in logic.atoms]
    except (Refusal, agent.Repair):
        return {}
    allowed = set().union(*atoms)
    projected, rows = [], []
    for group in groups:
        selected, members = [], set()
        for test in group:
            keys = _members(book, prop, **test)
            if keys <= allowed:
                selected.append(test)
                members.update(keys)
        projected.append(selected)
        rows.append(members)
    if not all(projected) or _compare(logic.groups(), projected, book, prop) != "equal":
        return {}
    supported = {}
    for row, members in enumerate(rows, 1):
        for branch in logic.branches:
            if all(atoms[index] & members for index in branch):
                for index in branch:
                    supported[row, index] = atoms[index] & members
    return supported


def _condition(book, prop, variant, claim, needs, routes):
    rule = prop["variants"][variant-1]
    role, _, field = claim["slot"].partition(".")
    op = claim.get("op")
    values = claim.get("values")
    if (not field or claim.get("field", field) != field or (op is None) != (values is None)
            or op is None and claim["kind"] == "condition"):
        raise agent.Repair("请核对条件位置、运算 op 与完整原值 values。")
    groups = dict(terms(rule)).get(role, [])
    branch = claim.get("branch")
    if branch is not None and (type(branch) is not int or not 1 <= branch <= len(groups)):
        raise agent.Repair("条件分支超出该候选的规范化分支范围。")
    lo, hi, _ = claim["ref"]
    sources = [n for n in needs if n.kind == "test" and n.logic and n.field == field
               and _on_side(n, role, rule) and lo <= n.span[0] and n.span[1] <= hi]
    found = set()
    for row, group in enumerate(groups, 1):
        if branch is not None and row != branch:
            continue
        for index, test in enumerate(group):
            if test["field"] != field or op is not None and (
                    op != test["op"] or _values(values) != _values(test["values"])):
                continue
            wanted = _members(book, prop, **test)
            matches, supported = [], set()
            for n in sources:
                members = routes(variant, role, n.logic).get((row, n.index))
                if members and members & wanted:
                    matches.append(n)
                    supported.update(members)
            if wanted <= supported and _supported(book, matches):
                found.add((role, row, index))
    if not found:
        raise agent.Repair(f'{claim["slot"]} 的引文未证实该位置、分支、运算和完整原值。')
    if op is None and len({atom_key(groups[row-1][index]) for _, row, index in found}) > 1:
        raise agent.Repair("例外指向多个不同条件，请逐项核对原文位置或给出对应运算与完整原值。")
    return found


def _projection(book, prop, rule, claim, needs):
    slot = claim["slot"]
    lo, hi, _ = claim["ref"]
    if any(key in claim for key in ("op", "values", "branch")):
        raise agent.Repair("聚合和分组引用不应附带条件分支或原子运算。")
    matches = []
    for n in needs:
        if n.end <= lo or hi <= n.start:
            continue
        if n.span and not (lo <= n.span[0] and n.span[1] <= hi):
            continue
        visible = prose(n.text(book))[max(lo-n.start, 0):hi-n.start]
        if claim["kind"] == "axis":
            if (n.kind == "axis" and n.slot == slot and n.value in prop["axes"]
                    and claim.get("field", n.value) == n.value and n.value in book.fields(visible)
                    and _AXIS.search(visible)):
                matches.append(n)
        elif (n.kind == "input" and slot in ("left", "right") and _on_side(n, slot, rule)
              and (term := rule.get(slot)) and term["op"] == n.op
              and claim.get("field", term.get("field")) == term.get("field")):
            # A sum has an exact operand span in an independently parsed
            # operation. The locator must contain that occurrence. Counts
            # have no column operand, so still require the operation itself.
            if n.op == "sum" and n.span and book.text[slice(*n.span)] == n.value == term["field"]:
                matches.append(n)
            elif n.op == "count" and re.search(COUNT, visible, re.I):
                matches.append(n)
    if not _supported(book, matches):
        raise agent.Repair(f"{slot} 的引文未证实该输入的聚合或分组列。")


def locate(book, claims):
    """Seal all positions before interpreting any of the proposed roles."""
    return [{**{key: value for key, value in claim.items() if key != "quote"},
             "ref": _locate(book.text, claim)} for claim in claims]


def bind(book: Sources, prop: dict, claims: list[dict]) -> list[dict]:
    return check(book, prop, locate(book, claims), tuple(anchors(book)))


def check(book, prop, located, occurrences, review=None):
    """Return sealed, quote-free claims without changing the proposal or notes."""
    rules = prop["variants"]

    @cache
    def routes(variant, role, logic):
        return _routes(book, prop, logic, dict(terms(rules[variant-1]))[role])

    @cache
    def supporting(i):
        return [n for n in (review.needs if review else occurrences)
                if n.kind in ("test", "input", "axis")
                and (not review or review.supports_rule(n, rules[i-1]))]

    missing = {(i, role, row, index) for i, rule in enumerate(rules, 1)
               for role, groups in terms(rule) for row, group in enumerate(groups, 1)
               for index in range(len(group))}
    bound = []
    for claim in located:
        bound.append(claim)
        variants = _variants(claim, len(rules))
        kind = claim["kind"]
        if kind in ("source", "identity", "requirement"):
            # Source, identity and obligation checks consume these same refs.
            continue
        if claim.get("table", prop["fact"]["table"]) != prop["fact"]["table"]:
            raise agent.Repair("主张没有指向本次事实表。")
        for i in variants:
            if kind in ("condition", "exception"):
                for occurrence in _condition(book, prop, i, claim, supporting(i), routes):
                    missing.discard((i, *occurrence))
            elif kind in ("measure", "axis"):
                _projection(book, prop, rules[i-1], claim, supporting(i))
            else:
                raise agent.Repair("主张类型无效。")
    if missing:
        i, role, row, index = min(missing)
        field = dict(terms(rules[i-1]))[role][row-1][index]["field"]
        raise agent.Repair(f"候选 {i} 的 {role}.{field} 第 {row} 分支缺少完整的条件引用。")
    return bound


def _quote_location(book, quote, hints, variant):
    """Locate the entire variant quote, never just its supporting operand."""
    start = book.text.find(quote)
    if not quote or start < 0:
        raise agent.Repair(f"候选 {variant} 须逐字引用连续原文，保留原有空白。")
    repeated = book.text.find(quote, start + 1) >= 0
    selected = None
    while start >= 0:
        end = start + len(quote)
        # A precise operand may be inside the quote, or its citation may
        # include more context. A partial overlap proves neither location.
        if not repeated or any(start <= a < b <= end or a <= start < end <= b for a, b in hints):
            status = book.authority(start, end)
            valid = _eligible(book, status)
            if status["kind"] == "unknown":
                # A measure and an open question can share one sentence.
                # Neither can confer rule authority on an inactive neighbor.
                valid = bool(status["basis"]) and all(
                    _eligible(book, book.authority(*p[:2])) for p in status["basis"])
            if valid:
                if selected is not None:
                    raise agent.Repair(f"候选 {variant} 有多处合格引文，请用原文上下文或主张 start 消歧。")
                selected = [start, end]
        start = book.text.find(quote, start + 1)
    if selected is None:
        if repeated:
            raise agent.Repair(f"候选 {variant} 引文重复，未找到合格的对应位置，请核对主张 start 和上下文。")
        raise agent.Repair(f"候选 {variant} 未定位合格的原文区间，请核对引文自身效力和主张位置。")
    return selected


def align(book: Sources, answer: dict, bound: list[dict]) -> None:
    """Resolve all candidate positions atomically after bind, before Review."""
    rules = answer["proposal"]["variants"]
    hints = [[] for _ in rules]
    for claim in bound:
        pointer = claim["ref"]
        if not book.read(pointer) or claim.get("start", pointer[0]) != pointer[0]:
            raise agent.Repair("主张引文与原件区间已不一致，请重新核对。")
        for i in _variants(claim, len(rules)):
            hints[i-1].append(pointer[:2])
    answer["locations"] = [_quote_location(book, rule["quote"], hints[i], i+1)
                           for i, rule in enumerate(rules)]
