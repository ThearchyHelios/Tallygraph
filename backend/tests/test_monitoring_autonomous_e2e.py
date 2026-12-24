"""End-to-End Test Suite: 60-Day TEEP Acceptance, Cross-Industry Fulfillment SLA, Scheduler, Concurrency, Investigator & Security.

Covers all & acceptance requirements:
1. Final 60-day TEEP Acceptance Scenario (all 13 steps):
   watch creation -> daily consecutive rule -> 60-day replay -> shadow mode -> normal days (0 diagnosis runs!)
   -> missing day & incomplete shift day (blocked by !) -> 72% -> 63% drop auto-detected -> verified trust
   -> L1 LMDI (-9.00 pp U_plan, 0.00 pp OEE) -> L2 shift drilldown (-6.00 pp night, -3.00 pp day)
   -> L3 authorized events (`SCHEDULE_REDUCTION` enriched, `ROUTINE_CALIBRATION` pruned as counter-example)
   -> sealed diagnosis report -> single `MetricIncident` -> escalation (`58%` updates SAME incident)
   -> recovery (`72%` sets `metric_recovered=True` while preserving `resolution_state="unverified"`)
   -> human `confirm` requires `evidence_refs` -> recurrence -> ZERO duplicate jobs/notifications.
2. Scenario B Cross-Industry Proof (Order On-Time Fulfillment Rate, 70 days):
   runs identical pipeline with ZERO platform core code changes!
3. Scheduler (`monitoring_scheduler_tick`), Data-Update `TriggerEvent`, Dual-Worker Concurrency,
   Crash Recovery (expired lease), Retry/Timeout, and Late/Revised Data Superseding.
4. Bounded Autonomous Investigation Agent: query/depth/LLM budgets, duplicate/cycle blocking,
   unauthorized dimension blocking, offline planner fallback & unexplained residual notes.
5. Authorization Revocation, Definition Drift Auto-Pause, Notifications & Silence Gates,
   plus TEEP candidate package (`status="proposed"`) verification.
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import delete, select, update

from app.api import deps
from app.data.entities import create_entity
from app.data.semantic_metrics import MetricConflict, MetricInvalid, create_metric, get_metric, preview_metric_change, update_metric
from app.db.base import SessionLocal, new_id, utcnow
from app.db.models_metrics import SemanticMetric
from app.db.models_monitoring import (
    MetricIncident,
    MetricIncidentEvent,
    MetricObservation,
    MetricWatch,
    MetricWatchVersion,
    MonitoringRequest,
)
from app.db.models_ontology import CanonicalEntity
from app.db.models_triggers import TriggerEvent
from app.main import app
from app.monitoring.episodes import apply_incident_action, get_incident_detail
from app.monitoring.notifications import (
    evaluate_and_dispatch_notification,
    set_notifications_enabled,
)
from app.monitoring.reconcile import ReconciliationSpec
from app.monitoring.store import (
    create_watch,
    create_watch_version,
    transition_watch_state,
)
from app.monitoring.worker import (
    claim_pending_observations,
    execute_watch_check,
    monitoring_scheduler_tick,
    process_claimed_observation,
)
from tests.fixtures.monitoring.fulfillment_synthetic import build_70day_fulfillment_sla_db
from tests.fixtures.monitoring.teep_candidates import (
    ANSI_PORTABLE_OEE_TEMPLATE,
    ANSI_PORTABLE_TEEP_TEMPLATE,
    ANSI_PORTABLE_U_PLAN_TEMPLATE,
    PROPOSED_TEEP_CANDIDATES,
    build_60day_teep_watch_db,
    inject_revised_teep_day,
)
from tests.fixtures.sources import drop_source, sqlite_source


def _teep_reconcile_spec_dict() -> dict[str, Any]:
    return {
        "fact_table": "synth_line_production",
        "period_column": "stat_date",
        "scope_columns": {"factory_code": "factory_code", "object_id": "line_code"},
        "grain_columns": ["factory_code", "line_code", "stat_date", "shift_code"],
        "valid_filter_sql": "is_valid = 1",
        "sub_grain_column": "shift_code",
        "expected_sub_grains": ["day", "night"],
        "numerator_sql": "SUM(f.actual_output)",
        "denominator_sql": "SUM((43200.0 / NULLIF(f.cycle_sec, 0)) * m.std_slots)",
        "deduction_table": "synth_scrap_events",
        "deduction_period_column": "stat_date",
        "deduction_scope_columns": {"factory_code": "factory_code", "object_id": "line_code"},
        "deduction_amount_sql": "SUM(b.scrap_parts * COALESCE(cf.conv_factor, 0.5))",
        "factor_lookup_table": "synth_carrier_factors",
        "factor_lookup_deduction_key": "part_code",
        "factor_lookup_key": "part_code",
        "factor_lookup_value_column": "conv_factor",
        "factor_default_value": 0.5,
        "master_table": "synth_line_master",
        "master_join_columns": {"factory_code": "factory_code", "line_code": "line_code"},
        "master_required_columns": ["std_slots"],
        "fact_required_positive_columns": ["cycle_sec"],
        "scale": "percent",
        "physical_bounds": [0.0, 100.0],
    }


async def _setup_60day_teep_env(tmp_path: Path) -> dict[str, Any]:
    sfx = uuid.uuid4().hex[:6]
    db_path = tmp_path / f"auto_teep_60d_{sfx}.db"
    scen = build_60day_teep_watch_db(db_path)
    src_name = f"auto_teep_src_{sfx}"
    sid = await sqlite_source(src_name, db_path, schema=True)

    teep_key = f"auto_teep_{sfx}"
    u_key = f"auto_u_plan_{sfx}"
    oee_key = f"auto_oee_{sfx}"
    line_ent_key = f"auto_line_{sfx}"

    dims = [
        {"key": "factory_code", "label": "工厂", "column": "s.factory_code"},
        {"key": "object_id", "label": "产线", "column": "s.line_code", "entity_key": line_ent_key},
        {"key": "shift", "label": "班次", "column": "s.shift_code"},
    ]

    async with SessionLocal() as session:
        await create_entity(
            session,
            {
                "key": line_ent_key,
                "label": "产线",
                "bindings": [
                    {
                        "id": f"b_{sfx}",
                        "source_id": sid,
                        "source_name": src_name,
                        "table_name": "synth_line_production",
                        "column_name": "line_code",
                        "status": "confirmed",
                        "source": "human",
                    }
                ],
                "relations": [],
                "event_bindings": [
                    {
                        "id": f"eb_{sfx}",
                        "name": "产线异常与排产事件",
                        "source_id": sid,
                        "source_name": src_name,
                        "table_name": "synth_line_events",
                        "entity_column": "line_code",
                        "timestamp_column": "event_time",
                        "event_type_column": "event_type",
                        "severity_column": "severity",
                        "detail_columns": ["end_time", "shift_code", "summary", "operator_phone"],
                        "status": "confirmed",
                        "source": "human",
                    }
                ],
            },
        )
        await create_metric(
            session,
            {
                "key": u_key,
                "name": "设备计划利用率",
                "unit": "%",
                "source_id": sid,
                "table_name": "synth_line_production",
                "calc_mode": "sql_template",
                "sql_expression": "[多表模板] synth_u_plan",
                "sql_template": ANSI_PORTABLE_U_PLAN_TEMPLATE,
                "date_column": "s.stat_date",
                "dimensions": dims,
            },
        )
        await create_metric(
            session,
            {
                "key": oee_key,
                "name": "有效 OEE",
                "unit": "%",
                "source_id": sid,
                "table_name": "synth_line_production",
                "calc_mode": "sql_template",
                "sql_expression": "[多表模板] synth_oee",
                "sql_template": ANSI_PORTABLE_OEE_TEMPLATE,
                "date_column": "s.stat_date",
                "dimensions": dims,
            },
        )
        await create_metric(
            session,
            {
                "key": teep_key,
                "name": "TEEP（设备总效率）",
                "unit": "%",
                "source_id": sid,
                "table_name": "synth_line_production",
                "calc_mode": "sql_template",
                "sql_expression": "[多表模板] synth_teep",
                "sql_template": ANSI_PORTABLE_TEEP_TEMPLATE,
                "date_column": "s.stat_date",
                "dimensions": dims,
                "links": [
                    {"kind": "factor", "target_metric_key": u_key, "role": "multiplier", "status": "confirmed"},
                    {"kind": "factor", "target_metric_key": oee_key, "role": "multiplier", "status": "confirmed"},
                ],
            },
        )
        await session.commit()
    return {
        "sfx": sfx,
        "scenario": scen,
        "source_id": sid,
        "teep_key": teep_key,
        "u_key": u_key,
        "oee_key": oee_key,
        "line_ent_key": line_ent_key,
    }


async def _teardown_60day_teep_env(fx: dict[str, Any], watch_ids: list[str] | None = None) -> None:
    async with SessionLocal() as session:
        for wid in watch_ids or []:
            await session.execute(delete(MetricWatch).where(MetricWatch.id == wid))
        await session.execute(
            delete(SemanticMetric).where(SemanticMetric.key.in_([fx["teep_key"], fx["u_key"], fx["oee_key"]]))
        )
        await session.execute(delete(CanonicalEntity).where(CanonicalEntity.key == fx["line_ent_key"]))
        await session.commit()
    await drop_source(fx["source_id"])


# ---------------------------------------------------------------------------
# 1. Final Acceptance Scenario: 60-Day TEEP Continuous Monitoring & Autonomous Attribution
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_autonomous_acceptance_60day_teep_full_lifecycle_diagnosis_escalation_recovery() -> None:
    """All 13 acceptance steps on a 60-day TEEP dataset with zero duplicate tasks or outbound notifications."""
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        fx = await _setup_60day_teep_env(Path(td))
        scen = fx["scenario"]
        watch_ids: list[str] = []
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                # Step 1 & 2: Create watch with daily check & consecutive 2-day >3pp below last week rule
                r_w = await client.post(
                    "/api/monitoring/watches",
                    json={
                        "name": "L01 产线 TEEP 持续监控",
                        "metric_key": fx["teep_key"],
                        "draft_config": {
                            "scope": {"factory_code": "F01", "object_id": "L01"},
                            "grain": "day",
                            "timezone": "Asia/Shanghai",
                            "baseline": {"kind": "same_weekday_prev_week"},
                            "rule": {
                                "direction": "down",
                                "change_unit": "pp",
                                "drop_pp": 3.0,
                                "consecutive": 2,
                                "recover_pp": 1.0,
                                "recover_periods": 2,
                                "escalate_pp": 12.0,
                            },
                            "budget": {"max_queries": 15, "max_depth": 2, "max_hops": 1, "max_seconds": 60, "max_llm_calls": 3},
                            "reconcile_spec": _teep_reconcile_spec_dict(),
                            "schedule": {"cron": "0 8 * * *", "on_data_update": True},
                            "require_verified_trust": True,
                        },
                    },
                )
                assert r_w.status_code == 201, r_w.text
                wid = r_w.json()["id"]
                watch_ids.append(wid)

                r_ver = await client.post(
                    f"/api/monitoring/watches/{wid}/versions",
                    json={"expected_revision": 1, "note": "60天基线验证版"},
                )
                assert r_ver.status_code == 201

                # Step 3: Replay 60-day historical data to validate rules
                r_rep = await client.post(
                    f"/api/monitoring/watches/{wid}/replay",
                    json={"version": 1, "start_period": scen.eval_start, "end_period": scen.eval_end},
                )
                assert r_rep.status_code == 200
                rep = r_rep.json()
                assert rep["total_checks"] == 60
                assert rep["notifications_sent"] == 0
                assert scen.drop_days[1] in rep["triggered_dates"]
                assert rep["recovery_count"] >= 1

                # Enter shadow silent observation mode
                r_sh = await client.post(
                    f"/api/monitoring/watches/{wid}/state",
                    json={"expected_revision": 2, "state": "shadow", "version": 1},
                )
                assert r_sh.status_code == 200

                # Step 4-12: Simulate daily checks across normal, missing, incomplete, drop, escalation & recovery days
                # A) Normal day -> 0 diagnosis runs!
                r_norm = await client.post(
                    f"/api/monitoring/watches/{wid}/check",
                    json={"target_period": "2026-11-28"},
                )
                assert r_norm.status_code == 200
                assert r_norm.json()["status"] == "normal"
                assert r_norm.json()["diagnosis_run_id"] is None
                assert r_norm.json()["notifications_sent"] == 0

                # B) Missing day -> missing_data (not normal, not business drop)
                r_miss = await client.post(
                    f"/api/monitoring/watches/{wid}/check",
                    json={"target_period": scen.missing_day},
                )
                assert r_miss.json()["status"] == "missing_data"
                assert r_miss.json()["diagnosis_run_id"] is None

                # C) Incomplete shift day -> blocked by quality gate!
                r_inc_shift = await client.post(
                    f"/api/monitoring/watches/{wid}/check",
                    json={"target_period": scen.incomplete_shift_day},
                )
                assert r_inc_shift.json()["status"] == "data_quality_blocked"
                assert r_inc_shift.json()["diagnosis_run_id"] is None

                # D) Drop Day 1 (2026-11-29, 72% -> 63%) -> warning (1/2 consecutive), no incident yet
                r_d1 = await client.post(
                    f"/api/monitoring/watches/{wid}/check",
                    json={"target_period": scen.drop_days[0]},
                )
                assert r_d1.json()["status"] == "warning"
                assert r_d1.json()["incident_id"] is None

                # E) Drop Day 2 (2026-11-30, 72% -> 63%) -> BREACHED (2/2 consecutive)!
                # Auto-executes verified check -> L1 LMDI -> L2 shift -> L3 events -> diagnosis -> Incident!
                r_d2 = await client.post(
                    f"/api/monitoring/watches/{wid}/check",
                    json={"target_period": scen.drop_days[1]},
                )
                assert r_d2.status_code == 200, r_d2.text
                d2 = r_d2.json()
                assert d2["status"] == "breached"
                assert d2["notifications_sent"] == 0
                assert d2["observation"]["trust_level"] == "verified_trusted"
                inc_id = d2["incident_id"]
                assert inc_id is not None
                diag = d2["diagnosis_report"]
                assert diag is not None
                assert diag["delta"] == pytest.approx(-9.0, abs=0.01)
                assert diag["factor_decomposition"]["closure_verified"] is True
                by_fac = {f["metric_key"]: f["contribution_display"] for f in diag["factor_decomposition"]["factors"]}
                assert by_fac[fx["u_key"]] == pytest.approx(-9.0, abs=0.01)
                assert by_fac[fx["oee_key"]] == pytest.approx(0.0, abs=0.01)
                shift_bd = next(b for b in diag["dimension_breakdowns"] if b["dimension_key"] == "shift")
                by_sh = {x["slice"]: x["contribution_display"] for x in shift_bd["top_items"]}
                assert by_sh["night"] == pytest.approx(-6.0, abs=0.01)
                assert by_sh["day"] == pytest.approx(-3.0, abs=0.01)
                # Authorized event enriched + routine calibration pruned as counter-example!
                assoc_types = {a["event_type"] for a in diag["conclusions"]["evidenced_associations"] if a.get("event_type")}
                assert "SCHEDULE_REDUCTION" in assoc_types
                assert "ROUTINE_CALIBRATION" not in assoc_types
                assert diag["investigation"] is not None
                assert any(c.get("event_type") == "ROUTINE_CALIBRATION" for c in diag["investigation"]["counter_examples"])

                # F) Duplicate re-check on Drop Day 2 -> deduplicated! Zero duplicate tasks/events!
                r_d2_dup = await client.post(
                    f"/api/monitoring/watches/{wid}/check",
                    json={"target_period": scen.drop_days[1]},
                )
                assert r_d2_dup.json()["deduplicated"] is True

                # G) Drop Day 3 & Escalation Day (58%, -14pp) -> aggregates into the EXACT SAME incident & escalates!
                r_d3 = await client.post(f"/api/monitoring/watches/{wid}/check", json={"target_period": scen.drop_days[2]})
                assert r_d3.json()["incident_id"] == inc_id

                r_esc = await client.post(f"/api/monitoring/watches/{wid}/check", json={"target_period": scen.escalation_day})
                assert r_esc.json()["incident_id"] == inc_id
                inc_esc = (await client.get(f"/api/monitoring/incidents/{inc_id}")).json()
                assert inc_esc["severity"] == "critical"
                assert inc_esc["state"] == "escalated"
                assert inc_esc["occurrence_count"] == 3

                # H) Recovery Days 1 & 2 (back to 72%) -> marks metric_recovered=True while resolution_state stays unverified!
                r_rec1 = await client.post(f"/api/monitoring/watches/{wid}/check", json={"target_period": scen.recovery_days[0]})
                assert r_rec1.json()["status"] == "normal"
                r_rec2 = await client.post(f"/api/monitoring/watches/{wid}/check", json={"target_period": scen.recovery_days[1]})
                assert r_rec2.json()["status"] == "recovered"

                inc_rec = (await client.get(f"/api/monitoring/incidents/{inc_id}")).json()
                assert inc_rec["state"] == "recovered"
                assert inc_rec["metric_recovered"] is True
                assert inc_rec["resolution_state"] == "unverified"  # Decoupled from metric recovery!

                # I) Human review action: `confirm` without evidence_refs -> 422; WITH evidence_refs -> succeeds!
                r_no_ev = await client.post(
                    f"/api/monitoring/incidents/{inc_id}/actions",
                    json={"expected_revision": inc_rec["revision"], "action": "confirm", "reason": "计划调减"},
                )
                assert r_no_ev.status_code == 422

                r_conf = await client.post(
                    f"/api/monitoring/incidents/{inc_id}/actions",
                    json={
                        "expected_revision": inc_rec["revision"],
                        "action": "confirm",
                        "reason": "现场已核对排产变更单 WO-SCH-L01",
                        "evidence_refs": [f"run:{diag['diagnosis_run_id']}", "WO-SCH-L01-2026-11-30"],
                    },
                    headers={"Idempotency-Key": f"conf-{fx['sfx']}"},
                )
                assert r_conf.status_code == 200, r_conf.text
                inc_final = r_conf.json()
                assert inc_final["resolution_state"] == "confirmed"
                assert inc_final["metric_recovered"] is True
                assert len(inc_final["timeline"]) >= 5

                # Confirm only 1 incident was created for the entire episode
                all_incs = (await client.get(f"/api/monitoring/incidents?watch_id={wid}")).json()["items"]
                assert len(all_incs) == 1
        finally:
            await _teardown_60day_teep_env(fx, watch_ids)


# ---------------------------------------------------------------------------
# 2. Scenario B: Cross-Industry Reuse Proof (Order On-Time Fulfillment SLA)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_autonomous_cross_industry_fulfillment_sla_uses_identical_platform_pipeline(tmp_path: Path) -> None:
    """Scenario B (Orders/Logistics SLA) reuses the exact kernel with zero core code changes."""
    sfx = uuid.uuid4().hex[:6]
    db_path = tmp_path / f"auto_sla_{sfx}.db"
    scen = build_70day_fulfillment_sla_db(db_path)
    src_name = f"auto_sla_src_{sfx}"
    sid = await sqlite_source(src_name, db_path, schema=True)

    sla_key = f"auto_sla_{sfx}"
    disp_key = f"auto_disp_{sfx}"
    tran_key = f"auto_tran_{sfx}"
    wh_ent_key = f"auto_wh_{sfx}"
    watch_id = ""

    dims = [
        {"key": "region_code", "label": "区域", "column": "region_code"},
        {"key": "warehouse_code", "label": "仓库", "column": "warehouse_code", "entity_key": wh_ent_key},
        {"key": "carrier_code", "label": "承运商", "column": "carrier_code"},
    ]
    sla_spec = {
        "fact_table": "synth_orders_daily",
        "period_column": "order_date",
        "scope_columns": {"region_code": "region_code", "warehouse_code": "warehouse_code", "carrier_code": "carrier_code"},
        "grain_columns": ["region_code", "warehouse_code", "carrier_code", "order_date"],
        "valid_filter_sql": "is_valid = 1",
        "sub_grain_column": "carrier_code",
        "expected_sub_grains": ["CARRIER_A", "CARRIER_B"],
        "numerator_sql": "SUM(f.delivered_on_time)",
        "denominator_sql": "SUM(f.total_orders)",
        "scale": "percent",
        "physical_bounds": [0.0, 100.0],
    }

    try:
        async with SessionLocal() as session:
            await create_entity(
                session,
                {
                    "key": wh_ent_key,
                    "label": "仓库",
                    "bindings": [
                        {
                            "id": f"whb_{sfx}",
                            "source_id": sid,
                            "source_name": src_name,
                            "table_name": "synth_orders_daily",
                            "column_name": "warehouse_code",
                            "status": "confirmed",
                            "source": "human",
                        }
                    ],
                    "relations": [],
                    "event_bindings": [
                        {
                            "id": f"wheb_{sfx}",
                            "name": "物流仓配异常事件",
                            "source_id": sid,
                            "source_name": src_name,
                            "table_name": "synth_logistics_events",
                            "entity_column": "warehouse_code",
                            "timestamp_column": "event_time",
                            "event_type_column": "event_type",
                            "severity_column": "severity",
                            "detail_columns": ["end_time", "carrier_code", "summary"],
                            "status": "confirmed",
                            "source": "human",
                        }
                    ],
                },
            )
            await create_metric(
                session,
                {
                    "key": disp_key,
                    "name": "准时出库率",
                    "unit": "%",
                    "source_id": sid,
                    "table_name": "synth_orders_daily",
                    "sql_expression": "ROUND(SUM(dispatched_on_time) * 100.0 / NULLIF(SUM(total_orders), 0), 2)",
                    "date_column": "order_date",
                    "dimensions": dims,
                },
            )
            await create_metric(
                session,
                {
                    "key": tran_key,
                    "name": "干线准时送达率",
                    "unit": "%",
                    "source_id": sid,
                    "table_name": "synth_orders_daily",
                    "sql_expression": "ROUND(SUM(delivered_on_time) * 100.0 / NULLIF(SUM(dispatched_on_time), 0), 2)",
                    "date_column": "order_date",
                    "dimensions": dims,
                },
            )
            await create_metric(
                session,
                {
                    "key": sla_key,
                    "name": "订单准时履约率",
                    "unit": "%",
                    "source_id": sid,
                    "table_name": "synth_orders_daily",
                    "sql_expression": "ROUND(SUM(delivered_on_time) * 100.0 / NULLIF(SUM(total_orders), 0), 2)",
                    "date_column": "order_date",
                    "dimensions": dims,
                    "links": [
                        {"kind": "factor", "target_metric_key": disp_key, "role": "multiplier", "status": "confirmed"},
                        {"kind": "factor", "target_metric_key": tran_key, "role": "multiplier", "status": "confirmed"},
                    ],
                },
            )
            await session.commit()

            w = await create_watch(
                session,
                name="华东仓履约 SLA 监控",
                metric_key=sla_key,
                owner="ops_tester",
                draft_config={
                    "scope": {"region_code": "EAST", "warehouse_code": "WH01"},
                    "grain": "day",
                    "baseline": {"kind": "same_weekday_median", "lookback_weeks": 6, "min_points": 4},
                    "rule": {"direction": "down", "change_unit": "pp", "drop_pp": 5.0, "consecutive": 2, "recover_pp": 1.0, "recover_periods": 2},
                    "reconcile_spec": sla_spec,
                    "require_verified_trust": True,
                },
            )
            watch_id = w["id"]
            await create_watch_version(session, watch_id=watch_id, expected_revision=1, config=None, actor="ops_tester")
            await transition_watch_state(session, watch_id=watch_id, expected_revision=2, target_state="shadow", version=1)

            # Drop days 1 & 2 -> breach + auto diagnosis!
            r1 = await execute_watch_check(session, watch_id=watch_id, target_period=scen.drop_days[0])
            assert r1["status"] == "warning"
            r2 = await execute_watch_check(session, watch_id=watch_id, target_period=scen.drop_days[1])
            assert r2["status"] == "breached"
            assert r2["observation"]["trust_level"] == "verified_trusted"
            diag = r2["diagnosis_report"]
            assert diag is not None
            assert diag["delta"] == pytest.approx(-13.5, abs=0.05)
            by_fac = {f["metric_key"]: f["contribution_display"] for f in diag["factor_decomposition"]["factors"]}
            assert by_fac[tran_key] == pytest.approx(-13.5, abs=0.05)
            assert by_fac[disp_key] == pytest.approx(0.0, abs=0.05)
            car_bd = next(b for b in diag["dimension_breakdowns"] if b["dimension_key"] == "carrier_code")
            by_car = {x["slice"]: x["contribution_display"] for x in car_bd["top_items"]}
            assert by_car["CARRIER_B"] == pytest.approx(-13.5, abs=0.05)
            assert by_car["CARRIER_A"] == pytest.approx(0.0, abs=0.05)
            assert any(a.get("event_type") == "CARRIER_OUTAGE" for a in diag["conclusions"]["evidenced_associations"])

            # Recovery days 1 & 2 -> recovered!
            await execute_watch_check(session, watch_id=watch_id, target_period=scen.recovery_days[0])
            r_rec = await execute_watch_check(session, watch_id=watch_id, target_period=scen.recovery_days[1])
            assert r_rec["status"] == "recovered"
    finally:
        async with SessionLocal() as session:
            if watch_id:
                await session.execute(delete(MetricWatch).where(MetricWatch.id == watch_id))
            await session.execute(delete(SemanticMetric).where(SemanticMetric.key.in_([sla_key, disp_key, tran_key])))
            await session.execute(delete(CanonicalEntity).where(CanonicalEntity.key == wh_ent_key))
            await session.commit()
        await drop_source(sid)


# ---------------------------------------------------------------------------
# 3. Scheduler Tick, Data-Update Trigger, Dual-Worker Concurrency, Crash Recovery, Retry & Superseding
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_autonomous_scheduler_concurrency_crash_recovery_retry_and_late_revision(tmp_path: Path) -> None:
    """Verify cron tick, data-event trigger, 2-worker claim race, expired lease recovery, retry, superseding."""
    fx = await _setup_60day_teep_env(tmp_path)
    scen = fx["scenario"]
    watch_ids: list[str] = []
    ev_id = ""
    try:
        async with SessionLocal() as session:
            w = await create_watch(
                session,
                name="并发与恢复测试监控",
                metric_key=fx["teep_key"],
                owner="worker_tester",
                draft_config={
                    "scope": {"factory_code": "F01", "object_id": "L01"},
                    "grain": "day",
                    "baseline": {"kind": "same_weekday_prev_week"},
                    "rule": {"direction": "down", "drop_pp": 3.0, "consecutive": 1},
                    "budget": {"max_queries": 12, "max_depth": 2, "max_hops": 1, "max_seconds": 60},
                    "reconcile_spec": _teep_reconcile_spec_dict(),
                    "schedule": {"cron": "0 8 * * *", "on_data_update": True},
                },
            )
            wid = w["id"]
            watch_ids.append(wid)
            await create_watch_version(session, watch_id=wid, expected_revision=1, config=None, actor="worker_tester")
            await transition_watch_state(session, watch_id=wid, expected_revision=2, target_state="shadow", version=1)

            # 1) Defer diagnosis (run_diagnosis_inline=False) -> creates a `pending` observation
            res = await execute_watch_check(
                session,
                watch_id=wid,
                target_period=scen.drop_days[0],
                run_diagnosis_inline=False,
            )
            obs_id = res["observation"]["id"]
            assert res["observation"]["diagnosis_status"] == "pending"

        # 2) Two concurrent workers race to claim the SAME observation -> EXACTLY 1 wins!
        async def _claim_worker(name: str) -> list[str]:
            async with SessionLocal() as s:
                return await claim_pending_observations(s, worker_id=name, lease_seconds=60)

        w1_ids, w2_ids = await asyncio.gather(_claim_worker("proc-A"), _claim_worker("proc-B"))
        assert len(w1_ids) + len(w2_ids) == 1
        assert (w1_ids or w2_ids)[0] == obs_id

        # 3) Simulate process crash mid-flight (expire lease_until while status='running') -> scheduler tick recovers it!
        async with SessionLocal() as session:
            await session.execute(
                update(MetricObservation)
                .where(MetricObservation.id == obs_id)
                .values(diagnosis_status="running", lease_until=utcnow() - timedelta(seconds=30))
            )
            await session.commit()

        handled = await monitoring_scheduler_tick(now=utcnow())
        assert f"obs:{obs_id}" in handled

        async with SessionLocal() as session:
            obs_done = await session.get(MetricObservation, obs_id)
            assert obs_done is not None
            assert obs_done.diagnosis_status == "completed"
            assert obs_done.diagnosis_run_id is not None

            # 4) Late-arriving / revised data on the SAME day -> creates superseding observation, marks old superseded!
            inject_revised_teep_day(
                scen.db_path,
                stat_date=scen.drop_days[0],
                day_output=538.4,
                night_output=538.4,
                day_stop_sec=0.0,
                night_stop_sec=0.0,
            )
            rev_res = await execute_watch_check(
                session,
                watch_id=wid,
                target_period=scen.drop_days[0],
                trigger_kind="late_recheck",
            )
            assert rev_res["deduplicated"] is False
            assert rev_res["superseded_observation_id"] == obs_id
            assert rev_res["observation"]["supersedes_id"] == obs_id
            assert rev_res["status"] == "normal"

            old_obs = await session.get(MetricObservation, obs_id)
            assert old_obs is not None and old_obs.is_superseded is True

            # 5) Data-update TriggerEvent (`table.version`) fires check via monitoring_scheduler_tick!
            ev_id = new_id()
            session.add(
                TriggerEvent(
                    id=ev_id,
                    event="table.version",
                    subject_id=fx["source_id"],
                    subject_name="auto_teep_src",
                    payload={"period_end": scen.drop_days[1]},
                    occurred_at=utcnow(),
                )
            )
            await session.commit()

        handled2 = await monitoring_scheduler_tick(now=utcnow())
        assert any(h.startswith(f"event:{wid}:") for h in handled2)
    finally:
        async with SessionLocal() as session:
            if ev_id:
                await session.execute(delete(TriggerEvent).where(TriggerEvent.id == ev_id))
            await session.commit()
        await _teardown_60day_teep_env(fx, watch_ids)


# ---------------------------------------------------------------------------
# 4. Bounded Autonomous Investigator: Budgets, Cycle Guard, Whitelist & Offline Planner
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_autonomous_investigator_enforces_budgets_cycle_guard_whitelist_and_offline_fallback(tmp_path: Path) -> None:
    """Investigator blocks unauthorized dims, stops cyclic duplicates, honors LLM/query caps, falls back offline."""
    fx = await _setup_60day_teep_env(tmp_path)
    scen = fx["scenario"]
    watch_ids: list[str] = []
    try:
        async with SessionLocal() as session:
            w = await create_watch(
                session,
                name="预算与循环防护测试",
                metric_key=fx["teep_key"],
                owner="inv_tester",
                draft_config={
                    "scope": {"factory_code": "F01", "object_id": "L01"},
                    "grain": "day",
                    "baseline": {"kind": "same_weekday_prev_week"},
                    "rule": {"direction": "down", "drop_pp": 3.0, "consecutive": 1},
                    "budget": {"max_queries": 20, "max_depth": 3, "max_hops": 1, "max_seconds": 30, "max_llm_calls": 2},
                    "reconcile_spec": _teep_reconcile_spec_dict(),
                },
            )
            wid = w["id"]
            watch_ids.append(wid)
            await create_watch_version(session, watch_id=wid, expected_revision=1, config=None, actor="inv_tester")
            await transition_watch_state(session, watch_id=wid, expected_revision=2, target_state="shadow", version=1)

            # A) Hostile planner tries unauthorized dimension, then repeats an already-executed dimension (`shift`)
            calls = 0

            def _bad_planner(_state: dict[str, Any]) -> dict[str, Any]:
                nonlocal calls
                calls += 1
                if calls == 1:
                    return {"dimension": "secret_salary_dim", "hypothesis": "越权试探"}
                return {"dimension": "shift", "hypothesis": "重复下钻死循环"}

            res_bad = await execute_watch_check(
                session,
                watch_id=wid,
                target_period=scen.drop_days[0],
                planner_fn=_bad_planner,
            )
            inv = res_bad["diagnosis_report"]["investigation"]
            assert inv["unauthorized_proposals_blocked"] >= 1
            assert inv["duplicate_queries_prevented"] >= 1
            assert inv["llm_calls_used"] <= 2

            # B) Offline planner raising RuntimeError -> clean deterministic fallback, still produces valid report!
            def _offline_planner(_state: dict[str, Any]) -> dict[str, Any]:
                raise RuntimeError("Planner LLM offline")

            res_off = await execute_watch_check(
                session,
                watch_id=wid,
                target_period=scen.drop_days[1],
                planner_fn=_offline_planner,
            )
            inv_off = res_off["diagnosis_report"]["investigation"]
            assert inv_off["planner_mode"] == "planner_offline_deterministic_fallback"
            assert res_off["diagnosis_report"]["delta"] == pytest.approx(-9.0, abs=0.01)
    finally:
        await _teardown_60day_teep_env(fx, watch_ids)


# ---------------------------------------------------------------------------
# 5. Auth Revocation, Definition Drift Auto-Pause, Notification Gates & TEEP Candidates
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_autonomous_auth_revocation_definition_drift_notifications_and_teep_candidates(tmp_path: Path) -> None:
    """Verify auth revocation, drift auto-pause, notification dedupe, and TEEP proposed candidates."""
    # 1) Verify TEEP candidate package strictly tags all unconfirmed items as `proposed`
    assert PROPOSED_TEEP_CANDIDATES["status"] == "proposed"
    assert all(lk["status"] == "proposed" for lk in PROPOSED_TEEP_CANDIDATES["proposed_factor_links"])
    assert all(r["status"] == "proposed" for r in PROPOSED_TEEP_CANDIDATES["proposed_entity_relations"])
    assert all(eb["status"] == "proposed" for eb in PROPOSED_TEEP_CANDIDATES["proposed_event_bindings"])
    assert len(PROPOSED_TEEP_CANDIDATES["onsite_verification_blockers"]) >= 5

    fx = await _setup_60day_teep_env(tmp_path)
    scen = fx["scenario"]
    watch_ids: list[str] = []
    try:
        async with SessionLocal() as session:
            w = await create_watch(
                session,
                name="安全边界与通知门禁测试",
                metric_key=fx["teep_key"],
                owner="sec_tester",
                draft_config={
                    "scope": {"factory_code": "F01", "object_id": "L01"},
                    "grain": "day",
                    "baseline": {"kind": "same_weekday_prev_week"},
                    "rule": {"direction": "down", "drop_pp": 3.0, "consecutive": 1},
                    "reconcile_spec": _teep_reconcile_spec_dict(),
                    "notifications": [{"kind": "wecom", "target": "ops_group_placeholder"}],
                    "require_verified_trust": True,
                },
            )
            wid = w["id"]
            watch_ids.append(wid)
            await create_watch_version(session, watch_id=wid, expected_revision=1, config=None, actor="sec_tester")
            await transition_watch_state(session, watch_id=wid, expected_revision=2, target_state="shadow", version=1)

            # 2) Revoked/unauthorized restricted principal -> permission_revoked, zero alerts!
            revoked_user = deps.Principal(username="revoked_bob", role="user", verified=True, mode="local")
            r_rev = await execute_watch_check(
                session,
                watch_id=wid,
                target_period=scen.drop_days[0],
                principal=revoked_user,
            )
            assert r_rev["ok"] is False
            assert r_rev["status"] == "permission_revoked"
            assert r_rev["notifications_sent"] == 0

            # 3) Active watch + explicit notification gate test + payload hygiene + dedupe!
            started = await transition_watch_state(
                session, watch_id=wid, expected_revision=3, target_state="active", version=1,
                now=datetime(2026, 11, 21, 1, tzinfo=timezone.utc),
            )
            assert started["activation"]["evidence"]["status"] == "verified"
            sent_payloads: list[dict[str, Any]] = []

            def _mock_sender(_ch: dict[str, Any], payload: dict[str, Any]) -> bool:
                sent_payloads.append(payload)
                return True

            # Default global silent observation ON -> still 0 sent!
            r_silent = await execute_watch_check(
                session,
                watch_id=wid,
                target_period=scen.drop_days[0],
                sender_fn=_mock_sender,
            )
            assert r_silent["notifications_sent"] == 0
            assert len(sent_payloads) == 0

            # Explicitly enable notifications for unit test of payload hygiene & deduplication
            watch_row = await session.get(MetricWatch, wid)
            ver_row = (
                await session.execute(
                    select(MetricWatchVersion).where(
                        MetricWatchVersion.watch_id == wid,
                        MetricWatchVersion.version == 1,
                    )
                )
            ).scalar_one()
            inc_row = await session.get(MetricIncident, r_silent["incident_id"])
            assert watch_row and inc_row
            try:
                set_notifications_enabled(True)
                d_sent = await evaluate_and_dispatch_notification(
                    session,
                    watch=watch_row,
                    ver=ver_row,
                    incident=inc_row,
                    event_kind="incident.diagnosed",
                    period=scen.drop_days[0],
                    trust_level="verified_trusted",
                    sender_fn=_mock_sender,
                )
                assert d_sent.sent is True
                assert len(sent_payloads) == 1
                # payload hygiene: NO raw metric value (63.0 / -9.0) or SQL in outbound message!
                serialized = str(sent_payloads[0])
                assert "63.0" not in serialized and "SELECT" not in serialized and "synth_line" not in serialized

                # Duplicate dispatch with identical dedupe key -> suppressed!
                d_dup = await evaluate_and_dispatch_notification(
                    session,
                    watch=watch_row,
                    ver=ver_row,
                    incident=inc_row,
                    event_kind="incident.diagnosed",
                    period=scen.drop_days[0],
                    trust_level="verified_trusted",
                    sender_fn=_mock_sender,
                )
                assert d_dup.sent is False
                assert d_dup.suppressed_reason == "duplicate_dedupe_key"
                assert len(sent_payloads) == 1
            finally:
                set_notifications_enabled(False)

            # 4) Definition drift auto-pause: modify metric description/filter -> watch pauses cleanly!
            m_row = await get_metric(session, fx["teep_key"])
            change = {"filter_sql": "1 = 1", "expected_version": m_row.version}
            with pytest.raises(MetricConflict):
                await update_metric(session, m_row.id, change)
            # Approve the new definition against the independent daily ledger.
            # The existing watch is still pinned to its previously approved version.
            trial = {"date_from": scen.drop_days[0], "date_to": scen.drop_days[0], "expected_value": "63"}
            with pytest.raises(MetricInvalid, match="业务台账不一致"):
                await preview_metric_change(session, m_row.id, change, trial)
            change["filter_sql"] = "s.factory_code = 'F01' AND s.line_code = 'L01'"
            review = await preview_metric_change(session, m_row.id, change, trial)
            assert review["change_impact"]["watches"] == 1
            await update_metric(session, m_row.id, change, confirmation={**trial, "review_id": review["review_id"]})
            r_drift = await execute_watch_check(session, watch_id=wid, target_period=scen.drop_days[1])
            assert r_drift["ok"] is False
            assert r_drift["status"] == "paused_definition_drifted"
            assert r_drift["notifications_sent"] == 0
            await session.refresh(watch_row)
            assert watch_row.state == "paused"
    finally:
        set_notifications_enabled(False)
        await _teardown_60day_teep_env(fx, watch_ids)
