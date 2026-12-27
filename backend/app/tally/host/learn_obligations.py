"""Cross-check located source claims against independent, current premises.

No claim nominates a source of authority. These references explain what must
be checked. Only the existing scoped trial can produce member evidence.
"""
from __future__ import annotations

from . import agent, learn_evidence as evidence
from .learn_authority_coverage import requirements
from .learn_sources import prose


def _premises(book, prop):
    from .learn_knowledge import NONBINDING
    from .learn_review import anchors

    def usable(section):
        return not NONBINDING.search(prose(section.body))

    needs = [n for n in anchors(book, links=[]) if n.kind in ("key", "day")
             and not n.background and not n.choice and book.authority(n.start, n.end)["active"]]
    fact, roster = prop["fact"], prop.get("roster")
    if roster:
        gap, relation = evidence.source_binding(book, prop, usable, needs=needs)
        if gap:
            raise agent.Repair(gap)
        roles = relation["roles"]
        refs = relation["references"]
    else:
        # Keep the ordinary missing-control recovery path available. No
        # claim can certify a control that is absent from this proposal.
        events = evidence._source_events(book)
        if issues := evidence._objections(prop, events[0]):
            raise agent.Repair(issues[0]["reason"])
        roles = [dict(table=t, role=r, ref=p) for t, r, p in evidence._declarations(
            book, evidence._current(book, usable), events)]
        refs = []
    for item in roles:
        slot = item["role"]
        if slot in ("fact", "roster") and prop.get(slot) and item["table"] == prop[slot]["table"]:
            yield dict(kind="source", slot=slot, table=item["table"], ref=item["ref"])

    for slot, link in (("fact", fact), ("roster", roster)):
        if not link:
            continue
        table = link["table"]
        for need in needs:
            text = prose(need.text(book))
            owners = evidence.named(text, book.tables)
            if owners and table not in owners or not owners and (need.slot == "roster") != (slot == "roster"):
                continue
            if need.value in (link["day"], *link["keys"]) and not NONBINDING.search(text):
                yield dict(kind="identity", slot="time" if need.value == link["day"] else "identity",
                           table=table, field=need.value, ref=need.cite(book))
        # Only links already verified as complete, directional correspondences
        # may support an alias. Occurrence in a catalog or sample is immaterial.
        for pointer in refs:
            body = prose(book.read(pointer))
            if evidence._MAP.search(body):
                for field in book.fields(body):
                    if field in (link["day"], *link["keys"]):
                        yield dict(kind="identity", slot="time" if field == link["day"] else "identity",
                                   table=table, field=field, ref=pointer)
    if roster:
        for item in requirements(book, prop):
            if item["kind"] == "unresolved":
                raise agent.Repair("应报原件的日期、数量或完整联合身份未能逐项定位。")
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
    excerpt = prose(book.text[max(lo, a):min(hi, b)])
    if not excerpt.strip():
        return False
    if item["kind"] == "source":
        name = item["table"]
        return (evidence.named(excerpt, book.tables) == {name}
                and (lo <= a and hi >= b or evidence._designation(excerpt, name, book.tables[name]) == slot))
    if item["kind"] == "identity":
        return item["field"] in book.fields(excerpt)
    return lo <= a and hi >= b


def verify(book, prop, claims) -> list[dict]:
    """Use A's sealed ranges, never model-supplied lists, to test assertions."""
    items = list(_premises(book, prop))
    for claim in claims:
        if claim["kind"] not in ("source", "identity", "requirement"):
            if claim.get("table", prop["fact"]["table"]) != prop["fact"]["table"]:
                raise agent.Repair("计算条件或度量列指向了其他来源。")
            continue
        pointer = claim["ref"]
        force = book.authority(*pointer[:2])
        if (not book.read(pointer) or not (force["active"] or
                claim["kind"] == "requirement" and force["kind"] == "domain")
                or any(k in claim for k in ("branch", "op", "values"))
                or not any(_supports(book, claim, item) for item in items)):
            raise agent.Repair("引文自身未能证实当前来源、用途或身份对应，请核对原件位置及列名。")
    return items
