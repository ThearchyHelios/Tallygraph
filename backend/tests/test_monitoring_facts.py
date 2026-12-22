"""Run-scoped evidence. Expected amounts are computed from synthetic source rows."""
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.core.artifact_store import load
from app.db.models import Artifact
from tests.test_watch_context import MFG_RECONCILE_SPEC, watch_source  # noqa: F401


async def diagnosis(client, key, **options):
    response = await client.post("checks?background=false", json={
        "metric_key": key, "scope": {"factory_code": "F01", "line_code": "L01"},
        "base_period": "2026-11-23", "target_period": "2026-11-30", "mode": "diagnose",
        "force_drill": True, "reconcile_spec": MFG_RECONCILE_SPEC, **options,
    })
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.asyncio
async def test_facts_point_to_exact_parent_run_path_and_operator(watch_source):
    session, client, source, key = watch_source
    report = await diagnosis(client, key)
    assert report["report_revision"] == 1
    from app.monitoring.fact_bundle import resolve_facts
    run = report["diagnosis_run_id"]
    saved = load(report["report_artifact"])
    bundle = await resolve_facts(session, saved, run_id=run)
    ctx = bundle["context"]
    assert ctx["boundary_id"] and ctx["source_id"] == source and ctx["source_run_id"] == run
    assert ctx["scope"] == {"factory_code": "F01", "line_code": "L01"}
    assert ctx["definition_hash"] == report["definition_hash"]
    assert ctx["calendar_revision"] and ctx["data_revision"] is None
    facts = bundle["facts"]
    assert facts["delta"]["unit"] == "pp" and Decimal(facts["delta"]["value"]) == -10
    assert facts["target"]["unit"] == "percent" and facts["target"]["value"] == "62.2222"
    slices = {v["subject"]: v for v in facts.values() if v["kind"] == "slice"}
    assert Decimal(slices["NIGHT"]["value"]) == Decimal("-8.8889")
    assert Decimal(slices["DAY"]["value"]) == Decimal("-1.1111")
    assert any(f["kind"] == "factor" for f in facts.values())
    assert {f["subject"] for f in facts.values() if f["kind"] == "event"} == {"UNPLANNED_STOP"}
    for fid, fact in facts.items():
        assert fact["fact_id"] == fid and fact["operator"] and fact["evidence_refs"]
        assert fact["object_path"]["scope"] == ctx["scope"]
        for ref in fact["evidence_refs"]:
            assert ref["run_id"] == run and ref["revision"] == 1
            assert (await session.get(Artifact, (ref["artifact"], run))).kind == ref["kind"]
            value = load(ref["artifact"])
            for part in ref["path"]:
                value = value[part]
            assert value is not None


@pytest.mark.asyncio
async def test_missing_or_foreign_input_rejects_quantitative_claims(watch_source):
    session, client, _, key = watch_source
    first, second = await diagnosis(client, key), await diagnosis(client, key)
    from app.monitoring.fact_bundle import EvidenceUnavailable, resolve_facts
    run = first["diagnosis_run_id"]
    with pytest.raises(EvidenceUnavailable):
        await resolve_facts(session, second, run_id=run)
    with pytest.raises(EvidenceUnavailable):
        await resolve_facts(session, {**first, "scope": second["scope"] | {"factory_code": "F02"}}, run_id=run)
    assert await resolve_facts(session, {"diagnosis_run_id": run}, run_id=run) is None
    bundle = await resolve_facts(session, first, run_id=run)
    measurement = next(f for f in bundle["facts"].values() if f["kind"] == "slice")["evidence_refs"][0]
    await session.delete(await session.get(Artifact, (measurement["artifact"], run)))
    await session.commit()
    with pytest.raises(EvidenceUnavailable):
        await resolve_facts(session, first, run_id=run)
    assert await resolve_facts(session, second, run_id=second["diagnosis_run_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("args,state", [
    ({"base_period": "2026-11-12", "target_period": "2026-11-19"}, "blocked"),
    ({"reconcile_spec": None}, "observation_only"),
    ({"mode": "check"}, "verified"),
])
async def test_coverage_does_not_invent_a_contribution_or_zero_hits(watch_source, args, state):
    session, client, _, key = watch_source
    rep = await diagnosis(client, key, **args)
    from app.monitoring.fact_bundle import resolve_facts
    if state == "observation_only":
        assert rep["dimension_breakdowns"] == [] and not rep["factor_decomposition"]["performed"]
    # Read the immutable input, not the public view with withheld quantities.
    b = await resolve_facts(session, load(rep["report_artifact"]), run_id=rep["diagnosis_run_id"])
    assert b["context"]["verification"] == state
    assert not any(f["kind"] in ("slice", "factor") for f in b["facts"].values())
    if state != "observation_only":
        assert b["facts"]["coverage"]["value"] == "events_not_run"
    if state == "blocked":
        assert "delta" not in b["facts"]


