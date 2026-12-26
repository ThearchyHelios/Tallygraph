"""Host-side joins between candidate obligations and narrowly scoped evidence.

Identifiers refer only to this authorised catalog. A physical match *eliminates*
incompatible bindings; it cannot attest a business role or name a policy.
"""
from __future__ import annotations

import re
from copy import deepcopy

from ..contracts import digest
from ..tsm.knowledge import Proposal
from .learn_authority_coverage import check_coverage as check_coverage, coverage_basis as coverage_basis
from .learn_sources import NON_RULE, OPTIONAL, clauses, mentions, prose, ref, roles


def relation_key(table):
    return table.get("source_id"), table["table"]


def named(text, tables):
    return {tag for tag, meta in tables.items()
            if any(mentions(text, name) for name in (tag, meta.get("table"), meta.get("name")) if name)}


def identity(proposal):
    return {k: deepcopy(proposal.get(k)) for k in ("fact", "roster")}


_FACT_ROLE = re.compile(r"实际|事实|实收|实报|实到|实测|返回|已收")
_CONTROL_ROLE = re.compile(r"独立|事前|预先|预定|应报|应有|应到")
_REGISTER = re.compile(r"登记|名单|清单|名册|注册|应报|计划|台账|底册|清册")
_DISCLAIMER = re.compile(r"未提供|无独立|暂无|缺少|不再|并非|不是|不独立|非独立|不可|无法|不得|待确认")


def _declarations(book, usable):
    """Resolve active, individually named source spans independently of the model.

    A table identifier inside a predicate value or a bare catalog listing does
    not identify a source. Pair constraints below still have to prove direction.
    """
    for part in book.parts:
        if not usable(part):
            continue
        for section in clauses(part.body):
            text = prose(section.group())
            if _DISCLAIMER.search(text) or re.search(NON_RULE, text, re.I):
                continue
            names = named(text, book.tables)
            if len(names) != 1:
                continue
            name, = names
            metadata = book.tables[name]
            rest = text
            for identifier in (name, metadata.get("table"), metadata.get("name")):
                if identifier and mentions(rest, identifier):
                    rest = rest.replace(identifier, " ")
            if not any(c.isalpha() for c in rest):
                continue
            pointer = ref(book.text, part.start + section.start(), part.start + section.end())
            yield name, rest, pointer


def source_roles(book, usable):
    """Locate role mentions once for both pre-trial searches and validation."""
    actual, controls, references = set(), set(), []
    cited = {}
    for table, clause, pointer in _declarations(book, usable):
        cited.setdefault(table, []).append(pointer)
        if ("roster" in roles(clause) or "独立" in clause) and not _FACT_ROLE.search(clause):
            controls.add(table)
        elif _FACT_ROLE.search(clause) and "roster" not in roles(clause):
            actual.add(table)
        else:
            continue
        references.append(pointer)
    return actual, controls, references, cited


def control_hypotheses(book, fact, usable):
    """Hypotheses only, bounded by the existing same-snapshot correspondence tool."""
    actual, controls, _, cited = source_roles(book, usable)
    source = book.tables[fact["table"]]
    if actual and actual != {fact["table"]}:
        return
    columns = [fact["day"], *fact["keys"]]
    for name, table in book.tables.items():
        if (name == fact["table"] or not table.get("snapshot_id") or controls and name not in controls
                or len(cited) >= 2 and name not in cited
                or any(table.get(k) != source.get(k) for k in ("source_id", "snapshot_id"))
                or not all(table["columns"].get(col) == source["columns"][col] for col in columns)):
            continue
        for part in book.parts:
            text = part.body
            if (usable(part) and not _DISCLAIMER.search(text) and _CONTROL_ROLE.search(text)
                    and _REGISTER.search(text)
                    and (name in named(text, book.tables) or _FACT_ROLE.search(text))):
                yield name, part
                break


def _supplement(book, usable, proposal, fixed, exclusions):
    """Permit a proposed extension only for a refuted, physically identical prefix.

    The source of the new key must separately allow it. It has no observation
    of its own until the ordinary two-sided trial runs on this exact new pair.
    """
    pair = identity(proposal)
    extra = set(pair["fact"]["keys"]) - fixed
    if not extra or pair["roster"]["keys"] != pair["fact"]["keys"]:
        return
    evidence = [p for p in book.parts if usable(p) and OPTIONAL.match(p.body) and "identity" in p.roles
                and not p.limit and set(p.fields) == extra and not _DISCLAIMER.search(p.body)]
    if len(evidence) != 1:
        return
    for item in reversed(exclusions):
        before = item.get("pair")
        if item.get("kind") != "counterexample" or not item.get("current") or not before:
            continue
        if all(before[k] and set(before[k]["keys"]) == fixed
               and before[k] == {**pair[k], "keys": pair[k]["keys"][:len(fixed)]}
               for k in pair):
            return {"failed": item["effect"], "vector": item["ref"], "option": book.reference(evidence[0])}


