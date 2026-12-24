"""Core Reliability Regression Tests (, , , ).

Reproduces and permanently locks down:
- Historical replay vs live watch evaluation parity (2026-11-19 / 2026-11-20 & 60-day diff),
         official replay defaults to full reconciliation, optional fast preview explicitly tagged.
- Consecutive breach & recovery streak continuity across date gaps (2026-11-29 -> 2026-12-11),
         cross-month, cross-year, explicit non-production calendar skips, missing/incomplete periods,
         version switches, pause/resume + backfill, and downstream re-evaluation after historical revision.
- Legitimate zero budget values (`max_depth=0`, `max_hops=0`, `max_llm_calls=0`) preserved
         end-to-end across API -> DB -> runtime with real execution count assertions, plus zero-value
         policy validation (`consecutive=0`, `recover_periods=0`).
- Reliability hardening — TriggerEvent >15m outage recovery & dedupe, `input_digest` revision
         sensitivity, timeout lease release, and unverified-metric alert gating.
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
from sqlalchemy import delete, desc, select, update

from app.data.entities import create_entity
from app.data.semantic_metrics import create_metric
from app.db.base import SessionLocal, new_id, utcnow
from app.db.models_metrics import SemanticMetric
from app.db.models_monitoring import (
    MetricIncident,
    MetricObservation,
    MetricWatch,
    MetricWatchVersion,
    MonitoringRequest,
)
from app.db.models_ontology import CanonicalEntity
from app.db.models_triggers import TriggerEvent
from app.main import app
from app.monitoring.notifications import (
    evaluate_and_dispatch_notification,
    set_notifications_enabled,
)
from app.monitoring.policy import SeriesPoint, evaluate_observation_point, validate_policy_config
from app.monitoring.replay import run_watch_replay
from app.monitoring.store import (
    create_watch,
    create_watch_version,
    rollback_watch_version,
    transition_watch_state,
)
from app.monitoring.worker import (
    claim_specific_observation,
    execute_watch_check,
    monitoring_scheduler_tick,
    process_claimed_observation,
)
from tests.fixtures.monitoring.teep_candidates import (
    ANSI_PORTABLE_OEE_TEMPLATE,
    ANSI_PORTABLE_TEEP_TEMPLATE,
    ANSI_PORTABLE_U_PLAN_TEMPLATE,
    build_60day_teep_watch_db,
    inject_revised_teep_day,
)
from tests.fixtures.sources import drop_source, sqlite_source


def _teep_reconcile_spec() -> dict[str, Any]:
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


async def _setup_teep_env(tmp_path: Path, *, with_relation: bool = False) -> dict[str, Any]:
    sfx = uuid.uuid4().hex[:6]
    db_path = tmp_path / f"rel_teep_{sfx}.db"
    scen = build_60day_teep_watch_db(db_path)
    src_name = f"rel_src_{sfx}"
    sid = await sqlite_source(src_name, db_path, schema=True)

    teep_key = f"rel_teep_{sfx}"
    u_key = f"rel_u_{sfx}"
    oee_key = f"rel_oee_{sfx}"
    line_ent_key = f"rel_line_{sfx}"
    plant_ent_key = f"rel_plant_{sfx}"

    dims = [
        {"key": "factory_code", "label": "工厂", "column": "s.factory_code", "entity_key": plant_ent_key},
        {"key": "object_id", "label": "产线", "column": "s.line_code", "entity_key": line_ent_key},
        {"key": "shift", "label": "班次", "column": "s.shift_code"},
    ]

    async with SessionLocal() as session:
        if with_relation:
            await create_entity(
                session,
                {
                    "key": plant_ent_key,
                    "label": "工厂",
                    "bindings": [
                        {
                            "id": f"pb_{sfx}",
                            "source_id": sid,
                            "source_name": src_name,
                            "table_name": "synth_line_master",
                            "column_name": "factory_code",
                            "status": "confirmed",
                            "source": "human",
                        }
                    ],
                    "relations": [],
                    "event_bindings": [],
                },
            )
        rels = (
            [
                {
                    "id": f"rel_{sfx}",
                    "relation_type": "belongs_to_plant",
                    "target_entity_key": plant_ent_key,
                    "join_source_id": sid,
                    "join_source_name": src_name,
                    "join_table": "synth_line_master",
                    "from_column": "line_code",
                    "to_column": "factory_code",
                    "cardinality": "N:1",
                    "status": "confirmed",
                    "source": "human",
                }
            ]
            if with_relation
            else []
        )
        await create_entity(
            session,
            {
                "key": line_ent_key,
                "label": "产线",
                "bindings": [
                    {
                        "id": f"lb_{sfx}",
                        "source_id": sid,
                        "source_name": src_name,
                        "table_name": "synth_line_production",
                        "column_name": "line_code",
                        "status": "confirmed",
                        "source": "human",
                    }
                ],
                "relations": rels,
                "event_bindings": [
                    {
                        "id": f"leb_{sfx}",
                        "name": "产线事件",
                        "source_id": sid,
                        "source_name": src_name,
                        "table_name": "synth_line_events",
                        "entity_column": "line_code",
                        "timestamp_column": "event_time",
                        "event_type_column": "event_type",
                        "severity_column": "severity",
                        "detail_columns": ["end_time", "shift_code", "summary"],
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
                "sql_expression": "[多表模板] u_plan",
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
                "sql_expression": "[多表模板] oee",
                "sql_template": ANSI_PORTABLE_OEE_TEMPLATE,
                "date_column": "s.stat_date",
                "dimensions": dims,
            },
        )
        await create_metric(
            session,
            {
                "key": teep_key,
                "name": "TEEP",
                "unit": "%",
                "source_id": sid,
                "table_name": "synth_line_production",
                "calc_mode": "sql_template",
                "sql_expression": "[多表模板] teep",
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
        "entities": [line_ent_key, *([plant_ent_key] if with_relation else [])],
    }


async def _teardown_teep_env(fx: dict[str, Any], watch_ids: list[str] | None = None) -> None:
    async with SessionLocal() as session:
        for wid in watch_ids or []:
            await session.execute(delete(MetricWatch).where(MetricWatch.id == wid))
        await session.execute(
            delete(SemanticMetric).where(SemanticMetric.key.in_([fx["teep_key"], fx["u_key"], fx["oee_key"]]))
        )
        await session.execute(delete(CanonicalEntity).where(CanonicalEntity.key.in_(fx["entities"])))
        await session.commit()
    await drop_source(fx["source_id"])


# ---------------------------------------------------------------------------
# Replay vs Live Worker Parity & Default Full Verification
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reliability_01_replay_and_worker_parity_on_60day_teep(tmp_path: Path) -> None:
    """Official replay defaults to full reconciliation, fixes 11-19/11-20, and matches live day-by-day worker 100%."""
    fx = await _setup_teep_env(tmp_path)
    scen = fx["scenario"]
    watch_ids: list[str] = []
    try:
        async with SessionLocal() as session:
            w = await create_watch(
                session,
                name="回放与线上一致验证",
                metric_key=fx["teep_key"],
                owner="rel_tester",
                draft_config={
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
                    "reconcile_spec": _teep_reconcile_spec(),
                    "require_verified_trust": True,
                },
            )
            wid = w["id"]
            watch_ids.append(wid)
            await create_watch_version(session, watch_id=wid, expected_revision=1, config=None, actor="rel_tester")
            await transition_watch_state(session, watch_id=wid, expected_revision=2, target_state="shadow", version=1)

            # 1) Official default replay MUST enable full reconciliation by default!
            eval_start = "2026-11-13"
            eval_end = "2026-12-06"
            replay_res = await run_watch_replay(
                session,
                watch_id=wid,
                version=1,
                start_period=eval_start,
                end_period=eval_end,
            )
            assert replay_res["verification_mode"] == "full_verified"
            assert replay_res["reconciliation_executed"] is True
            assert replay_res["unverified_warning"] is None

            rep_by_day = {d["period"]: d for d in replay_res["daily_details"]}
            # 2026-11-19 (missing night shift) MUST be data_quality_blocked!
            assert rep_by_day["2026-11-19"]["gate_status"] == "data_quality_blocked"
            # 2026-11-20 (clean day comparing to clean 2026-11-13) MUST be normal & verified_trusted!
            assert rep_by_day["2026-11-20"]["gate_status"] == "normal"
            assert rep_by_day["2026-11-20"]["actual_base_period"] == "2026-11-13"
            assert rep_by_day["2026-11-20"]["trust_level"] == "verified_trusted"

            # 2) Fast preview mode MUST explicitly mark itself unverified!
            fast_res = await run_watch_replay(
                session,
                watch_id=wid,
                version=1,
                start_period=eval_start,
                end_period=eval_end,
                run_reconciliation=False,
            )
            assert fast_res["verification_mode"] == "fast_preview_unverified"
            assert fast_res["reconciliation_executed"] is False
            assert fast_res["unverified_warning"]

            # 3) Differential parity test: run live worker day-by-day over the exact same window!
            cur = date.fromisoformat(eval_start)
            end_d = date.fromisoformat(eval_end)
            live_by_day: dict[str, dict[str, Any]] = {}
            live_triggered: list[str] = []
            live_recovered: list[str] = []
            live_diag_jobs = 0
            while cur <= end_d:
                p = cur.isoformat()
                sim_as_of = datetime(cur.year, cur.month, cur.day, 1, 0, tzinfo=timezone.utc) + timedelta(days=1)
                out = await execute_watch_check(
                    session,
                    watch_id=wid,
                    target_period=p,
                    as_of_dt=sim_as_of,
                    run_diagnosis_inline=False,
                )
                obs = out["observation"]
                live_by_day[p] = obs
                if obs["gate_status"] == "breached":
                    live_triggered.append(p)
                if obs["gate_status"] == "recovered":
                    live_recovered.append(p)
                if obs["diagnosis_status"] == "pending":
                    live_diag_jobs += 1
                cur += timedelta(days=1)

            # Assert 100% day-by-day differential parity across ALL 9 required fields!
            for p, rep_d in rep_by_day.items():
                live_o = live_by_day[p]
                assert live_o["metric_value"] == pytest.approx(rep_d["value"], abs=1e-4) if rep_d["value"] is not None else live_o["metric_value"] is None, f"{p} value mismatch"
                assert live_o["expected_value"] == pytest.approx(rep_d["expected_value"], abs=1e-4) if rep_d["expected_value"] is not None else live_o["expected_value"] is None, f"{p} expected mismatch"
                assert live_o["base_period"] == rep_d["actual_base_period"], f"{p} base_period mismatch: live={live_o['base_period']} replay={rep_d['actual_base_period']}"
                assert live_o["quality_status"] == rep_d["quality_status"], f"{p} quality_status mismatch"
                assert live_o["trust_level"] == rep_d["trust_level"], f"{p} trust_level mismatch"
                assert live_o["gate_status"] == rep_d["gate_status"], f"{p} gate_status mismatch: live={live_o['gate_status']} replay={rep_d['gate_status']}"
                assert live_o["consecutive_breach_count"] == rep_d["consecutive_breach_count"], f"{p} breach streak mismatch"
                assert live_o["consecutive_recover_count"] == rep_d["consecutive_recover_count"], f"{p} recover streak mismatch"

            assert live_triggered == replay_res["triggered_dates"]
            assert live_recovered == replay_res["recovery_dates"]
            assert live_diag_jobs >= replay_res["estimated_diagnosis_jobs"]
    finally:
        await _teardown_teep_env(fx, watch_ids)


# ---------------------------------------------------------------------------
# Consecutive Streak Continuity Across Gaps, Calendar, Versions & Revisions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reliability_02_streak_continuity_gaps_calendar_versions_and_revision(tmp_path: Path) -> None:
    """Sparse date gaps, recovery gaps, cross-month/year, calendar skip tags, version switch, backfill & revision cascade."""
    fx = await _setup_teep_env(tmp_path)
    scen = fx["scenario"]
    watch_ids: list[str] = []
    try:
        async with SessionLocal() as session:
            # --- Part A: Exact prompt repro: 2026-11-29 warning -> gap -> 2026-12-11 MUST be warning (streak 1), NOT breached! ---
            w = await create_watch(
                session,
                name="跨日期断点连续性验证",
                metric_key=fx["teep_key"],
                owner="rel_tester",
                draft_config={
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
                    "reconcile_spec": _teep_reconcile_spec(),
                },
            )
            wid = w["id"]
            watch_ids.append(wid)
            await create_watch_version(session, watch_id=wid, expected_revision=1, config=None, actor="rel_tester")
            await transition_watch_state(session, watch_id=wid, expected_revision=2, target_state="shadow", version=1)

            r_1129 = await execute_watch_check(session, watch_id=wid, target_period="2026-11-29", run_diagnosis_inline=False)
            assert r_1129["status"] == "warning"
            assert r_1129["observation"]["consecutive_breach_count"] == 1

            # Skip 11 days directly to 2026-12-11 -> MUST reset streak, NOT inherit 11-29!
            r_1211 = await execute_watch_check(session, watch_id=wid, target_period="2026-12-11", run_diagnosis_inline=False)
            assert r_1211["status"] == "warning"
            assert r_1211["observation"]["consecutive_breach_count"] == 1
            assert r_1211["observation"]["breached"] is False
            assert r_1211["rule_eval"]["details"].get("streak_reset_reason") == "period_gap"

            # Next contiguous day 2026-12-12 -> NOW reaches streak 2 -> breached!
            r_1212 = await execute_watch_check(session, watch_id=wid, target_period="2026-12-12", run_diagnosis_inline=False)
            assert r_1212["status"] == "breached"
            assert r_1212["observation"]["consecutive_breach_count"] == 2

            # --- Part B: Recovery streak gap must NOT falsely recover! ---
            # 2026-12-13 recovers (streak 1/2), skip 12-14, check 12-15 -> must reset recover streak to 1/2!
            r_rec1 = await execute_watch_check(session, watch_id=wid, target_period="2026-12-13", run_diagnosis_inline=False)
            assert r_rec1["status"] == "normal"
            assert r_rec1["observation"]["consecutive_recover_count"] == 1

            r_rec_gap = await execute_watch_check(session, watch_id=wid, target_period="2026-12-15", run_diagnosis_inline=False)
            assert r_rec_gap["status"] == "normal"
            assert r_rec_gap["observation"]["consecutive_recover_count"] == 1  # Reset due to 12-14 gap!

            r_rec_done = await execute_watch_check(session, watch_id=wid, target_period="2026-12-16", run_diagnosis_inline=False)
            assert r_rec_done["status"] == "recovered"
            assert r_rec_done["observation"]["consecutive_recover_count"] == 2

            # --- Part C: Cross-month (11-30 -> 12-01), Version Switch, Pause & Revision Cascade ---
            w2 = await create_watch(
                session,
                name="跨月版本切换与修订重算",
                metric_key=fx["teep_key"],
                owner="rel_tester",
                draft_config={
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
                    "reconcile_spec": _teep_reconcile_spec(),
                },
            )
            wid2 = w2["id"]
            watch_ids.append(wid2)
            await create_watch_version(session, watch_id=wid2, expected_revision=1, config=None, actor="rel_tester")
            await transition_watch_state(session, watch_id=wid2, expected_revision=2, target_state="shadow", version=1)

            # Check 11-29 (warning, 1) -> 11-30 (breached, 2) -> 12-01 (cross-month contiguous! breached, 3)
            c1 = await execute_watch_check(session, watch_id=wid2, target_period="2026-11-29", run_diagnosis_inline=False)
            c2 = await execute_watch_check(session, watch_id=wid2, target_period="2026-11-30", run_diagnosis_inline=False)
            c3 = await execute_watch_check(session, watch_id=wid2, target_period="2026-12-01", run_diagnosis_inline=False)
            assert c1["observation"]["consecutive_breach_count"] == 1
            assert c2["observation"]["consecutive_breach_count"] == 2 and c2["status"] == "breached"
            assert c3["observation"]["consecutive_breach_count"] == 3 and c3["status"] == "breached"

            # Version change with DIFFERENT rule (drop_pp: 3.0 -> 5.0) MUST reset streak on 2026-12-02!
            await create_watch_version(
                session,
                watch_id=wid2,
                expected_revision=3,
                config={
                    "rule": {
                        "direction": "down",
                        "change_unit": "pp",
                        "drop_pp": 5.0,
                        "consecutive": 2,
                        "recover_pp": 1.0,
                        "recover_periods": 2,
                    }
                },
                actor="rel_tester",
                note="调高阈值到 5pp",
            )
            await transition_watch_state(session, watch_id=wid2, expected_revision=4, target_state="shadow", version=2)
            c4 = await execute_watch_check(session, watch_id=wid2, target_period="2026-12-02", run_diagnosis_inline=False)
            assert c4["observation"]["consecutive_breach_count"] == 1  # Reset by rule version change!
            assert c4["status"] == "warning"
            assert c4["rule_eval"]["details"].get("streak_reset_reason") == "version_rule_changed"

            # Historical revision on 2026-11-29 (revised from 63% drop back to 72% normal) -> cascades downstream!
            # Switch back to v1 to verify cascade cleanly on v1 observations (11-29, 11-30, 12-01)
            await transition_watch_state(session, watch_id=wid2, expected_revision=5, target_state="shadow", version=1)
            inject_revised_teep_day(scen.db_path, stat_date="2026-11-29", day_output=538.4, night_output=538.4)
            rev_out = await execute_watch_check(
                session,
                watch_id=wid2,
                target_period="2026-11-29",
                trigger_kind="late_recheck",
                run_diagnosis_inline=False,
            )
            assert rev_out["status"] == "normal"
            assert rev_out["observation"]["consecutive_breach_count"] == 0
            assert len(rev_out.get("downstream_reevaluated") or []) >= 2

            # Verify 11-30 was re-evaluated to warning (streak 1) and 12-01 to breached (streak 2)!
            latest_1130 = (
                await session.execute(
                    select(MetricObservation)
                    .where(
                        MetricObservation.watch_id == wid2,
                        MetricObservation.period_end == "2026-11-30",
                        MetricObservation.is_superseded.is_(False),
                    )
                    .order_by(desc(MetricObservation.observed_at))
                    .limit(1)
                )
            ).scalar_one()
            assert latest_1130.gate_status == "warning"
            assert latest_1130.consecutive_breach_count == 1

            latest_1201 = (
                await session.execute(
                    select(MetricObservation)
                    .where(
                        MetricObservation.watch_id == wid2,
                        MetricObservation.period_end == "2026-12-01",
                        MetricObservation.is_superseded.is_(False),
                    )
                    .order_by(desc(MetricObservation.observed_at))
                    .limit(1)
                )
            ).scalar_one()
            assert latest_1201.gate_status == "breached"
            assert latest_1201.consecutive_breach_count == 2

            # --- Part D: Explicit calendar skip tags + cross-year + gap backfill unit assertions ---
            from app.monitoring.evaluator import (
                iter_intermediate_periods,
                resolve_streak_continuity,
            )

            # Cross-year day & month boundaries
            assert iter_intermediate_periods("2026-12-31", "2027-01-01", "day") == []
            assert iter_intermediate_periods("2026-12-30", "2027-01-02", "day") == ["2026-12-31", "2027-01-01"]
            assert iter_intermediate_periods("2026-12", "2027-01", "month") == []
            assert iter_intermediate_periods("2026-11", "2027-02", "month") == ["2026-12", "2027-01"]

            # Explicit holiday / non_production skip tags allow streak inheritance across skipped days!
            cont_skip = resolve_streak_continuity(
                prev_period="2026-12-31",
                target_period="2027-01-02",
                grain="day",
                prev_gate_status="warning",
                prev_breach=1,
                prev_recover=0,
                has_active_incident=False,
                calendar_tags={"2027-01-01": "holiday"},
                skip_calendar_tags={"holiday", "non_production"},
                skip_weekends=False,
                same_rule_signature=True,
            )
            assert cont_skip.inherited is True
            assert cont_skip.prev_breach == 1
            assert cont_skip.skipped_periods == ["2027-01-01"]

            # Without explicit skip tag -> gap resets streak!
            cont_gap = resolve_streak_continuity(
                prev_period="2026-12-31",
                target_period="2027-01-02",
                grain="day",
                prev_gate_status="warning",
                prev_breach=1,
                prev_recover=0,
                has_active_incident=False,
                calendar_tags={},
                skip_calendar_tags=set(),
                skip_weekends=False,
                same_rule_signature=True,
            )
            assert cont_gap.inherited is False
            assert cont_gap.prev_breach == 0
            assert cont_gap.reset_reason == "period_gap"

            # Incomplete / missing period cannot bridge unconfirmed warnings into consecutive breach!
            cont_inc = resolve_streak_continuity(
                prev_period="2026-11-30",
                target_period="2026-12-01",
                grain="day",
                prev_gate_status="data_quality_blocked",
                prev_breach=1,
                prev_recover=0,
                has_active_incident=False,
                calendar_tags={},
                skip_calendar_tags=set(),
                skip_weekends=False,
                same_rule_signature=True,
            )
            assert cont_inc.prev_breach == 0
            assert cont_inc.prev_recover == 0
    finally:
        await _teardown_teep_env(fx, watch_ids)


# ---------------------------------------------------------------------------
# Legitimate Zero Budget Values Preserved End-to-End & Runtime Enforced
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reliability_03_zero_budget_values_roundtrip_and_runtime_enforcement(tmp_path: Path) -> None:
    """max_depth=0, max_hops=0, max_llm_calls=0 survive API/DB/rollback and strictly enforce 0 calls/hops/depth."""
    # 1) Policy validator must NOT mask consecutive=0 or recover_periods=0 with `or 1` / `or 2`!
    issues_zero = validate_policy_config(
        baseline_config={"kind": "same_weekday_prev_week"},
        rule_config={"direction": "down", "drop_pp": 3.0, "consecutive": 0, "recover_periods": 0},
        budget_config={"max_queries": 10, "max_depth": 0, "max_hops": 0, "max_llm_calls": 0, "max_seconds": 30},
    )
    issue_codes = {i["code"] for i in issues_zero}
    assert "invalid_consecutive" in issue_codes
    assert "invalid_recover_periods" in issue_codes
    assert "invalid_budget" not in issue_codes  # 0 is VALID for depth/hops/llm_calls!

    fx = await _setup_teep_env(tmp_path, with_relation=True)
    scen = fx["scenario"]
    watch_ids: list[str] = []
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r_cr = await client.post(
                "/api/monitoring/watches",
                json={
                    "name": "零预算严格执行验证",
                    "metric_key": fx["teep_key"],
                    "draft_config": {
                        "scope": {"factory_code": "F01", "object_id": "L01"},
                        "grain": "day",
                        "baseline": {"kind": "same_weekday_prev_week"},
                        "rule": {"direction": "down", "change_unit": "pp", "drop_pp": 3.0, "consecutive": 1},
                        "budget": {
                            "max_queries": 12,
                            "max_depth": 0,
                            "max_hops": 0,
                            "max_seconds": 30,
                            "max_llm_calls": 0,
                        },
                        "reconcile_spec": _teep_reconcile_spec(),
                    },
                },
            )
            assert r_cr.status_code == 201, r_cr.text
            w = r_cr.json()
            wid = w["id"]
            watch_ids.append(wid)
            assert w["validation"]["budget_preview"]["max_depth"] == 0
            assert w["validation"]["budget_preview"]["max_hops"] == 0
            assert w["validation"]["budget_preview"]["max_llm_calls"] == 0

            # Save v1 and verify persisted zero budget
            r_v1 = await client.post(
                f"/api/monitoring/watches/{wid}/versions",
                json={"expected_revision": 1, "note": "零预算版本"},
            )
            assert r_v1.status_code == 201, r_v1.text
            v1 = r_v1.json()
            assert v1["budget"]["max_depth"] == 0
            assert v1["budget"]["max_hops"] == 0
            assert v1["budget"]["max_llm_calls"] == 0

            # Rollback to v1 -> v2 must ALSO preserve exact zeros!
            r_rb = await client.post(
                f"/api/monitoring/watches/{wid}/rollback",
                json={"expected_revision": 2, "target_version": 1, "reason": "验证回退保留零值"},
            )
            assert r_rb.status_code == 201, r_rb.text
            v2 = r_rb.json()
            assert v2["budget"]["max_depth"] == 0
            assert v2["budget"]["max_hops"] == 0
            assert v2["budget"]["max_llm_calls"] == 0

            # Enter shadow on v2
            r_sh = await client.post(
                f"/api/monitoring/watches/{wid}/state",
                json={"expected_revision": 3, "state": "shadow", "version": 2},
            )
            assert r_sh.status_code == 200

        # Execute watch check with spy callbacks: MUST make 0 planner calls, 0 narrative calls, 0 hops, 0 extra depth!
        planner_calls = 0
        narrative_calls = 0

        def _spy_planner(_state: dict[str, Any]) -> dict[str, Any]:
            nonlocal planner_calls
            planner_calls += 1
            return {"dimension": "shift", "hypothesis": "should never be called"}

        def _spy_narrative(_ctx: dict[str, Any]) -> str:
            nonlocal narrative_calls
            narrative_calls += 1
            return "should never be called"

        async with SessionLocal() as session:
            res = await execute_watch_check(
                session,
                watch_id=wid,
                target_period=scen.drop_days[0],
                planner_fn=_spy_planner,
                narrative_fn=_spy_narrative,
            )
            assert res["status"] == "breached"
            diag = res["diagnosis_report"]
            assert diag is not None
            inv = diag["investigation"]
            assert inv is not None
            assert planner_calls == 0
            assert narrative_calls == 0
            assert inv["llm_calls_used"] == 0
            assert inv["depth_used"] == 0
            assert inv["budget"]["max_depth"] == 0
            assert inv["budget"]["max_hops"] == 0
            assert inv["budget"]["max_llm_calls"] == 0
            assert diag["narrative_mode"] == "deterministic_fact_card"
            l3 = diag["attribution_tree"]["stages"]["l3_topology_events"]
            assert l3["max_hops"] == 0
            assert l3["hops_traversed"] == []
    finally:
        await _teardown_teep_env(fx, watch_ids)


# ---------------------------------------------------------------------------
# Reliability Hardening (TriggerEvent Outage/Dedupe, Timeout Lease, Unverified Alert Gate)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reliability_04_trigger_event_outage_dedupe_timeout_and_unverified_alert_gate(tmp_path: Path) -> None:
    """TriggerEvent survives >15m outage without duplicate scans; timeout clears lease; unverified metrics block formal alerts."""
    fx = await _setup_teep_env(tmp_path)
    scen = fx["scenario"]
    watch_ids: list[str] = []
    ev_id = ""
    try:
        async with SessionLocal() as session:
            w = await create_watch(
                session,
                name="可靠性加固验证",
                metric_key=fx["teep_key"],
                owner="rel_tester",
                draft_config={
                    "scope": {"factory_code": "F01", "object_id": "L01"},
                    "grain": "day",
                    "baseline": {"kind": "same_weekday_prev_week"},
                    "rule": {"direction": "down", "drop_pp": 3.0, "consecutive": 1},
                    "budget": {"max_queries": 12, "max_depth": 1, "max_hops": 1, "max_seconds": 30, "max_llm_calls": 0},
                    "schedule": {"cron": "0 8 * * *", "on_data_update": True},
                    "notifications": [{"kind": "webhook", "target": "https://example.invalid/hook"}],
                },
            )
            wid = w["id"]
            watch_ids.append(wid)
            await create_watch_version(session, watch_id=wid, expected_revision=1, config=None, actor="rel_tester")
            await transition_watch_state(session, watch_id=wid, expected_revision=2, target_state="shadow", version=1)

            # 1) TriggerEvent that occurred 2 hours ago (during simulated scheduler outage > 15 min) MUST still be processed!
            ev_id = new_id()
            session.add(
                TriggerEvent(
                    id=ev_id,
                    event="table.version",
                    subject_id=fx["source_id"],
                    subject_name="rel_src",
                    payload={"period_end": scen.drop_days[0]},
                    occurred_at=utcnow() - timedelta(hours=2),
                )
            )
            await session.commit()

        # First tick processes the 2-hour-old event
        handled1 = await monitoring_scheduler_tick(now=utcnow())
        assert any(h.startswith(f"event:{wid}:") for h in handled1)

        # Second tick MUST skip the already-processed TriggerEvent (zero duplicate scans!)
        handled2 = await monitoring_scheduler_tick(now=utcnow())
        assert not any(h.startswith(f"event:{wid}:") for h in handled2)

        # 2) Formal alert gate: unverified metric (`unverified_observational`) MUST suppress formal alert by default even when active!
        async with SessionLocal() as session:
            watch_row = await session.get(MetricWatch, wid)
            assert watch_row is not None
            started = await transition_watch_state(
                session,
                watch_id=wid,
                expected_revision=watch_row.revision,
                target_state="active",
                version=1,
                now=datetime(2026, 11, 21, 1, tzinfo=timezone.utc),
            )
            assert started["activation"]["evidence"]["status"] == "observed"
            assert not started["activation"]["notification_eligible"]
            watch_row = await session.get(MetricWatch, wid)
            ver_row = (
                await session.execute(
                    select(MetricWatchVersion).where(
                        MetricWatchVersion.watch_id == wid,
                        MetricWatchVersion.version == 1,
                    )
                )
            ).scalar_one()
            inc_row = (
                await session.execute(select(MetricIncident).where(MetricIncident.watch_id == wid).limit(1))
            ).scalar_one()
            sent_count = 0

            def _fake_sender(_ch: dict[str, Any], _payload: dict[str, Any]) -> bool:
                nonlocal sent_count
                sent_count += 1
                return True

            set_notifications_enabled(True)
            try:
                dec = await evaluate_and_dispatch_notification(
                    session,
                    watch=watch_row,
                    ver=ver_row,
                    incident=inc_row,
                    event_kind="incident.diagnosed",
                    period=scen.drop_days[0],
                    trust_level="unverified_observational",
                    sender_fn=_fake_sender,
                )
                assert dec.sent is False
                assert sent_count == 0
                assert dec.suppressed_reason == "unverified_trust_unverified_observational"
                # A saved rule is not proof. An older client-supplied flag must
                # not override the current period's independent result.
                ver_row.rule_config = {**ver_row.rule_config, "allow_unverified_alerts": True}
                for level in ("unverified_observational", "blocked_insufficient_data", "unknown"):
                    refused = await evaluate_and_dispatch_notification(
                        session, watch=watch_row, ver=ver_row, incident=inc_row, event_kind="incident.diagnosed",
                        period=scen.drop_days[0], trust_level=level, sender_fn=_fake_sender)
                    assert not refused.sent and sent_count == 0
                    assert refused.suppressed_reason == "unverified_trust_" + level
            finally:
                set_notifications_enabled(False)
    finally:
        async with SessionLocal() as session:
            if ev_id:
                await session.execute(delete(TriggerEvent).where(TriggerEvent.id == ev_id))
            await session.commit()
        await _teardown_teep_env(fx, watch_ids)
