"""Join original, independently located predicates to changes of that predicate.

This projection owns no persistent state. Interview answers, edits inside a
compound expression and relation proofs remain with their respective ledgers.
"""
from __future__ import annotations

import re
from collections import defaultdict
from copy import copy
from dataclasses import replace

from .learn_claim_guard import family
from .learn_decision import affirmative, parse
from .learn_evidence import _CORRECTION, _REINSTATE, named
from .learn_review import INPUTS, anchors, conflict_pairs
from .learn_sources import CURRENT, _GOVERNING, prose, roles, root


def _subject(book, need, raw):
    """A name shared by physical relations cannot identify a change target."""
    owners = {k for k, t in book.tables.items() if need.field in t["columns"]}
    # Neither the column nor a code inside its operand names a relation.
    lo, hi = need.span
    visible = prose(raw)
    prefix = visible[:lo - need.start]
    names = named(prefix + " " + visible[hi - need.start:], book.tables)
    if names:
        owners &= names
    if len(owners) != 1:
        return
    owner, = owners
    # Only a whole catalog identifier before the operand can qualify it.
    # Never consume an alias embedded in prose, another role or a column.
    qualifier = None
    if names == owners:
        labels = {owner, book.tables[owner].get("table")}
        tokens = [m for m in re.finditer(r"\S+", prefix) if m[0] in labels]
        if len(tokens) == 1:
            token, = tokens
            if not (roles(token[0]) or book.fields(token[0])):
                qualifier = token.span()
    return (owner, need.slot, need.period), qualifier


def _action(book, row, need, qualifier):
    """Use the existing complete speech frame and original operand offsets."""
    from .learn_knowledge import ASIDE

    original = book.text[row.start:row.end]
    raw = _CORRECTION.sub("", original.strip())
    # The existing nonbinding frame must govern the entire proposition.
    # A quoted value or an adjacent clause cannot qualify this operand.
    reported = ASIDE.match(prose(raw))
    if reported:
        raw = raw[reported.end():].strip()
    # Currency is already attached to this statement. Keep its heading out
    # of the action frame: it neither reinstates nor supersedes a predicate.
    if row.currency == "current" and (label := _GOVERNING.match(raw) or re.match(CURRENT, raw, re.I)):
        raw = raw[label.end():].strip()
    pieces = parse(raw)
    if len(pieces) != 1:
        return
    piece, = pieces
    act = piece.act
    if act in ("withdraw", "reject"):
        body = piece.payload
    elif act == "statement" and (frame := _REINSTATE.match(raw)):
        body = raw[frame.end():].strip()
        act = "restore"
    else:
        body = raw
    if not body or piece.side and piece.side != root(need.slot):
        return
    # A negative speech act has a positive proposition as its object. Verify
    # that entire object, including any qualifiers outside the located atom.
    start = row.start + original.rindex(body)
    lo, hi = need.span
    if not start <= lo < hi <= start + len(body):
        return
    local = replace(need, span=(lo-start, hi-start))
    if qualifier:
        a, b = (row.start + pos - start for pos in qualifier)
        if 0 <= a < b <= local.span[0]:
            body = body[:a] + " " * (b-a) + body[b:]
    if affirmative(replace(piece, act="statement", body=body), [local]):
        return "reference" if reported else act


def _declarations(book, rows):
    """Inventory first. Do not use a proposal, physical data or a winning edit."""
    # The review extractor can memoize source roles. Keep this pre-resolution
    # scan private so final consumers never inherit provisional role evidence.
    indexed = defaultdict(list)
    for n in anchors(copy(book), links=()):
        if n.kind in ("test", "input", "structure", "connective"):
            indexed[n.start, n.end].append(n)
    for i, row in enumerate(rows):
        if row.kind != "rule" or book.text[row.end:row.end+1] in ("?", "？"):
            continue
        terms = indexed.get((row.start, row.end), ())
        if len(terms) != 1:
            continue
        n, = terms
        if (n.kind != "test" or not n.span or not n.logic or n.choice or n.background
                or n.disjunct or root(n.slot) not in INPUTS):
            continue
        raw = book.text[row.start:row.end]
        subject = _subject(book, n, raw)
        if not subject:
            continue
        key, qualifier = subject
        if act := _action(book, row, n, qualifier):
            yield key, i, act, n


def resolve(book):
    rows = book._statements.copy()
    groups = defaultdict(dict)
    for key, index, act, need in _declarations(book, rows):
        if act == "reference":
            rows[index] = replace(rows[index], kind="reference")
        else:
            groups[key][index] = act, need
    boundary = book.text.find("\n业务方补充或纠正（最新）：")

    def spans(indices):
        return tuple((rows[i].start, rows[i].end) for i in sorted(indices))

    def dispute(indices, *, ambiguous=False):
        for i in indices:
            other = spans(indices - {i})
            rows[i] = replace(rows[i], kind="unresolved" if ambiguous else rows[i].kind,
                              conflicts=rows[i].conflicts + other,
                              opposition=rows[i].opposition + other)

    for group in groups.values():
        # An appended answer may withdraw a vote between two original
        # assertions. It cannot erase the dispute itself. Knowledge owns
        # the scoped receipt for that choice, including withdrawal/replay.
        if boundary >= 0:
            original = {i: pair for i, pair in group.items() if rows[i].start < boundary}
            if next(conflict_pairs(n for act, n in original.values() if act == "statement"), None):
                group = original
        # Role, column, table and applicability match. Preserve independent
        # endpoints of a range and distinct claims at the same position.
        changes, claims, negatives, renewed = (defaultdict(set) for _ in range(4))
        for i, (act, need) in group.items():
            atom = need.op, need.value, frozenset(need.alternatives)
            if act in ("withdraw", "reject"):
                negatives[atom].add(i)
                rows[i] = replace(rows[i], kind="history", currency="retired")
            elif act == "change":
                changes[atom].add(i)
            elif act == "restore":
                renewed[atom].add(i)
            else:
                claims[atom].add(i)

        for atom, notices in negatives.items():
            # An amendment can itself be withdrawn. Preserve its effect on
            # the former rule: annulment alone cannot restore that rule.
            targets = claims.pop(atom, set()) | changes.get(atom, set())
            opposition = spans(notices)
            for i in targets:
                rows[i] = rows[i].retired_by(*opposition)
            for i in renewed.get(atom, ()):
                # A fresh assertion overcomes earlier objections only. Keep
                # them visible, but only subsequent notices retire this span.
                later = [s for s in opposition if s[0] >= rows[i].end]
                if later:
                    rows[i] = rows[i].retired_by(*later)
                rows[i] = replace(rows[i], opposition=opposition)

        for axis in dict.fromkeys(family(atom[0]) for atom in changes):
            revised = [atom for atom in changes if family(atom[0]) == axis]
            edits = set().union(*(changes[k] for k in revised))
            targets = [atom for atom in claims if family(atom[0]) == axis]
            if len(targets) > 1 or len(revised) > 1:
                affected = edits.union(*(claims[k] for k in targets))
                dispute({i for i in affected if rows[i].kind == "rule"}, ambiguous=True)
            elif targets:
                for i in claims[targets[0]]:
                    rows[i] = rows[i].retired_by(*spans(edits))

        # Both current declarations are citable for a comparison. Review
        # requires settlement of the conflict before choosing either one.
        live = {n.start: i for i, (_, n) in group.items() if rows[i].kind == "rule" and not rows[i].conflicts}
        for left, right in conflict_pairs(group[i][1] for i in live.values()):
            dispute({live[left.start], live[right.start]})
    return rows