def _label_map(book, usable, a, b, fk, rk):
    """Join two declarations on their actual ordered role labels, never on observed values."""
    declarations, assignments = [], []
    for part in book.parts:
        if not usable(part) or _DISCLAIMER.search(part.body):
            continue
        tables = named(part.body, book.tables)
        for section in clauses(part.body):
            text = prose(section.group())
            fields = list(book.fields(text))
            if (not tables or tables == {a}) and set(fields) == set(fk) and "identity" in roles(text):
                declarations.append((text, part))
            if tables != {b} or set(fields) != set(rk):
                continue
            # Require an explicit one-to-one role assignment rather than
            # assigning columns by physical order in the schema.
            for operator in ("对应", " maps to ", " → ", " -> "):
                left, link, right = text.partition(operator)
                if not link or list(book.fields(left)) != fields or book.fields(right):
                    continue
                labels = [label.strip() for label in re.split(r"、|及|和|\band\b", right)]
                if len(labels) == len(set(labels)) == len(fields) and all(labels):
                    assignments.append((dict(zip(fields, labels)), part))
    if len(assignments) != 1:
        return []
    labels, assignment = assignments[0]
    matches = []
    for text, part in declarations:
        positions = [(m.group(), text[:m.start()].rstrip()) for m in book.names.finditer(text)]
        if len(positions) != len(fk):
            continue
        related = {field: {name for name, label in labels.items() if prefix.endswith(label)}
                   for field, prefix in positions}
        if all(related.get(x) == {y} for x, y in zip(fk, rk)):
            matches.append(part)
    return [book.reference(p) for p in (*matches, assignment)] if len(matches) == 1 else []


def source_binding(book, proposal, usable, *, needs=(), exclusions=()):
    """Check the direction and order of the entire pair before using *its* evidence.

    Enumerate only visible table pairs, not arbitrary column permutations. A competing
    assignment remains possible until the document or the required projection excludes it.
    """
    catalog = book.tables
    fact, control = proposal["fact"], proposal.get("roster")
    if not control:
        return None, {}
    a, b = fact["table"], control["table"]
    fk, rk = [fact["day"], *fact["keys"]], [control["day"], *control["keys"]]
    if relation_key(catalog[a]) == relation_key(catalog[b]):
        return "事实与清单指向同一来源，无法独立核对。", {}
    if len(fk) != len(rk) or len(set(fk)) != len(fk) or len(set(rk)) != len(rk):
        return "双方日期与身份位置未一一对应。", {}
    cols = set(fk) | set(proposal.get("axes", {}))
    for variant in Proposal.model_validate(proposal).variants:
        cols |= variant.columns()
    eligible = {(x, y) for x, tx in catalog.items() for y, ty in catalog.items()
                if relation_key(tx) != relation_key(ty)
                and cols <= tx["columns"].keys() and set(rk) <= ty["columns"].keys()}
    actual, controls, references, cited = source_roles(book, usable)
    # Presence in an authorised catalog alone cannot compete with two
    # separately located source declarations. Neither the ordering of those
    # declarations nor a same-type column selects the fact side.
    if len(cited) >= 2:
        eligible = {(x, y) for x, y in eligible if x in cited and y in cited}
        for name in (a, b):
            references.extend(p for p in cited.get(name, ()) if p not in references)
    mappings, declarations = set(), set()
    for part in book.parts:
        if not usable(part):
            continue
        for clause in re.split("[，,]", part.body):
            tables = named(clause, catalog)
            fields = book.fields(clause)
            if len(fields) == 2 and len(tables) != 1 and "identity" in roles(clause):
                mappings.add(frozenset(fields))
            if tables and fields:
                declarations.update((t, f) for t in tables for f in fields)
    for role, used in enumerate((cols, set(rk))):
        for field in used:
            declared = {table for table, name in declarations if name == field}
            if declared and field not in set(fk) & set(rk):
                eligible = {pair for pair in eligible if pair[role] in declared}
    if actual:
        eligible = {pair for pair in eligible if pair[0] in actual}
    if controls:
        eligible = {pair for pair in eligible if pair[1] in controls}
    if eligible != {(a, b)} or len(controls) > 1:
        return "原件与目录未能唯一支持当前事实和独立清单的方向。请核对来源角色与字段对应。", {}
    # A bijection on *some* columns is not a declaration of the grain.
    # Do not accept a simultaneous switch or extension of both sides' keys
    # when the source already identifies the grain. Track those dependencies
    # independently from equality of the observed two-sided projection.
    requirements = [n for n in needs if n.kind in ("key", "day") and not (n.background or n.choice)]
    supplement = None
    for index, link in enumerate((fact, control)):
        here = [n for n in requirements if (n.slot == "roster") == bool(index)]
        keys = {n.value for n in here if n.kind == "key"} - {link["day"]}
        dates = {n.value for n in here if n.kind == "day"}
        if keys and keys != set(link["keys"]):
            supplement = _supplement(book, usable, proposal, keys, exclusions)
        if (keys and keys != set(link["keys"]) and not supplement) or (dates and dates != {link["day"]}):
            return "当前日期或联合身份与原件声明的粒度不一致，不能以两侧同时改键证明对应。", {}
        for n in here:
            where = n.cite(book)
            if where not in references:
                references.append(where)
    links = _label_map(book, usable, a, b, fk, rk) if fk != rk else []
    references.extend(p for p in links if p not in references)
    for x, y in zip(fk, rk):
        if x == y or links:
            continue
        if x in rk or y in fk or frozenset((x, y)) not in mappings:
            return "当前键序、日期或角色配对缺少独立对应依据，须核对异名列间的关系。", {}
    return None, dict(pair=identity(proposal), sources={k: digest(catalog[k]) for k in (a, b)},
                      references=references, projection=sorted(cols), supplement=supplement)


