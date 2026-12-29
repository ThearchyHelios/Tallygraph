"""Unsigned, offline unit checks. Role and location annotations are fixture inputs.

These helpers call the production binding and document checks. None creates a
registry, an actor, a signature, an approval or even a closed coverage claim.
"""
from copy import deepcopy

from app.tally.contracts import digest
from app.tally.host import active_learning, learn_coverage, learn_inventory, learn_obligation_core as core
from app.tally.host import learn_registration
from tests.tally_logic_samples import unsigned


def span(text, literal, *, last=False):
    start = text.rindex(literal) if last else text.index(literal)
    return dict(start=start, end=start + len(literal))


def audit(text, *refs):
    """Check independently known raw (coordinate, literal) pairs against all original lines."""
    source = learn_inventory.original(text)
    inputs = dict(task_id="source-check", scope="local", sources=[source])
    inventory = learn_coverage.inventory(**inputs)
    references = []
    for idx, (position, literal) in enumerate(refs):
        unit = next((u for u in inventory["units"]
                     if u["position"]["start"] <= position["start"] < u["position"]["end"]), inventory["units"][0])
        references.append(dict(item_id=str(idx), unit_id=unit["id"], source_id=source["source_id"],
                               version=source["version"], position=position, value=literal))
    report = learn_coverage.check(**inputs, lookup=None, citations=references)
    assert report["version"] == inventory["version"] and report["semantic_coverage"] == "unknown"
    assert report["registry"] is None and report["registry_only"] is None
    assert all("registry_unknown" in risk["reasons"] for risk in report["residual"])
    return report


def role_check(text, records, citations, *, demanded="rule", positions=None, candidate=None):
    """One open requirement. Check the precise reason why a record can or cannot contribute."""
    source = digest(text)
    location = dict(target="study", purpose="selection", scope="local", period="window",
                    grain="source", atom="part")
    if positions:
        location.update(positions)
    control = dict(id="control", **location, expr=dict(need="basis", role=demanded))
    use = dict(location, id="use")
    if candidate:
        use.update(candidate)
    rows = [dict(id=name, need="basis", role=role, active=live, control="control",
                 origin="original", source=source, **span(text, literal))
            for name, role, live, literal in records]
    controls = dict(version=digest([control]), coverage="unknown", controls=[control], evidence=rows)
    refs = [dict(use="use", source=source, **pos) for pos in citations]
    result = core.check(controls, [use], refs)
    assert result["plan"] == core.plan(dict(controls, evidence=[]), [use])
    assert not result["ready"] and {"reason": "coverage_unknown"} in result["gaps"]
    return result


def propose(state, claims, *, pending=(), quote=None):
    """Freeze an unsigned offer over a catalog, without editing a rule on its behalf."""
    ctx = dict(materials=state["materials"], object="study", zone="UTC", tables=deepcopy(state["tables"]))
    for entry in ctx["tables"].values():
        entry["column_order"] = list(entry["columns"])
        entry.update(source=digest([entry["source_id"], entry["table"]]), domain="local")
    packet = deepcopy(state["proposal"])
    if quote:
        packet["variants"][0]["quote"] = quote
    packet.update(grounding=dict(version=1, claims=claims), unresolved=list(pending))
    ctx.update(active_learning.candidate(ctx, packet))
    learn_inventory.pin("study", ctx)
    learn_registration.propose(ctx, "study", 1, "builder")
    assert ctx["mandate"]["status"] == "open" and "signed" not in ctx["mandate"]
    assert learn_registration.coverage(ctx) is None
    unsigned(ctx)
    return ctx


def anchor(text, role, table, clause):
    return dict(kind="source", slot=role, table=table, quote=clause, start=text.index(clause))


def coordinates(ctx):
    option, = learn_registration.options(ctx["mandate"])
    assert option["execution"]["fact"] == ctx["proposal"]["fact"]
    assert option["execution"]["roster"] == ctx["proposal"]["roster"]
    items = {item["label"]: item for item in option["items"]}
    assert items["correspondence"]["value"] == [items[slot]["value"] for slot in ("fact", "roster")]
    return items
