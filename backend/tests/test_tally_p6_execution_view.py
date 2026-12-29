"""Public execution views, independent of stored explanations. No database or approvals."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.tally.contracts import Refusal, digest
from app.tally.host import access, intent, probing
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
    text, population = access.describe(compiled)
    status = access.logical_id("private_status")[2:8]
    assert "求和" in text and population == "无附加限制"
    assert f"仅计入 （（属性 {status} = 「编码 {digest('PRIVATE_VALUE')[:8]}」））" in text
    assert access.describe(release(meaning="completely different").d) == (text, population)
    assert "或" in access.describe(release(extra_filter=True).d)[1]
    assert not any(s in text for s in ("private_status", "private_amount", "PRIVATE_"))
    assert compiled.wire() == original
    manual = SimpleNamespace(model=SimpleNamespace(description="owner text", population="owner definition"))
    assert access.describe(manual) == ("owner text", "owner definition")


def test_new_and_historical_preview_are_rebuilt_in_their_own_format():
    rel = release()
    q, trace = preview(rel)
    old_request, old = preview(rel, legacy=True)
    assert q == old_request
    assert trace["preview"]["glossary_version"] == access.GLOSSARY_VERSION
    assert trace["preview"]["execution"]["population"] == "无附加限制"
    assert "private_amount" not in str(trace["preview"]) and "PRIVATE_" not in str(trace["preview"])
    assert "glossary_version" not in old["preview"] and old["preview"]["execution"]["population"] == "PRIVATE_MISLEADING"
    for value in (trace, old):
        assert intent._restore(value, rel, []) == q
    for version in (None, "unknown", "missing"):
        edited = deepcopy(trace)
        if version == "missing":
            edited["preview"].pop("glossary_version")
        else:
            edited["preview"]["glossary_version"] = version
        with pytest.raises(Refusal, match="问"):
            intent._restore(edited, rel, [])


def test_investigation_context_uses_current_or_explicitly_archived_display():
    state = dict(focus=dict(axis="x", member="test", keys=[], subject="m", local="1", unit="u",
                            window={"start": "2030-01-01", "end": "2030-01-02"}))
    rel = release()
    _, goal = probing.context(state, rel, dict(table="scope", columns=[]), "")
    _, archived = probing.context(state, rel, dict(table="scope", columns=[]), "", legacy=True)
    assert archived["正式定义"] == "PRIVATE_MISLEADING"
    assert goal["正式定义"] == access.describe(rel.d)[0]
    assert "PRIVATE_" not in str(goal) and "private_amount" not in str(goal)


# Frozen rendering from c870a68e. Build the historical payload without invoking
# the current renderer or the replay implementation under test.
V1_DESCRIPTION = ("按发布版本执行。总体无附加限制。求和（须同时满足 1 项条件）。"
                  "这里只列计算结构，具体字段和取值需在有权查看的执行稿中核对。")


def test_c870a68e_preview_replay_is_exact_and_read_only():
    rel = release()
    historical = deepcopy(rel)
    historical.d.model.description = V1_DESCRIPTION
    historical.d.model.population = "无附加限制"
    request, trace = preview(historical, legacy=True)
    trace["preview"]["execution_view"] = "tally.execution-view/1.0.0"
    assert intent._restore(trace, rel, []) == request
    assert V1_DESCRIPTION in str(trace["summary"])
    assert "execution_view" not in preview(rel)[1]["preview"]
    for marker in ({"execution_view": "tally.execution-view/1.1.0"},
                   {"glossary_version": access.GLOSSARY_VERSION}):
        edited = deepcopy(trace)
        edited["preview"].update(marker)
        with pytest.raises(Refusal):
            intent._restore(edited, rel, [])
    edited = deepcopy(trace)
    edited["preview"]["execution"]["population"] = "edited"
    with pytest.raises(Refusal):
        intent._restore(edited, rel, [])


@pytest.mark.parametrize("version", [None, "tally.execution-view/1.0.0", "tally.business-glossary/2"])
def test_sealed_probe_proposals_replay_with_their_original_prompt(version):
    from app.db.base import utcnow
    rel = release()
    state = dict(focus=dict(axis="x", member="test", keys=["k"], subject=["a"], local="1", unit="u",
                            window={"start": "2030-01-01", "end": "2030-01-02"}))
    source = dict(asset=dict(table="scope", columns=dict(k="TEXT", x="TEXT", d="DATE")),
                  materials="Check x", binding="binding")
    prompt, goal = probing.context(state, rel, source["asset"], source["materials"])
    marker = {}
    if version is None:
        goal["正式定义"] = rel.d.model.description
    elif version.startswith("tally.execution-view"):
        marker = dict(execution_view=version)
        goal["正式定义"] = V1_DESCRIPTION
    else:
        marker = dict(glossary_version=version)
    raw = dict(hypotheses=["A", "B"], tests=[dict(
        question="x", quote="Check x", relation=dict(table="T1", keys=["k"], day="d"),
        condition=dict(field="x", op="eq", values=["x"]), expect=["yes", "no"])], need="more")
    plan = probing.agenda(raw, None, state["focus"], source["asset"], source["materials"])
    consent = probing.agent.Consent(provider="p", destination="dst", approved=True)
    audit = dict(provider="p", destination="dst", model="offline", steps=[dict(step=1, action="submit")])
    saved = probing.call(prompt, goal, consent, probing.PLAN, audit, raw)
    data = dict(binding="binding", plan=plan.wire(), call=saved, raw=raw, audit=audit,
                dependencies={}, vector={}, **marker)
    row = SimpleNamespace(id="1", created_at=utcnow(), kind="probe_proposal", subject_id="record",
                          actor_id="1", actor="actor", verified=True, reason="", details=data)
    data["seal"] = probing.seal(row)
    assert probing.proposed(row, state, rel, source, {}, {}) == plan
    data["execution_view"] = "unknown"
    data["seal"] = probing.seal(row)
    with pytest.raises(Refusal):
        probing.proposed(row, state, rel, source, {}, {})
