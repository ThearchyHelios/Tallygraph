"""Surface parity and authorization must survive role and source changes."""
import uuid
import pytest

from app.api import deps
from app.core.artifact_store import load
from app.data.semantic_metrics import get_metric
from app.db.models import Artifact
from app.db.models_apps import App, AppGrant, AppVersion
from tests.test_monitoring_facts import diagnosis
from tests.test_watch_context import watch_source  # noqa: F401


@pytest.mark.asyncio
async def test_revision_and_claim_trace_require_exact_evidence(watch_source):
    session, client, _, key = watch_source
    first = await diagnosis(client, key)
    run = first["diagnosis_run_id"]
    claim = next(c for c in first["verified_claims"] if c["kind"] == "contribution" and c["subject"] == "NIGHT")
    url = f"checks/{run}/claims/{claim['claim_id']}"
    proof = await client.get(url, params={"revision": 1})
    assert proof.status_code == 200, proof.text
    assert proof.json()["claim"] == claim
    assert proof.json()["facts"][0]["subject"] == "NIGHT"
    assert proof.json()["facts"][0]["object_path"]["scope"]["factory_code"] == "F01"
    assert proof.json()["verification_basis"] == "independent_recomputation"
    assert (await client.get(url + "x")).status_code == 404
    assert (await client.get(url + "?revision=2")).status_code == 409
    assert (await client.get(f"checks/{run}?revision=2")).status_code == 409
    assert (await client.get(f"checks/{run}")).headers["cache-control"] == "no-store"
    from app.monitoring.projection import authorized_report
    fresh = await authorized_report(session, run_id=run, principal=deps.current_principal(), current=True)
    assert fresh["summary_markdown"] == first["summary_markdown"]
    metric = await get_metric(session, key)
    metric.version += 1
    await session.commit()
    old = (await client.get(f"checks/{run}")).json()
    assert old["supersession"]["current"] is False
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        await authorized_report(session, run_id=run, principal=deps.current_principal(), current=True)
    assert exc.value.status_code == 409
    await session.delete(await session.get(Artifact, (load(first["fact_bundle"])["evidence_id"], run)))
    await session.commit()
    for route in [url, f"checks/{run}"]:
        response = await client.get(route)
        assert response.status_code == 503 and response.json()["code"] == "evidence_unavailable"
        assert "62.22" not in response.text


@pytest.mark.asyncio
async def test_revoked_reader_cannot_use_known_report_ask_reevaluate_or_artifacts(watch_source, monkeypatch):
    session, client, source, key = watch_source
    actor = deps.Principal(username="last_reader", mode="local", role="user", verified=True)
    monkeypatch.setattr(deps, "auth_mode", lambda: "local")
    monkeypatch.setattr(deps, "current_principal", lambda: actor)
    monkeypatch.setattr(deps, "restricted", lambda: True)
    application = App(id=uuid.uuid4().hex, name="监控", published_version=1, status="active", created_by="admin")
    version = AppVersion(app_id=application.id, version=1, spec={}, spec_hash="v", pins=[],
                         bindings={"slots": {"main": {"source_id": source}}})
    grant = AppGrant(app_id=application.id, principal_kind="user", principal=actor.username, role="use")
    session.add_all([application, version, grant])
    await session.commit()
    report = await diagnosis(client, key)
    rid = report["diagnosis_run_id"]
    url = f"checks/{rid}"
    assert (await client.get(url)).status_code == 200
    proof = await client.get(url + "/claims/observation.0")
    assert proof.status_code == 200 and source not in proof.text
    assert "artifact" not in proof.text and "numerator_sql" not in proof.text
    assert "fact_bundle" not in report and "ai_narrative_structured" not in report
    from app.api.bg_jobs import _monitoring_view
    job = {"kind": "monitoring_check", "meta": {"metric_key": key},
           "result": {"diagnosis_run_id": rid, "summary_markdown": "obsolete"}}
    assert (await _monitoring_view(job))["result"]["summary_markdown"] == report["summary_markdown"]
    await session.delete(grant)
    await session.commit()
    for response in [await client.get(url), await client.get(url + "/claims/observation.0"),
                     await client.post(url + "/ask", json={"question": "详情"}),
                     await client.post(url + "/reevaluate", json={"reason": "再看一次"})]:
        assert response.status_code == 403 and "62.22" not in response.text
    assert not await deps.can_read_run(actor, rid)
    assert await _monitoring_view(job) is None


