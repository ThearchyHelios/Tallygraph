"""Charge the source at dispatch, independently of report and snapshot counts."""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import event

from app.core.artifact_store import load
from app.data.engine import engines
from app.data.request_budget import SourceRequestLimitExceeded, reserve_source_request
from app.db.models import DataSource
from app.monitoring.budget import DiagnosisLedger, InvestigationBudget
from app.monitoring.diagnose import DiagnosisRequest, execute_metric_diagnosis
from tests.appdb import isolated_sqlite_app_db
from tests.test_monitoring_check_sheet import (
    MFG_RECONCILE_SPEC, _build_mfg_edge_sqlite, _register_mfg_metric_and_factors,
)
from tests.test_monitoring_three_mode_eval import GroundedControlledDouble


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["deterministic", "ai_assisted", "autonomous"])
async def test_sealed_budget_agrees_with_source_and_model_counters(tmp_path, mode):
    async with isolated_sqlite_app_db(tmp_path) as session:
        path = tmp_path / "budget.db"
        _build_mfg_edge_sqlite(path)
        ds, metric = await _register_mfg_metric_and_factors(session, path)
        engine = await engines.get(await session.get(DataSource, ds))
        observed = []

        def count(conn, cursor, statement, *unused):
            observed.append(statement)

        event.listen(engine.sync_engine, "before_cursor_execute", count)
        try:
            for cap, total in [(1, None), (2, None), (4, None), (12, 0), (12, 1), (12, None)]:
                observed.clear()
                double = GroundedControlledDouble()
                result = await execute_metric_diagnosis(session, DiagnosisRequest(
                    metric_key=metric, scope={"factory_code": "F01", "line_code": "L01"},
                    base_period="2026-11-23", target_period="2026-11-30", mode="diagnose", force_drill=True,
                    reconcile_spec=MFG_RECONCILE_SPEC, investigation_config={
                        "enabled": True, "mode": mode, "injected_model": double,
                        "budget": {"max_queries": cap, "max_source_requests": total, "max_llm_calls": 2},
                    },
                ))
                body = load(result["report_artifact"])
                audit = body["investigation"]
                assert audit["queries_used"] <= cap
                assert audit["total_source_requests"] == len(observed) == sum(audit["source_requests_by_stage"].values())
                assert len(observed) == audit["prerequisite_queries_used"] + audit["queries_used"]
                assert audit["llm_calls_used"] == double.invocations == sum(audit["llm_calls_by_stage"].values()) <= 2
                if total is not None:
                    assert len(observed) == total and audit["queries_used"] == 0
                    assert body["reconciliation"] is None and not body["independently_verified"]
                if cap < 12 or total is not None:
                    assert body["status"] == "budget_limited"
                    assert body["attribution_tree"] is None and not body["check_sheet"]["attribution_allowed"]
                    assert not body["conclusions"]["evidenced_associations"]
                    assert double.invocations == 0
                    assert "预算" in body["summary_markdown"]
                else:
                    assert body["status"] == "completed"
                    assert audit["query_snapshot_count"] <= audit["queries_used"]
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", count)


@pytest.mark.asyncio
async def test_concurrent_diagnoses_share_no_budget_and_last_slot_is_atomic():
    async def run(cap):
        budget = DiagnosisLedger(InvestigationBudget(max_queries=cap))

        async def request():
            await asyncio.sleep(0)
            reserve_source_request()

        async def gather():
            return await asyncio.gather(*(request() for _ in range(8)), return_exceptions=True)

        with pytest.raises(SourceRequestLimitExceeded):
            await budget.run("l0", gather)
        assert budget.queries_used == cap
        reserve_source_request()
        assert budget.queries_used == cap

    await asyncio.gather(run(1), run(3), run(7))


@pytest.mark.asyncio
async def test_budget_from_api_applies_to_checks_previews_and_scheduled_diagnosis(tmp_path):
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy import select
    from app.db.base import SessionLocal
    from app.db.models_monitoring import MetricIncidentEvent, MetricObservation, MetricWatch
    from app.main import app
    from app.monitoring.store import transition_watch_state
    from app.monitoring.worker import monitoring_scheduler_tick
    from tests.test_monitoring_continuous_lifecycle import _sh_utc

    async with isolated_sqlite_app_db(tmp_path) as session:
        path = tmp_path / "limits.db"
        _build_mfg_edge_sqlite(path)
        _, key = await _register_mfg_metric_and_factors(session, path)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api/monitoring/") as client:
            body = dict(metric_key=key, scope={"factory_code": "F01", "line_code": "L01"}, mode="check",
                        base_period="2026-11-23", target_period="2026-11-30", reconcile_spec=MFG_RECONCILE_SPEC)
            for invalid in (-1, "oops", False, 1.5):
                response = await client.post("checks?background=false", json={
                    **body, "budget": {"max_source_requests": invalid},
                })
                assert response.status_code == 422, response.text
            zero = {"max_source_requests": 0, "max_llm_calls": 0, "max_queries": 2}
            result = (await client.post("checks?background=false", json={**body, "budget": zero})).json()
            assert result["status"] == "budget_limited"
            assert result["investigation"]["total_source_requests"] == 0
            report = (await client.post("checks?background=false", json=body)).json()
            run_id = report["diagnosis_run_id"]
            cfg = (await client.get(f"checks/{run_id}/watch-draft")).json()["draft_config"]
            cfg["budget"] = zero
            cfg["rule"]["consecutive"] = 1
            prev = (await client.post("watches/preview-draft", json={"config": cfg})).json()
            assert prev["valid"] and prev["budget_preview"]["max_source_requests"] == 0
            assert "limited_source_budget" in {w["code"] for w in prev["warnings"]}
            draft = (await client.post("watches", json={
                "metric_key": key, "name": "受限诊断", "draft_config": cfg, "from_check_run_id": run_id,
            })).json()
            wid = draft["id"]
            version = await client.post(f"watches/{wid}/versions", json={"expected_revision": draft["revision"]})
            assert version.status_code == 201 and version.json()["budget"]["max_source_requests"] == 0
            async with SessionLocal() as s:
                watch = await s.get(MetricWatch, wid)
                await transition_watch_state(s, watch_id=wid, expected_revision=watch.revision,
                                             target_state="shadow", version=1, now=_sh_utc("2026-12-01", 7))
            await monitoring_scheduler_tick(now=_sh_utc("2026-12-01"))
            async with SessionLocal() as s:
                obs = (await s.scalars(select(MetricObservation).where(MetricObservation.watch_id == wid))).one()
                assert obs.gate_status == "breached" and obs.diagnosis_status == "skipped_budget"
                assert obs.diagnosis_run_id
                actions = set(await s.scalars(select(MetricIncidentEvent.action)))
                assert "budget_limited" in actions and "diagnosed" not in actions