_DATE = re.compile(r"(?<!\d)\d{4}-\d\d-\d\d(?!\d)")
_IDENTIFIER = re.compile(r"[A-Za-z0-9_]+(?:[-./][A-Za-z0-9_]+)*|[「“‘\x22]\s*([^」”’\x22]+)[」”’\x22]")


def literals(text):
    return {hit[1] or hit[0] for hit in _IDENTIFIER.finditer(_DATE.sub(" ", text))}


def matches_notice(claim, notice, observations, moves, ordinal, negated):
    """Bind specified keys (including their action and local day), not merely the notice as a whole.

    A reference without any key can apply to one complete amendment, never a sample of
    its moves. A reference with a key must select a unique witnessed operation.
    """
    operations = [(tuple(r["key"]), r["present"]) for r in observations]
    keys = {k for key, _ in operations for k in key[1:]}
    dates = {key[0] for key, _ in operations}
    requested = list(moves.finditer(claim))
    if not set(_DATE.findall(claim)) <= dates or not literals(claim) <= keys | literals(notice):
        return False
    positions = [m[0] for m in ordinal.finditer(claim)]
    if positions and positions != [m[0] for m in ordinal.finditer(notice)]:
        return False
    if not requested:
        # No direction named: the claim must cover the whole amendment or
        # name an unambiguous member. Without a day ambiguous matches stay open.
        if not (literals(claim) or any(mentions(claim, k) for k in keys)):
            return True
        requested = [None]
    # A key can also precede its verb. Never let a leading object be
    # discarded or interpreted as the target of an unrelated operation.
    prefix = claim[:requested[0].start()] if requested[0] else ""
    leading = {k for k in keys if mentions(prefix, k)}
    if leading and len(requested) != 1:
        return False
    for i, move in enumerate(requested):
        if move and negated.search(claim[:move.start()]):
            return False
        end = requested[i+1].start() if i+1 < len(requested) else None
        clause = claim[move.end() if move else 0:end]
        observed = leading | {k for k in keys if mentions(clause, k)}
        tokens = literals(clause)
        if tokens - observed:
            return False
        specific = set(_DATE.findall(clause))
        if not specific and len(set(_DATE.findall(claim))) == 1:
            specific = set(_DATE.findall(claim))
        eligible = [key for key, present in operations if (not move or bool(move["add"]) == present)
                    and (not specific or specific == {key[0]}) and observed <= set(key[1:])]
        if not eligible or (observed and len(eligible) != 1):
            return False
    return True
