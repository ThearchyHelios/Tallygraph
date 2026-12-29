"""Unsigned sums and explicit source annotations for the scope and attachment cases."""
from copy import deepcopy
from fractions import Fraction
from types import SimpleNamespace

import pytest

from app.tally.host import active_learning, agent
from app.tally.tse import qualified
from app.tally.tsm.graph import compile_rule
from tests.tally_logic_samples import cite, claim, differences, distinguish, tree, unsigned


def eq(field, value):
    return dict(field=field, op="eq", values=[value])


def condition(text, role, term, quote, *, branch=1, exception=False):
    return dict(claim(text, term, quote, role=role, branch=branch, negated=exception), table="T1")


def requirement(text, quote, *, table="T1", field=None, op=None, values=None):
    return dict(kind="requirement", slot="scope", table=table, field=field, op=op, values=values,
                quote=quote, start=text.index(quote))


def measure(text, role, field):
    return dict(kind="measure", slot=role, op="sum", table="T1", field=field, quote=field,
                start=text.index(field))


def unresolved(quote, slot="scope"):
    return dict(kind="decision", slot=slot, quote=quote, question="请明确这一项的范围和依据。", impact="")


def draft(t, text, *references, population=(), left=(), right=None, value=None, basis=None,
          issues=(), aside=(), tables=None, claims=None):
    """The expected annotations are separate from the draft. The Host validates their bindings."""
    catalog = deepcopy(tables or t.tables)
    for tag, table in catalog.items():
        table.setdefault("table", "events")
        table.update(source_id="sample_" + tag, snapshot_id=None, column_order=list(table["columns"]))
    state = dict(object="volume", materials=text, tables=catalog, zone="UTC")
    if claims is None:
        claims = [*references, measure(text, "left", t.value)]
        if right is not None:
            claims.append(measure(text, "right", t.other))
    variant = dict(meaning="统计合计", quote=text, population=tree(population),
                   left=dict(op="sum", field=value or t.value, where=tree(left)),
                   right=dict(op="sum", field=t.other, where=tree(right)) if right is not None else None)
    raw = dict(name="合计", unit="", axes={}, fact=dict(table="T1", day="stamp", keys=["key_id"]),
               variants=[variant], grounding=dict(version=1, claims=claims), basis=basis or {},
               issues=list(issues), aside=list(aside))
    state.update(active_learning.candidate(state, raw))
    unsigned(state)
    assert state["locations"] == [[0, len(text)]]
    assert state["notices"] == list(issues)
    assert state["suggestions"] == dict(basis=basis or {}, aside=list(aside))
    actual = state["grounding"]["claims"]
    assert len(actual) == len(claims)
    for supplied, bound in zip(claims, actual, strict=True):
        assert all(bound[k] == v for k, v in supplied.items())
    assert cite(text, [(c["start"], c["quote"]) for c in actual]) == [c["quote"] for c in claims]
    return state


def revise(t, state, **changes):
    """Resubmit the same explicit references against a single changed typed proposal."""
    variant, = state["proposal"]["variants"]
    values = dict(population=variant["population"], left=variant["left"]["where"],
                  right=variant["right"]["where"] if variant["right"] else None,
                  value=variant["left"]["field"], tables=state["tables"],
                  claims=state["grounding"]["claims"], issues=state["notices"], **state["suggestions"])
    return draft(t, state["materials"], **{**values, **changes})


def reject(t, state, **changes):
    with pytest.raises(agent.Repair):
        revise(t, state, **changes)


def difference(t, state, path, **changes):
    """Extra unsigned clauses may parse. A real structural difference must remain visible."""
    changed = revise(t, state, **changes)
    distinguish(state, changed, path=path)
    return changed


def wrong_basis(t, state, slot, other):
    # A basis suggestion has no authority to change execution or relocate a claim.
    changed = revise(t, state, basis={slot: other})
    assert changed["proposal"] == state["proposal"] and changed["grounding"] == state["grounding"]
    claims = deepcopy(state["grounding"]["claims"])
    ref, = [c for c in claims if c["slot"] == slot]
    assert ref["quote"] != other
    ref.update(quote=other, start=state["materials"].index(other))
    difference(t, state, "grounding.claims", claims=claims, basis={slot: other})


def pending(state, quote):
    """An explicit unresolved issue survives even identical executable expressions."""
    assert [issue["quote"] for issue in state["notices"]] == [quote]
    assert any(d["path"] == "notices" and d["kind"] == "unresolved" for d in differences(state, state))


def measured(t, state, *, population="0123", left=None, right=None, extra=()):
    """A fixed 2x2 cross plus optional NULL rows. Expected keys are specified by each case."""
    x, y = t.A["field"], t.B["field"]
    a, b = t.A["values"][0], t.B["values"][0]
    cells = [(a, b), (a, "other"), ("other", b), ("other", "other"), *extra]
    day = "2024-02-29"
    records = [{x: u, y: v, t.value: 2**i, t.other: 3**i, "key_id": str(i), "stamp": day}
               for i, (u, v) in enumerate(cells)]
    actual = {(day, str(i)): dict(index=i, query_id="synthetic", row=row) for i, row in enumerate(records)}
    definition = compile_rule(SimpleNamespace(state=state, id="synthetic", revision=1), 0, "fixture")
    assert definition.program.roster is None and not definition.program.evidence
    rows, counts, membership = qualified._members(
        definition, actual, dict(start=day, end="2024-03-01"), {}, (), None)
    cell = qualified.cell(definition, rows, parent=True)
    assert membership.keys() == actual.keys()
    assert {key[1] for key, v in membership.items() if v["population"]} == set(population)
    assert counts["population"] == counts["in_scope"] == len(population)
    expected = {"left": (t.value, population if left is None else left)}
    if right is not None:
        expected["right"] = (t.other, right)
    assert cell["states"].keys() == counts["qualified"].keys() == expected.keys()
    totals = {}
    participants = set()
    for role, (field, keys) in expected.items():
        participants.update(keys)
        assert {key[1] for key, v in membership.items() if v.get(role)} == set(keys)
        assert {key[1]: v["values"][role] for key, v in membership.items() if role in v.get("values", {})} == {
            k: str(records[int(k)][field]) for k in keys}
        totals[role] = sum(records[int(k)][field] for k in keys)
        assert counts["qualified"][role] == cell["states"][role]["support"] == len(keys)
        assert cell["states"][role]["value"] == str(totals[role])
    assert counts["participants"] == cell["support"] == len(participants)
    assert cell["value"] == str(Fraction(totals["left"], totals.get("right", 1)))
    return cell
