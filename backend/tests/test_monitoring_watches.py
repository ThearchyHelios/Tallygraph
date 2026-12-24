"""comprehensive test suite: trust grading, persistent idempotency, watch lifecycle, rules, replay & PG DDL.

Covers:
1. data quality grading: static risk hint vs corroborated `verified_calc_error` hard blocker,
   `insufficient_data`, `unverified_observational` vs `verified_trusted`.
2. persistent DB idempotency (`monitoring_requests`): replay, 409 conflict, lease-expiry recovery, concurrency.
3. watch full lifecycle over REST API: create draft, edit draft, CAS 409, validate, immutable versions,
   rollback (mints new version), state transitions (draft -> shadow -> active -> paused -> archived), health.
4. generic rule engine: all 10 rule capabilities (`fixed_threshold`, `period_over_period` pp vs pct,
   `yoy_same_period`, `same_weekday_prev_week`, `consecutive_n`, `rolling_baseline` MAD,
   `same_weekday_median` with closest real period tie-break ``, `recovery_threshold`,
   `missing_data`, `delayed_data`).
5. read-only historical replay: strict zero future data leakage, untouched watermark, zero notifications,
   exact span/count reporting & labeled precision/recall.
6. SQLite + PostgreSQL DDL compilation portability for all 6 monitoring tables.
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from typing import Any
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import delete, update
from sqlalchemy.dialects.sqlite.aiosqlite import dialect as sqlite_dialect
from sqlalchemy.schema import CreateTable

from app.data.semantic_metrics import create_metric
from app.db.base import Base, SessionLocal, utcnow
from app.db.models_metrics import SemanticMetric
from app.db.models_monitoring import (
    MetricIncident,
    MetricIncidentEvent,
    MetricObservation,
    MetricWatch,
    MetricWatchVersion,
    MonitoringRequest,
)
from app.main import app
from app.monitoring.policy import SeriesPoint, evaluate_observation_point, validate_policy_config
from app.monitoring.reconcile import ReconciliationSpec, reconcile_metric_periods
from app.monitoring.replay import run_watch_replay
from app.monitoring.store import (
    MonitoringConflictError,
    claim_idempotent_request,
    complete_idempotent_request,
    create_watch,
    create_watch_version,
)
from tests.fixtures.monitoring.teep_candidates import (
    ANSI_PORTABLE_TEEP_TEMPLATE,
    build_60day_teep_watch_db,
)
from tests.fixtures.monitoring.teep_synthetic import (
    LEGACY_DEFECTIVE_TEEP_SQL_TEMPLATE,
    build_teep_risk_case_db,
)
from tests.fixtures.sources import drop_source, sqlite_source


def _pg_dialect():
    from sqlalchemy.dialects.postgresql.asyncpg import dialect
    from app.db import postgres

    d = dialect()
    postgres.install(d)
    return d


# ---------------------------------------------------------------------------
# 1. Data Quality Grading & SQL Risk Corroboration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_core_trust_grading_corroborated_sql_calc_error_and_unverified_observational(tmp_path: Path) -> None:
    """Confirmed multi-row/cross-period SQL error -> hard blocked_calc_error; unverified clean metric -> unverified_observational."""
    sfx = uuid.uuid4().hex[:6]
    db_path = tmp_path / f"rel_risk_{sfx}.db"
    # Build two days: 2026-12-01 (2 shift rows + D2 cross-period scrap) and 2026-12-02 (2 shift rows)
    build_teep_risk_case_db(db_path, d1_outputs=[540.0, 540.0], d1_scrap_carriers=40.0, d2_scrap_carriers=100.0)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT INTO synth_line_production "
            "(factory_code, line_code, stat_date, shift_code, plan_open_sec, plan_stop_sec, actual_open_sec, "
            " actual_run_sec, cycle_sec, plan_carriers, trial_carriers, actual_output, total_cycles, is_valid) "
            "VALUES ('F01', 'L01', '2026-12-02', 'day', 43200, 0, 43200, 40000, 60.0, 1.0, 0, 540.0, 100, 1)"
        )
        conn.execute(
            "INSERT INTO synth_line_production "
            "(factory_code, line_code, stat_date, shift_code, plan_open_sec, plan_stop_sec, actual_open_sec, "
            " actual_run_sec, cycle_sec, plan_carriers, trial_carriers, actual_output, total_cycles, is_valid) "
            "VALUES ('F01', 'L01', '2026-12-02', 'night', 43200, 0, 43200, 40000, 60.0, 1.0, 0, 540.0, 100, 1)"
        )
        conn.commit()
    finally:
        conn.close()

    sid = await sqlite_source(f"rel_src_{sfx}", db_path, schema=True)
    legacy_key = f"rel_legacy_teep_{sfx}"
    fixed_key = f"rel_fixed_teep_{sfx}"
    dims = [
        {"key": "factory_code", "label": "工厂", "column": "s.factory_code"},
        {"key": "object_id", "label": "产线", "column": "s.line_code"},
    ]
    try:
        async with SessionLocal() as session:
            m_legacy, _ = await create_metric(
                session,
                {
                    "key": legacy_key,
                    "name": "旧口径 TEEP",
                    "unit": "%",
                    "source_id": sid,
                    "table_name": "synth_line_production",
                    "calc_mode": "sql_template",
                    "sql_expression": "[多表模板] legacy",
                    "sql_template": LEGACY_DEFECTIVE_TEEP_SQL_TEMPLATE,
                    "date_column": "s.stat_date",
                    "dimensions": dims,
                },
            )
            m_fixed, _ = await create_metric(
                session,
                {
                    "key": fixed_key,
                    "name": "修正口径 TEEP",
                    "unit": "%",
                    "source_id": sid,
                    "table_name": "synth_line_production",
                    "calc_mode": "sql_template",
                    "sql_expression": "[多表模板] fixed",
                    "sql_template": ANSI_PORTABLE_TEEP_TEMPLATE,
                    "date_column": "s.stat_date",
                    "dimensions": dims,
                },
            )
            await session.commit()
            from app.db.models import DataSource

            ds = await session.get(DataSource, sid)
            assert ds is not None

            # A) Legacy defective metric EVEN WITHOUT reconcile_spec -> corroborated multi-row period_days -> HARD BLOCKED!
            rep_legacy = await reconcile_metric_periods(
                session,
                metric=m_legacy,
                source=ds,
                base_period="2026-12-01",
                target_period="2026-12-02",
                scope={"factory_code": "F01", "object_id": "L01"},
                as_of_date=date(2026, 12, 5),
            )
            assert rep_legacy.blocks_attribution is True
            assert rep_legacy.trust_level == "blocked_calc_error"
            assert rep_legacy.independently_verified is False
            assert "verified_row_multiplied_period_cap" in [b.code for b in rep_legacy.blockers]
            assert len(rep_legacy.issue_buckets["verified_calc_error"]) >= 1

            # B) Fixed metric WITHOUT independent check -> unverified_observational (NEVER verified_trusted!)
            rep_unverified = await reconcile_metric_periods(
                session,
                metric=m_fixed,
                source=ds,
                base_period="2026-12-01",
                target_period="2026-12-02",
                scope={"factory_code": "F01", "object_id": "L01"},
                as_of_date=date(2026, 12, 5),
            )
            assert rep_unverified.blocks_attribution is False
            assert rep_unverified.trust_level == "unverified_observational"
            assert rep_unverified.independently_verified is False
            assert any(w.code == "unverified_no_independent_check" for w in rep_unverified.warnings)

            # C) Fixed metric WITH independent expected verification -> verified_trusted!
            # D1: (1080 - 40)/1440 = 72.22%; D2: (1080 - 100)/1440 = 68.06%
            rep_verified = await reconcile_metric_periods(
                session,
                metric=m_fixed,
                source=ds,
                base_period="2026-12-01",
                target_period="2026-12-02",
                scope={"factory_code": "F01", "object_id": "L01"},
                as_of_date=date(2026, 12, 5),
                expected_values={"base": "72.22", "target": "68.06"},
                expected_source="independent_arithmetic",
            )
            assert rep_verified.blocks_attribution is False
            assert rep_verified.trust_level == "verified_trusted"
            assert rep_verified.independently_verified is True
            assert rep_verified.quality_status == "passed"
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(SemanticMetric).where(SemanticMetric.key.in_([legacy_key, fixed_key])))
            await session.commit()
        await drop_source(sid)


# ---------------------------------------------------------------------------
# 2. Persistent DB Idempotency, Concurrency & Crash Recovery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_core_persistent_db_idempotency_conflict_concurrency_and_lease_recovery() -> None:
    """Persistent monitoring_requests handles duplicate concurrency, 409 conflicts, and expired lease recovery."""
    sfx = uuid.uuid4().hex[:8]
    ikey = f"idem-persist-{sfx}"
    op = "monitoring.test.op"
    try:
        # 1) Concurrent race: 5 simultaneous claims with identical key -> exactly 1 wins!
        async def _try_claim() -> tuple[bool, str]:
            async with SessionLocal() as s:
                won, row = await claim_idempotent_request(
                    s,
                    actor="alice",
                    operation=op,
                    idempotency_key=ikey,
                    body_digest="digest_aaa",
                )
                return won, row.id

        results = await asyncio.gather(*[_try_claim() for _ in range(5)])
        winners = [r for r in results if r[0]]
        assert len(winners) == 1
        req_id = winners[0][1]

        # 2) Same key + different body digest -> 409 conflict
        async with SessionLocal() as s:
            with pytest.raises(MonitoringConflictError) as exc_info:
                await claim_idempotent_request(
                    s,
                    actor="alice",
                    operation=op,
                    idempotency_key=ikey,
                    body_digest="digest_DIFFERENT",
                )
            assert exc_info.value.code == "idempotency_conflict"

        # 3) Simulate service crash before completion (expire lease_until) -> next call re-claims cleanly!
        async with SessionLocal() as s:
            await s.execute(
                update(MonitoringRequest)
                .where(MonitoringRequest.id == req_id)
                .values(lease_until=utcnow() - timedelta(seconds=10))
            )
            await s.commit()

        async with SessionLocal() as s:
            reclaimed, row2 = await claim_idempotent_request(
                s,
                actor="alice",
                operation=op,
                idempotency_key=ikey,
                body_digest="digest_aaa",
            )
            assert reclaimed is True
            assert row2.id == req_id
            await complete_idempotent_request(
                s,
                req_id,
                status_code=201,
                response_payload={"watch_id": "w_123"},
                resource_ref="w_123",
            )

        # 4) After completion -> subsequent retries return persisted cached response without re-running
        async with SessionLocal() as s:
            won_after, row3 = await claim_idempotent_request(
                s,
                actor="alice",
                operation=op,
                idempotency_key=ikey,
                body_digest="digest_aaa",
            )
            assert won_after is False
            assert row3.state == "completed"
            assert row3.status_code == 201
            assert row3.response_payload == {"watch_id": "w_123"}
    finally:
        async with SessionLocal() as s:
            await s.execute(delete(MonitoringRequest).where(MonitoringRequest.idempotency_key == ikey))
            await s.commit()


# ---------------------------------------------------------------------------
# 3. Generic Rule Engine — All 10 Rule Capabilities & pp vs pct Distinction
# ---------------------------------------------------------------------------


def test_watches_generic_rule_engine_all_ten_capabilities_and_pp_vs_pct() -> None:
    """Verify all 10 monitoring rule capabilities, pp vs pct separation, tie-break, and zero future leakage."""
    # Build 8 weeks of clean daily history ending 2026-12-19
    start = date(2026, 10, 20)
    history: list[SeriesPoint] = []
    for i in range(62):
        d = start + timedelta(days=i)
        # Mondays (weekday=0) have values alternating 70.0, 72.0, 74.0 -> median = 72.0 (or 71.0 with even count)
        val = 72.0 + (0.5 if i % 2 == 0 else -0.5)
        history.append(SeriesPoint(period=d.isoformat(), value=val))

    # 1) Fixed threshold (lt / outside)
    r_fix = evaluate_observation_point(
        target_period="2026-12-20",
        target_value=68.0,
        history=history,
        baseline_config={"kind": "fixed_threshold"},
        rule_config={"direction": "down", "op": "lt", "threshold": 70.0, "consecutive": 1},
    )
    assert r_fix.triggered is True and r_fix.gate_status == "breached"

    # 2) Period-over-period: explicit pp vs pct distinction!
    # 72.0 -> 63.0 is -9.00 pp AND -12.50% relative!
    p_hist = [SeriesPoint("2026-12-19", 72.0)]
    r_pp = evaluate_observation_point(
        target_period="2026-12-20",
        target_value=63.0,
        history=p_hist,
        baseline_config={"kind": "period_over_period"},
        rule_config={"direction": "down", "change_unit": "pp", "drop_pp": 10.0, "consecutive": 1},
    )
    assert r_pp.delta_vs_expected == pytest.approx(-9.0)
    assert r_pp.pct_change_vs_expected == pytest.approx(-12.5)
    assert r_pp.triggered is False  # -9 pp does NOT exceed 10 pp threshold!

    r_pct = evaluate_observation_point(
        target_period="2026-12-20",
        target_value=63.0,
        history=p_hist,
        baseline_config={"kind": "period_over_period"},
        rule_config={"direction": "down", "change_unit": "pct", "drop_pct": 10.0, "consecutive": 1},
    )
    assert r_pct.triggered is True  # -12.5% DOES exceed 10% relative threshold!

    # 3) Same-weekday last week (lag=7) + consecutive N=2
    w_hist = [
        SeriesPoint("2026-12-12", 72.0),
        SeriesPoint("2026-12-13", 72.0),
        SeriesPoint("2026-12-19", 68.0),
    ]
    r_w1 = evaluate_observation_point(
        target_period="2026-12-19",
        target_value=68.0,
        history=w_hist,  # Note: target 12-19 itself is ignored by strict `p.period < target_period`!
        baseline_config={"kind": "same_weekday_prev_week"},
        rule_config={"direction": "down", "change_unit": "pp", "drop_pp": 3.0, "consecutive": 2},
        prev_consecutive_breach=0,
    )
    assert r_w1.raw_breached is True and r_w1.triggered is False and r_w1.gate_status == "warning"
    assert r_w1.consecutive_breach_count == 1

    r_w2 = evaluate_observation_point(
        target_period="2026-12-20",
        target_value=67.0,
        history=w_hist,
        baseline_config={"kind": "same_weekday_prev_week"},
        rule_config={"direction": "down", "change_unit": "pp", "drop_pp": 3.0, "consecutive": 2},
        prev_consecutive_breach=r_w1.consecutive_breach_count,
    )
    assert r_w2.triggered is True and r_w2.gate_status == "breached" and r_w2.consecutive_breach_count == 2

    # 4) YoY / same period comparison
    yoy_hist = [SeriesPoint("2025-12-21", 80.0)]  # 364 days before 2026-12-20
    r_yoy = evaluate_observation_point(
        target_period="2026-12-20",
        target_value=74.0,
        history=yoy_hist,
        baseline_config={"kind": "yoy_same_period"},
        rule_config={"direction": "down", "change_unit": "pp", "drop_pp": 5.0},
    )
    assert r_yoy.triggered is True and r_yoy.actual_base_period == "2025-12-21"

    # 5) Rolling statistical baseline (median + MAD robust z)
    r_roll = evaluate_observation_point(
        target_period="2026-12-21",
        target_value=60.0,
        history=history,
        baseline_config={"kind": "rolling_baseline", "lookback_periods": 14, "min_points": 7},
        rule_config={"direction": "down", "z_threshold": 3.0},
    )
    assert r_roll.triggered is True and r_roll.robust_z is not None and r_roll.robust_z < -3.0

    # 6) same_weekday_median where median (73.0) is NOT in history [70, 72, 74, 76]!
    # Two dates tied at distance 1.0 (72 and 74) -> tie-break MUST pick the most recent date!
    sw_hist = [
        SeriesPoint("2026-11-22", 70.0),  # Sun
        SeriesPoint("2026-11-29", 72.0),  # Sun (dist 1.0)
        SeriesPoint("2026-12-06", 74.0),  # Sun (dist 1.0, MORE RECENT!)
        SeriesPoint("2026-12-13", 76.0),  # Sun
    ]
    r_sw = evaluate_observation_point(
        target_period="2026-12-20",
        target_value=68.0,
        history=sw_hist,
        baseline_config={"kind": "same_weekday_median", "lookback_weeks": 8, "min_points": 4},
        rule_config={"direction": "down", "change_unit": "pp", "drop_pp": 3.0},
    )
    assert r_sw.expected_value == pytest.approx(73.0)
    assert r_sw.actual_base_period == "2026-12-06"  # Most recent tied period!
    assert r_sw.delta_vs_expected == pytest.approx(-5.0)
    assert r_sw.delta_vs_actual_base == pytest.approx(-6.0)
    assert r_sw.triggered is True

    # 7) Recovery threshold (2 consecutive periods within recover_pp=1.0)
    r_rec1 = evaluate_observation_point(
        target_period="2026-12-20",
        target_value=72.5,
        history=sw_hist,
        baseline_config={"kind": "same_weekday_median", "lookback_weeks": 8, "min_points": 4},
        rule_config={"direction": "down", "drop_pp": 3.0, "recover_pp": 1.0, "recover_periods": 2},
        has_active_incident=True,
        prev_consecutive_recover=0,
    )
    assert r_rec1.recovered is False and r_rec1.consecutive_recover_count == 1

    r_rec2 = evaluate_observation_point(
        target_period="2026-12-20",
        target_value=72.5,
        history=sw_hist,
        baseline_config={"kind": "same_weekday_median", "lookback_weeks": 8, "min_points": 4},
        rule_config={"direction": "down", "drop_pp": 3.0, "recover_pp": 1.0, "recover_periods": 2},
        has_active_incident=True,
        prev_consecutive_recover=1,
    )
    assert r_rec2.recovered is True and r_rec2.gate_status == "recovered"

    # 8) Missing data & Delayed data
    r_miss = evaluate_observation_point(
        target_period="2026-12-20",
        target_value=None,
        history=sw_hist,
        baseline_config={"kind": "same_weekday_median", "min_points": 4},
        rule_config={"direction": "down", "drop_pp": 3.0},
        has_active_incident=True,
        prev_consecutive_breach=2,
    )
    assert r_miss.gate_status == "missing_data"
    assert r_miss.triggered is False and r_miss.recovered is False
    assert r_miss.consecutive_breach_count == 2  # Preserved, never faked as normal!

    r_delay = evaluate_observation_point(
        target_period="2026-12-20",
        target_value=None,
        history=sw_hist,
        baseline_config={"kind": "same_weekday_median", "min_points": 4},
        rule_config={"direction": "down", "drop_pp": 3.0, "settlement_lag_hours": 2.0},
        as_of_dt=datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc),  # 18:00 CST >> 02:00 CST deadline!
        latest_data_period="2026-12-19",
    )
    assert r_delay.gate_status == "delayed_data"

    # 9) Policy validator rejects bad configs
    bad_issues = validate_policy_config(
        baseline_config={"kind": "unknown_kind"},
        rule_config={"direction": "sideways", "consecutive": 0},
        budget_config={"max_queries": 0},
    )
    assert len(bad_issues) >= 3


# ---------------------------------------------------------------------------
# 4. Watch Lifecycle REST API + Historical Replay Zero-Future-Leakage
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_watches_watch_lifecycle_api_and_replay_zero_future_leakage(tmp_path: Path, monkeypatch) -> None:
    """Full REST lifecycle (draft, edit, CAS 409, validate, versions, rollback, state, health) + replay anti-leakage."""
    sfx = uuid.uuid4().hex[:6]
    db_path = tmp_path / f"watch_60d_{sfx}.db"
    scen = build_60day_teep_watch_db(db_path)
    sid = await sqlite_source(f"watch_src_{sfx}", db_path, schema=True)
    mkey = f"watch_teep_{sfx}"
    watch_id = ""
    try:
        async with SessionLocal() as session:
            await create_metric(
                session,
                {
                    "key": mkey,
                    "name": "合成 TEEP 监控指标",
                    "unit": "%",
                    "source_id": sid,
                    "table_name": "synth_line_production",
                    "calc_mode": "sql_template",
                    "sql_expression": "[多表模板] synth_teep",
                    "sql_template": ANSI_PORTABLE_TEEP_TEMPLATE,
                    "date_column": "s.stat_date",
                    "dimensions": [
                        {"key": "factory_code", "label": "工厂", "column": "s.factory_code"},
                        {"key": "object_id", "label": "产线", "column": "s.line_code"},
                        {"key": "shift", "label": "班次", "column": "s.shift_code"},
                    ],
                },
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1) Create watch in draft state (Idempotency-Key persisted in DB!)
            create_body = {
                "name": "L01 TEEP 日度监控",
                "metric_key": mkey,
                "description": "连续两天低于上周同期 3pp 触发",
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
                    },
                    "budget": {"max_queries": 12, "max_depth": 2, "max_hops": 1, "max_seconds": 60, "max_llm_calls": 3},
                    "schedule": {"cron": "0 9 * * *"},
                },
            }
            r_cr = await client.post(
                "/api/monitoring/watches",
                json=create_body,
                headers={"Idempotency-Key": f"cr-w-{sfx}"},
            )
            assert r_cr.status_code == 201, r_cr.text
            w = r_cr.json()
            watch_id = w["id"]
            assert w["state"] == "draft"
            assert w["revision"] == 1

            # Duplicate Idempotency-Key returns same watch
            r_cr2 = await client.post(
                "/api/monitoring/watches",
                json=create_body,
                headers={"Idempotency-Key": f"cr-w-{sfx}"},
            )
            assert r_cr2.status_code == 201
            assert r_cr2.json()["id"] == watch_id

            # 2) Edit draft + CAS 409 check
            r_patch = await client.patch(
                f"/api/monitoring/watches/{watch_id}",
                json={"expected_revision": 1, "description": "已更新草稿说明"},
            )
            assert r_patch.status_code == 200
            assert r_patch.json()["revision"] == 2

            r_stale = await client.patch(
                f"/api/monitoring/watches/{watch_id}",
                json={"expected_revision": 1, "description": "过期修订"},
            )
            assert r_stale.status_code == 409

            # 3) Validate config (bad scope fails validation)
            r_val_bad = await client.post(
                f"/api/monitoring/watches/{watch_id}/validate",
                json={"config": {"scope": {"bad_dim": "X"}}},
            )
            assert r_val_bad.status_code == 200
            assert r_val_bad.json()["valid"] is False

            # 4) Save immutable versions v1 & v2
            r_v1 = await client.post(
                f"/api/monitoring/watches/{watch_id}/versions",
                json={"expected_revision": 2, "note": "初始版本 v1"},
                headers={"Idempotency-Key": f"v1-{sfx}"},
            )
            assert r_v1.status_code == 201, r_v1.text
            v1 = r_v1.json()
            assert v1["version"] == 1
            assert v1["definition_hash"]

            r_v2 = await client.post(
                f"/api/monitoring/watches/{watch_id}/versions",
                json={
                    "expected_revision": 3,
                    "config": {
                        "rule": {
                            "direction": "down",
                            "change_unit": "pp",
                            "drop_pp": 5.0,
                            "consecutive": 2,
                            "recover_pp": 1.0,
                            "recover_periods": 2,
                        }
                    },
                    "note": "调高阈值到 5pp",
                },
            )
            assert r_v2.status_code == 201
            assert r_v2.json()["version"] == 2

            # 5) Rollback to v1 -> mints immutable v3 preserving v1 & v2 history!
            r_rb = await client.post(
                f"/api/monitoring/watches/{watch_id}/rollback",
                json={"expected_revision": 4, "target_version": 1, "reason": "恢复 3pp 阈值"},
            )
            assert r_rb.status_code == 201
            v3 = r_rb.json()
            assert v3["version"] == 3
            assert v3["rolled_back_from_version"] == 1
            assert v3["rule"]["drop_pp"] == 3.0

            r_vers = await client.get(f"/api/monitoring/watches/{watch_id}/versions")
            assert len(r_vers.json()["items"]) == 3

            # 6) Historical Replay (read-only!) on 60-day window
            r_rep1 = await client.post(
                f"/api/monitoring/watches/{watch_id}/replay",
                json={
                    "version": 3,
                    "start_period": scen.eval_start,
                    "end_period": scen.eval_end,
                    "labeled_anomalies": [scen.drop_days[1], scen.drop_days[2], scen.escalation_day, scen.recurrence_days[1]],
                },
            )
            assert r_rep1.status_code == 200, r_rep1.text
            rep1 = r_rep1.json()
            assert rep1["read_only"] is True
            assert rep1["notifications_sent"] == 0
            assert rep1["total_checks"] == 60
            assert rep1["missing_data_count"] >= 1
            assert scen.drop_days[1] in rep1["triggered_dates"]
            assert scen.drop_days[2] in rep1["triggered_dates"]
            assert scen.escalation_day in rep1["triggered_dates"]
            assert rep1["recovery_count"] >= 1
            assert rep1["estimated_diagnosis_jobs"] >= 1
            assert len(rep1["consecutive_anomaly_spans"]) >= 1
            assert rep1["label_evaluation"]["recall"] == pytest.approx(1.0)

            # Verify watermark_period was NOT moved by replay!
            w_after_rep = (await client.get(f"/api/monitoring/watches/{watch_id}")).json()
            assert w_after_rep["watermark_period"] is None

            # 7) STRICT ZERO FUTURE DATA LEAKAGE TEST:
            # Mutate dates AFTER 2026-12-01 wildly (set output to 10.0) and replay up to 2026-12-01!
            cutoff = "2026-12-01"
            before_cutoff_1 = [d for d in rep1["daily_details"] if d["period"] <= cutoff]
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute("UPDATE synth_line_production SET actual_output = 10.0 WHERE stat_date > ?", (cutoff,))
                conn.commit()
            finally:
                conn.close()
            r_rep2 = await client.post(
                f"/api/monitoring/watches/{watch_id}/replay",
                json={"version": 3, "start_period": scen.eval_start, "end_period": cutoff},
            )
            assert r_rep2.status_code == 200
            assert r_rep2.json()["daily_details"] == before_cutoff_1

            # 8) State machine: draft -> active directly BLOCKED (422); draft -> shadow -> active -> paused -> archived
            r_bad_act = await client.post(
                f"/api/monitoring/watches/{watch_id}/state",
                json={"expected_revision": 5, "state": "active", "version": 3},
            )
            assert r_bad_act.status_code == 422

            r_sh = await client.post(
                f"/api/monitoring/watches/{watch_id}/state",
                json={"expected_revision": 5, "state": "shadow", "version": 3, "reason": "进入静默观察"},
            )
            assert r_sh.status_code == 200
            assert r_sh.json()["state"] == "shadow"
            assert r_sh.json()["next_check_at"] is not None

            # A day without observations must not be confused with a successful quiet check.
            monkeypatch.setattr("app.monitoring.store.utcnow", lambda: datetime(2027, 1, 2, 1, tzinfo=timezone.utc))
            refused = await client.post(
                f"/api/monitoring/watches/{watch_id}/state",
                json={"expected_revision": 6, "state": "active", "version": 3},
            )
            assert refused.status_code == 422 and refused.json()["code"] == "activation_not_ready"
            monkeypatch.setattr("app.monitoring.store.utcnow", lambda: datetime(2026, 11, 21, 1, tzinfo=timezone.utc))
            r_act = await client.post(
                f"/api/monitoring/watches/{watch_id}/state",
                json={"expected_revision": 6, "state": "active", "version": 3, "reason": "静默验收通过"},
            )
            assert r_act.status_code == 200
            assert r_act.json()["state"] == "active"
            assert r_act.json()["activation"]["period"] == "2026-11-20"

            r_pau = await client.post(
                f"/api/monitoring/watches/{watch_id}/state",
                json={"expected_revision": 7, "state": "paused", "reason": "人工暂停"},
            )
            assert r_pau.status_code == 200
            assert r_pau.json()["state"] == "paused"
            assert r_pau.json()["next_check_at"] is None

            r_health = await client.get(f"/api/monitoring/watches/{watch_id}/health")
            assert r_health.status_code == 200
            assert r_health.json()["healthy"] is True
            assert r_health.json()["definition_drifted"] is False

            r_arch = await client.post(
                f"/api/monitoring/watches/{watch_id}/state",
                json={"expected_revision": 8, "state": "archived"},
            )
            assert r_arch.status_code == 200
            assert r_arch.json()["state"] == "archived"
    finally:
        async with SessionLocal() as session:
            if watch_id:
                await session.execute(delete(MetricWatch).where(MetricWatch.id == watch_id))
            await session.execute(delete(SemanticMetric).where(SemanticMetric.key == mkey))
            await session.execute(delete(MonitoringRequest).where(MonitoringRequest.idempotency_key.in_([f"cr-w-{sfx}", f"v1-{sfx}"])))
            await session.commit()
        await drop_source(sid)


# ---------------------------------------------------------------------------
# 5. SQLite + PostgreSQL DDL Portability Check for All 6 Monitoring Tables
# ---------------------------------------------------------------------------


def test_monitoring_all_six_tables_compile_portably_for_sqlite_and_postgresql() -> None:
    """Verify all 6 new monitoring tables compile cleanly on both SQLite and PostgreSQL asyncpg dialect."""
    pg = _pg_dialect()
    lite = sqlite_dialect()
    table_names = [
        "monitoring_requests",
        "metric_watches",
        "metric_watch_versions",
        "metric_observations",
        "metric_incidents",
        "metric_incident_events",
    ]
    for tname in table_names:
        assert tname in Base.metadata.tables, f"Missing table {tname}"
        tbl = Base.metadata.tables[tname]
        pg_ddl = CreateTable(tbl).compile(dialect=pg).string
        lite_ddl = CreateTable(tbl).compile(dialect=lite).string
        assert "JSONB" not in pg_ddl
        assert "INTEGER" not in pg_ddl  # All integers automatically upgraded to BIGINT on PG
        assert 'COLLATE "C"' in pg_ddl
        assert "VARCHAR(" not in pg_ddl
        assert "CREATE TABLE" in lite_ddl
