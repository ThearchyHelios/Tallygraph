"""Host-side joins between candidate obligations and narrowly scoped evidence.

Identifiers refer only to this authorised catalog. A physical match *eliminates*
incompatible bindings; it cannot attest a business role or name a policy.
"""
from __future__ import annotations

import re
from copy import deepcopy

from ..contracts import digest
from ..tsm.knowledge import Proposal
from .learn_sources import mentions, roles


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


def source_roles(book, usable):
    """Locate role mentions once for both pre-trial searches and validation."""
    actual, controls, references = set(), set(), []
    for part in book.parts:
        if not usable(part) or _DISCLAIMER.search(part.body):
            continue
        for clause in re.split("[，,]", part.body):
            tables = named(clause, book.tables)
            if len(tables) != 1:
                continue
            if ("roster" in roles(clause) or "独立" in clause) and not _FACT_ROLE.search(clause):
                controls.update(tables)
            elif _FACT_ROLE.search(clause) and "roster" not in roles(clause):
                actual.update(tables)
            else:
                continue
            references.append(book.reference(part))
    return actual, controls, references


def control_hypotheses(book, fact, usable):
    """Hypotheses only, bounded by the existing same-snapshot correspondence tool."""
    actual, controls, _ = source_roles(book, usable)
    source = book.tables[fact["table"]]
    if actual and actual != {fact["table"]}:
        return
    columns = [fact["day"], *fact["keys"]]
    for name, table in book.tables.items():
        if (name == fact["table"] or not table.get("snapshot_id") or controls and name not in controls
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


def source_binding(book, proposal, usable):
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
    actual, controls, references = source_roles(book, usable)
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
    for x, y in zip(fk, rk):
        if x != y and (x in catalog[b]["columns"] or y in catalog[a]["columns"]):
            if frozenset((x, y)) not in mappings or (x in rk and y in fk):
                return "两表存在相同候选列，当前键序、日期或角色配对缺少独立对应依据。", {}
    return None, dict(pair=identity(proposal), sources={k: digest(catalog[k]) for k in (a, b)},
                      references=references, projection=sorted(cols))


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
    for i, move in enumerate(requested):
        if move and negated.search(claim[:move.start()]):
            return False
        end = requested[i+1].start() if i+1 < len(requested) else None
        clause = claim[move.end() if move else 0:end]
        observed = {k for k in keys if mentions(clause, k)}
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
