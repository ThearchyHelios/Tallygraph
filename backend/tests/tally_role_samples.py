"""Synthetic source roles supplied independently of the executable proposal.

Exact quote and execution coordinates are checked separately. A proposal and any
matching test rows remain unsigned and do not attest the meaning of a sentence.
"""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.tally.host import active_learning, agent, learn_registration
from app.tally.tse import qualified
from app.tally.tsm.graph import compile_rule
from tests.tally_logic_samples import cite, distinguish, tree, unsigned
from tests.tally_scope_samples import pending, requirement, unresolved


def role(text, slot, field, quote=None, *, offset=0, table="T1"):
    quote = quote or field
    kind = {"time": "identity", "identity": "identity", "axis": "axis", "left": "measure"}[slot]
    return dict(kind=kind, slot="axes." + field if slot == "axis" else slot, table=table, field=field,
                op="sum" if slot == "left" else None, quote=quote, start=text.index(quote, offset))


def condition(text, column, op, value, quote):
    return dict(kind="condition", slot="left." + column, table="T1", op=op, values=[value],
                quote=quote, start=text.index(quote), branch=1)


def study(text, *claims, day="班日", keys=("车次",), axes=("站区",), total=None, where=None,
          population=None, columns=None, issues=(), aside=()):
    if columns is None:
        columns = ({"班日": "DATE", "车次": "TEXT", "车组": "TEXT", "站区": "TEXT", "里程": "INT", "载重": "INT"}
                   if day == "班日" else
                   {"演出日": "DATE", "票号": "TEXT", "场号": "TEXT", "座区": "TEXT", "票价": "INT", "税额": "INT"})
    tables = {"T1": dict(columns=columns, table="合成明细", name="演示表", source_id="synthetic",
                         snapshot_id=None, column_order=list(columns))}
    term = dict(op="sum" if total else "count", field=total, where=tree(where))
    rule = dict(quote=text, meaning=text, left=term, population=tree(population))
    obj = dict(name="合成指标", unit="", fact=dict(table="T1", keys=list(keys), day=day),
               axes=axes if isinstance(axes, dict) else {name: name for name in axes}, variants=[rule],
               grounding=dict(version=1, claims=list(claims)), issues=list(issues), aside=list(aside))
    state = dict(object="synthetic", zone="UTC", materials=text, tables=tables)
    state.update(active_learning.candidate(state, obj))
    unsigned(state)
    assert state["notices"] == list(issues) and state["suggestions"]["aside"] == list(aside)
    actual = state["grounding"]["claims"]
    for bound, supplied in zip(actual, claims, strict=True):
        assert all(bound[k] == v for k, v in supplied.items())
    assert cite(text, [(c["start"], c["quote"]) for c in actual]) == [c["quote"] for c in claims]
    return state


def declarations(state):
    roles = {"time": "day", "identity": "key"}
    return [("axis" if c["kind"] == "axis" else roles[c["slot"]], c["field"], c["quote"])
            for c in state["grounding"]["claims"] if c["kind"] in ("identity", "axis")]


def revise(state, **changes):
    proposal = state["proposal"]
    variant, = proposal["variants"]
    args = dict(day=proposal["fact"]["day"], keys=proposal["fact"]["keys"], axes=proposal["axes"],
                where=variant["left"]["where"], total=variant["left"]["field"], population=variant["population"],
                columns=state["tables"]["T1"]["columns"], issues=state["notices"], aside=state["suggestions"]["aside"])
    claims = changes.pop("claims", state["grounding"]["claims"])
    return study(state["materials"], *claims, **{**args, **changes})


def reject(state, **changes):
    with pytest.raises(agent.Repair):
        revise(state, **changes)


def shifted(state, original, quote, *, offset=0):
    """Separate a demonstrably stale pointer from a parseable but conflicting reference."""
    claims = deepcopy(state["grounding"]["claims"])
    target, = [c for c in claims if c["slot"] == original["slot"] and c["quote"] == original["quote"]]
    target["quote"] = quote
    start = state["materials"].index(quote, offset)
    assert start != target["start"]
    reject(state, claims=claims)
    target["start"] = start
    other = revise(state, claims=claims)
    assert other["proposal"] == state["proposal"]
    distinguish(state, other, path="grounding.claims")


def ambiguous(text, quote, *claims, **options):
    state = study(text, *claims, requirement(text, quote), issues=[unresolved(quote)], **options)
    pending(state, quote)
    return state


def evaluate(state, data, *, day, keys, axes=None, contributions=None):
    """Run real indexing, component membership and aggregation with independent expected roles."""
    rule = learn_registration.execution(state["proposal"], 0)
    positions = dict(learn_registration.atoms(rule))
    assert positions["fact.day"] == day and positions["fact"]["keys"] == list(keys)
    assert [positions[f"fact.keys[{i}]"] for i in range(len(keys))] == list(keys)
    assert positions["axes"] == (axes or {})
    task = SimpleNamespace(state=state, id="synthetic", revision=1)
    definition = compile_rule(task, 0, "fixture")
    pg = definition.program
    assert pg.roster is None and not pg.evidence
    assert {col: definition.model.dimensions[key].label for key, col in pg.roles.items()} == (axes or {})
    window = dict(start="2026-05-17", end="2026-05-18")
    items = [dict(row=row, index=i, query_id="synthetic") for i, row in enumerate(data)]
    actual, duplicates = qualified.index_rows(items, pg.fact, window, definition.binding.calendar, pg.domains)
    expected = [(row[day], *(row[k] for k in keys)) for row in data if row[day] == window["start"]]
    assert not duplicates and list(actual) == expected
    rows, counts, membership = qualified._members(definition, actual, window, {}, (), None)
    observed = {item["coordinate"][1]: item["values"]["left"] for item in rows}
    if contributions is None:
        contributions = {i: 1 for i, row in enumerate(data) if row[day] == window["start"]}
    assert observed == {i: str(value) for i, value in contributions.items()}
    assert counts["qualified"] == {"left": len(contributions)}
    assert {actual[key]["index"] for key, member in membership.items() if member["left"]} == set(contributions)
    for row in rows:
        original = data[row["coordinate"][1]]
        assert row["members"] == {k: original[field] for k, field in pg.roles.items()}
    assert qualified.cell(definition, rows, parent=True)["value"] == str(sum(contributions.values()))
    return definition
