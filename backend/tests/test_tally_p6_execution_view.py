"""Public execution views, independent of stored explanations. No database or approvals."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.tally.contracts import Refusal, digest
from app.tally.host import execution_view, intent, probing
from app.tally.tsm.graph import compile_rule
from tests.test_tally_m3_intent import parts


def release(*, meaning="PRIVATE_MISLEADING", extra_filter=False):
    columns = dict(d="TEXT", k="TEXT", x="TEXT", private_status="TEXT", private_amount="INTEGER")
    tables = {name: dict(source_id=name, snapshot_id=name, table=name, columns=columns) for name in ("t", "r")}
    atom = dict(field="private_status", op="eq", values=["PRIVATE_VALUE"])
    rule = dict(meaning=meaning, quote="PRIVATE_QUOTE", left=dict(op="sum", field="private_amount", where=[[atom]]),
                population=[[atom], [dict(atom, values=["other"])]] if extra_filter else [])
    proposal = dict(name="scoped", unit="u", axes={"x": "axis"}, fact=dict(table="t", day="d", keys=["k"]),
                    roster=dict(table="r", day="d", keys=["k"]), variants=[rule])
    state = dict(object="tech", zone="UTC", tables=tables, proposal=proposal)
    d = compile_rule(SimpleNamespace(id="technical", revision=1, state=state), 0, "no-operator")
    return SimpleNamespace(d=d, row=SimpleNamespace(id="technical", fingerprint=digest(d.wire()), version=1))


def preview(rel, *, legacy=False):
    reading = intent.Reading(metric="M1", clauses=parts())
    body = SimpleNamespace(text="M D X", source_ids=[])
    request = intent.assemble(reading, body, rel, None)
    binding = dict(windows={}, required=request.operations, sources=[], clock={}, path="local")
    view = intent._preview(body.text, reading, request, rel, None, None, "2030-01-01", binding, legacy=legacy)
    return request, dict(prior=None, reading=reading.wire(), previous=None, binding=binding,
                         manifest=rel.row.fingerprint, request_hash=digest(request.wire()), preview=view,
                         summary=view["summary"], routes=intent.destinations(reading, request, rel.d.model))


def test_scoped_explanations_are_not_public_population_rules():
    compiled = release().d
    original = deepcopy(compiled.wire())
    text, population = execution_view.describe(compiled)
    assert "求和" in text and "1 项条件" in text and population == "无附加限制"
    assert execution_view.describe(release(meaning="completely different").d) == (text, population)
    assert "2 组" in execution_view.describe(release(extra_filter=True).d)[1]
    assert not any(s in text for s in ("private_status", "private_amount", "PRIVATE_"))
    assert compiled.wire() == original
    manual = SimpleNamespace(model=SimpleNamespace(description="owner text", population="owner definition"))
    assert execution_view.describe(manual) == ("owner text", "owner definition")


def test_new_and_historical_preview_are_rebuilt_in_their_own_format():
    rel = release()
    q, trace = preview(rel)
    old_request, old = preview(rel, legacy=True)
    assert q == old_request
    assert trace["preview"]["execution_view"] == execution_view.VERSION
    assert trace["preview"]["execution"]["population"] == "无附加限制"
    assert "private_amount" not in str(trace["preview"]) and "PRIVATE_" not in str(trace["preview"])
    assert "execution_view" not in old["preview"] and old["preview"]["execution"]["population"] == "PRIVATE_MISLEADING"
    for value in (trace, old):
        assert intent._restore(value, rel, []) == q
    for version in (None, "unknown", "missing"):
        edited = deepcopy(trace)
        if version == "missing":
            edited["preview"].pop("execution_view")
        else:
            edited["preview"]["execution_view"] = version
        with pytest.raises(Refusal, match="问"):
            intent._restore(edited, rel, [])


def test_investigation_context_uses_current_or_explicitly_archived_display():
    state = dict(focus=dict(axis="x", member="test", keys=[], subject="m", local="1", unit="u",
                            window={"start": "2030-01-01", "end": "2030-01-02"}))
    rel = release()
    _, goal = probing.context(state, rel, dict(table="scope", columns=[]), "")
    _, archived = probing.context(state, rel, dict(table="scope", columns=[]), "", legacy=True)
    assert archived["正式定义"] == "PRIVATE_MISLEADING"
    assert goal["正式定义"] == execution_view.describe(rel.d)[0]
    assert "PRIVATE_" not in str(goal) and "private_amount" not in str(goal)