@pytest.mark.asyncio
async def test_interrupted_reevaluation_never_publishes_an_interim_version(watch_source, monkeypatch):
    session, client, _, key = watch_source
    orig = await diagnosis(client, key)
    from app.monitoring.diagnose import reevaluate_diagnosis_report
    import app.core.artifact_store as store
    put = store.put_json
    async def interrupt(data, **kw):
        if kw["kind"] == "diagnosis_report" and data.get("reevaluation_audit"):
            raise RuntimeError("simulated stop")
        return await put(data, **kw)
    monkeypatch.setattr(store, "put_json", interrupt)
    with pytest.raises(RuntimeError, match="simulated stop"):
        await reevaluate_diagnosis_report(session, original_run_id=orig["diagnosis_run_id"], principal=None)
    reports = (await session.scalars(select(Artifact).where(Artifact.kind == "diagnosis_report"))).all()
    assert [r.id for r in reports] == [orig["report_artifact"]]


def test_closure_checks_each_axis_including_offsets_undistributed_and_zero():
    from app.monitoring.fact_bundle import build_facts
    ctx = {"source_run_id": "one", "scope": {"parent": "A", "child": 0}, "unit": "%", "metric_key": "yield",
           "report_revision": 1, "base_period": "b", "target_period": "t"}
    inputs = {
        "verification": "verified", "quality": "verified", "windows": [], "coverage": "events_not_run",
        "factors": {}, "events": [], "readings": {"base_value": 50, "target_value": 47, "delta": -3},
        "periods": [{"period": "b", "primary_value_raw": 50}, {"period": "t", "primary_value_raw": 47}],
        "reconciliation": None, "dimensions": [{
            "dimension_key": "grade", "dimension_label": "等级", "closure_verified": True,
            "top_items": [{"slice": "Q", "contribution": -5}, {"slice": "Z", "contribution": 3}],
            "unallocated_deduction": {"contribution": -1},
        }],
    }
    def build():
        return build_facts(inputs, ctx, "fixture", {})
    facts = build()
    assert facts["dimension.0.1"]["offset"]
    assert facts["dimension.0.2"]["kind"] == "unallocated_deduction"
    assert facts["dimension.0.0"]["complete"] is False
    inputs["dimensions"][0]["unallocated_deduction"] = None
    assert "dimension.0.0" not in build()
    inputs["dimensions"][0]["top_items"][1]["contribution"] = 5
    inputs["readings"].update(target_value=50, delta=0)
    inputs["periods"][1]["primary_value_raw"] = 50
    assert build()["delta"]["value"] == "0"
    assert build()["dimension.0.residual"]["value"] == "0"
    inputs["verification"] = "no_baseline"
    assert "delta" not in build()


@pytest.mark.asyncio
async def test_reevaluation_creates_exactly_one_new_seal_and_keeps_original(watch_source):
    from app.monitoring.diagnose import reevaluate_diagnosis_report
    from app.monitoring.fact_bundle import resolve_facts
    session, client, _, key = watch_source
    orig = await diagnosis(client, key)
    before = load(orig["report_artifact"])
    after = await reevaluate_diagnosis_report(session, original_run_id=orig["diagnosis_run_id"])
    reports = (await session.scalars(select(Artifact).where(Artifact.kind == "diagnosis_report"))).all()
    assert len(reports) == 2 and len({r.run_id for r in reports}) == 2
    assert before == load(orig["report_artifact"])
    assert after["reevaluation_audit"]["original_run_id"] == orig["diagnosis_run_id"]
    assert after["fact_bundle"] != before["fact_bundle"]
    assert await resolve_facts(session, after, run_id=after["diagnosis_run_id"])
