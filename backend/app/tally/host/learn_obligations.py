"""Cross-check located source claims against independent, current premises.

No claim nominates a source of authority. These references explain what must
be checked. Only the existing scoped trial can produce member evidence.
"""
from __future__ import annotations

from . import agent, learn_evidence as evidence
from .learn_authority_coverage import requirements
from .learn_sources import prose


def _usable(section):
    from .learn_knowledge import NONBINDING

    return not NONBINDING.search(prose(section.body))


def _locate(book, prop, needs, usable=_usable):
    from .learn_review import anchors

    return evidence._Endpoints(book, prop, usable, anchors(book, links=[]) if needs is None else needs)


def _premises(book, prop, located=None):
    """Enumerate inspectable operands even if the full pair cannot yet be used."""
    located = located or _locate(book, prop, None)
    fact, roster = prop["fact"], prop.get("roster")
    for table, role, pointer in located.declarations:
        slot = "roster" if role in ("independence", "obligation") else role
        if slot in ("fact", "roster") and prop.get(slot) and table == prop[slot]["table"]:
            yield dict(kind="source", slot=slot, table=table, ref=pointer)

    fk = [fact["day"], *fact["keys"]]
    for x, y, section in located.pairs:
        if x in prop.get("axes", {}) and x not in fk:
            yield dict(kind="requirement", slot="axes." + x, table=fact["table"], field=x, peer=y,
                       check="same", ref=book.reference(section))
    for index, link in enumerate((fact, roster)):
        if not link:
            continue
        name = link["table"]
        operands = {(n.value, n.start, n.end): n.cite(book) for n in located.sides[name]
                    if n.value in (link["day"], *link["keys"])}
        for pair in located.pairs:
            field, section = pair[index], pair[2]
            if pair[0] in fk and field in section.fields:
                operands[field, section.start, section.end] = book.reference(section)
        for (field, _, _), pointer in operands.items():
            yield dict(kind="identity", slot="time" if field == link["day"] else "identity",
                       table=name, field=field, ref=pointer)

    if roster:
        for item in requirements(book, prop):
            yield dict(kind="requirement", slot="roster", table=roster["table"], ref=item["ref"],
                       check=item["kind"])
    for item in book.domain_checks():
        if len(item["tables"]) == 1:
            owners = item["tables"]
        else:
            owners = [t for t, meta in book.tables.items() if item["field"] in meta["columns"]]
        for slot in ("fact", "roster"):
            if prop.get(slot) and owners == [prop[slot]["table"]]:
                yield dict(kind="requirement", slot=slot, field=item["field"], table=owners[0],
                           ref=item["ref"], check=item["kind"])


def _supports(book, claim, item):
    kind, slot = claim["kind"], claim["slot"]
    if kind != "requirement" and kind != item["kind"]:
        return False
    if slot != item["slot"] and not (kind == "requirement" and slot == "goal"):
        return False
    if any(key in claim and claim[key] != item.get(key) for key in ("table", "field")):
        return False
    lo, hi, _ = claim["ref"]
    a, b, _ = item["ref"]
    if hi <= a or lo >= b:
        return False
    # A single located quotation can span several declarations with
    # different uses. Only this operand's own authority can support it.
    force = book.authority(a, b)
    if not (force["active"] or kind == "requirement" and force["kind"] == "domain"):
        return False
    if item["kind"] == "source":
        return evidence._role_excerpt(book, item, lo, hi)
    if item["kind"] == "identity":
        return evidence._field_excerpt(book, item, lo, hi)
    return lo <= a and hi >= b


def verify(book, prop, claims, *, needs=None, usable=None, exclusions=(), relation=None) -> list[dict]:
    """Check citations and the full proposal against one Host-selected index.

    A supplied empty relation receives the ordinary binding only on success.
    Pending support retains exactly the same meaning as in source_binding.
    """
    from .learn_review import matches

    if usable is None:
        usable = _usable
    located = _locate(book, prop, needs, usable)
    items = list(_premises(book, prop, located))
    for claim in claims:
        if claim["kind"] not in ("source", "identity", "requirement"):
            if claim.get("table", prop["fact"]["table"]) != prop["fact"]["table"]:
                raise agent.Repair("计算条件或度量列指向了其他来源。")
            continue
        pointer = claim["ref"]
        if (not book.read(pointer) or any(k in claim for k in ("branch", "op", "values"))
                or not any(_supports(book, claim, item) for item in items)):
            raise agent.Repair(f"引文区间 {pointer[:2]} 未能证实 {claim['slot']} 的来源、用途或身份对应。")

    for need in located.needs:
        if need.kind != "axis":
            continue
        owner = evidence._owner(book, need.start, need.end)
        names = evidence.named(prose(need.text(book)), book.tables)
        if (owner and owner not in located.sides) or (names and not names & located.sides.keys()):
            continue
        if not matches(need, prop, prop["variants"][0], book, {}):
            raise agent.Repair(f"原件区间 {need.cite(book)[:2]} 的独立分组列未在候选中保留。")
    if prop.get("roster"):
        gap, checked = evidence._relation(book, prop, usable, located, exclusions)
        if gap:
            raise agent.Repair(gap)
        for item in items:
            if item.get("check") == "unresolved" and item["slot"] == "roster" and "field" not in item:
                raise agent.Repair(f"应报原件区间 {item['ref'][:2]} 的日期、数量或完整联合身份未能逐项定位。")
        if relation is not None:
            relation.update(checked)
    elif issues := evidence._objections(prop, located.withdrawn):
        # Preserve the ordinary missing-control recovery path.
        raise agent.Repair(issues[0]["reason"])
    return items