@pytest.mark.asyncio
async def test_frozen_scope_parity_and_independently_sealed_followup(watch_source):
    session, client, source, key = watch_source
    report = await diagnosis(client, key)
    rid = report["diagnosis_run_id"]
    weekly = (await client.get("reports/weekly")).json()
    card = next(c for c in weekly["standalone_checks"] if c["run_id"] == rid)
    assert card["summary_markdown"] == report["summary_markdown"]
    assert card["report_revision"] == 1
    assert card["verified_claims"] == report["verified_claims"][:3]
    ask = await client.post(f"checks/{rid}/ask", json={"question": "为什么？最近三个月有反复发生吗？",
                                                      "allow_live_exploration": True})
    assert ask.is_success, ask.text
    ans = ask.json()
    assert ans["summary_markdown"] == card["summary_markdown"]
    assert ans["live_exploration_executed"] and ans["live_exploration"]
    aid = ans["live_exploration"][0]["reference"]
    assert (await session.get(Artifact, (aid, rid))).kind == "monitoring_followup"
    assert load(aid)["scope"] == report["scope"]
    assert load(aid)["report_revision"] == 1
    assert "live_exploration" not in load(report["report_artifact"])
    from app.db.models import DataSource
    ds = await session.get(DataSource, source)
    ds.options = {**(ds.options or {}), "mask_columns": ["gross_qty"]}
    await session.commit()
    assert (await client.get(f"checks/{rid}")).status_code == 403
    assert rid not in (await client.get("reports/weekly")).text


@pytest.mark.asyncio
async def test_old_report_cannot_publish_unverified_fields_via_weekly_or_followup(watch_source):
    from app.core.artifact_store import put_json
    from app.db.models import Run

    session, client, _, key = watch_source
    old = load((await diagnosis(client, key))["report_artifact"])
    for field in ("fact_bundle", "evidence_version", "report_revision", "report_complete",
                  "verified_claims", "presentation_hash", "evidence_status", "claim_policy", "verification_context"):
        old.pop(field, None)
    rid = old["diagnosis_run_id"] = uuid.uuid4().hex
    stale = "旧错误断言 DAY"
    old["fact_card"]["top_contributor"] = stale
    old["conclusions"]["verified_facts"][0]["claim"] = stale
    old["conclusions"]["evidenced_associations"][0]["claim"] = stale
    old["field_review"] = {"confirmed_reason": {"reason": stale}}
    session.add(Run(id=rid, workflow_id=None, status="succeeded", origin_kind="monitoring_check"))
    await session.commit()
    await put_json(old, kind="diagnosis_report", run_id=rid, node_id="agent1")
    historical = (await client.get("checks/" + rid)).json()
    assert "未逐条核验" in historical["summary_markdown"] and historical["evidence_status"] == "legacy"
    assert not historical["conclusions"]["verified_facts"] and not historical["fact_card"]
    assert not historical["independently_verified"] and historical["delta"] is None
    assert (await client.get(f"checks/{rid}/watch-draft")).status_code == 409
    weekly = (await client.get("reports/weekly")).json()
    entry = next(c for c in weekly["standalone_checks"] if c["run_id"] == rid)
    assert entry["trust_level"] == "unverified_observational" and not entry["event_clues_count"]
    followup = await client.post(f"checks/{rid}/ask", json={"question": "有哪些事件线索？"})
    assert followup.is_success and "未逐条核验" in followup.text
    for surface in (historical, weekly, followup.json()):
        assert stale not in str(surface)
