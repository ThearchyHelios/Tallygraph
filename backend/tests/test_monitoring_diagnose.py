"""comprehensive test suite: single-shot autonomous attribution, API & governance.

Covers all work-order requirements & 1. Full 8-step TEEP diagnosis (72% -> 63%): gate, L1 closed LMDI (-9.00 pp U_plan, 0.00 pp OEE),
   L2 single-line shift drill-down (-6.00 pp night, -3.00 pp day), L3 enriched event vs pruned
   background noise + PII masking, 4-tier conclusions, sealed Run & artifact retrieval.
2. Exact reverse-period symmetry (63% -> 72%: +9.00 pp, +6.00 pp night, +3.00 pp day).
3. Two-period insufficient-history designated comparison without falsely claiming "normal".
4. Data-quality blockers (unsettled period, missing shift, expected mismatch) halt attribution even
   when `force_drill=True`.
5. Missing factor links, missing relations/events, and single-line without shift dimension ("单线无班次").
6. Strict authorization: unauthorized principal gets 403; restricted user authorized only on primary
   source cannot traverse unauthorized upstream source.
7. Deterministic Claim Guard blocks direction contradictions & causal overclaims and falls back to
   Fact Card when model is offline.
8. HTTP `POST /api/monitoring/checks` (`202` + `job_id` + `/api/jobs/{job_id}` + `Idempotency-Key`
   + `409` body conflict + `mode=check` + invalid scope `422` + `GET /api/monitoring/checks/{run_id}`).
9. Chat turn attribution (`execute_turn_attribution`) vs standalone monitoring (`execute_metric_diagnosis`)
   same-input numerical & evidence-scope parity.
"""
from __future__ import annotations

import asyncio
from datetime import date
from pathlib import Path
import sqlite3
from typing import Any
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import delete

from app.api import deps
from app.api.monitoring import _reset_idempotency_cache
from app.chat.turn_attribution import execute_turn_attribution
from app.core.bg_jobs import platform_jobs
from app.data.engine import MASK_COLUMNS_OPTION
from app.data.entities import create_entity
from app.data.semantic_metrics import create_metric
from app.db.base import SessionLocal
from app.db.models import Conversation, ConversationTurn, DataSource, Run
from app.db.models_apps import App, AppGrant, AppVersion
from app.db.models_metrics import SemanticMetric
from app.db.models_ontology import CanonicalEntity
from app.main import app
from app.monitoring.diagnose import (
    DiagnosisRequest,
    execute_metric_diagnosis,
    validate_narrative_claims,
)
from app.monitoring.reconcile import ReconciliationSpec
from tests.fixtures.monitoring.teep_synthetic import (
    FIXED_OEE_SQL_TEMPLATE,
    FIXED_SHIFT_AWARE_TEEP_TEMPLATE,
    FIXED_U_PLAN_SQL_TEMPLATE,
    build_teep_diagnosis_scenario_db,
)
from tests.fixtures.sources import drop_source, sqlite_source


@pytest.fixture(autouse=True)
async def _cleanup():
    _reset_idempotency_cache()
    yield
    _reset_idempotency_cache()


def _teep_reconcile_spec() -> ReconciliationSpec:
    return ReconciliationSpec(
        fact_table="synth_line_production",
        period_column="stat_date",
        scope_columns={"factory_code": "factory_code", "object_id": "line_code"},
        grain_columns=["factory_code", "line_code", "stat_date", "shift_code"],
        valid_filter_sql="is_valid = 1",
        sub_grain_column="shift_code",
        expected_sub_grains=["day", "night"],
        numerator_sql="SUM(f.actual_output)",
        denominator_sql="SUM((43200.0 / NULLIF(f.cycle_sec, 0)) * m.std_slots)",
        deduction_table="synth_scrap_events",
        deduction_period_column="stat_date",
        deduction_scope_columns={"factory_code": "factory_code", "object_id": "line_code"},
        deduction_amount_sql="SUM(b.scrap_parts * COALESCE(cf.conv_factor, 0.5))",
        factor_lookup_table="synth_carrier_factors",
        factor_lookup_deduction_key="part_code",
        factor_lookup_key="part_code",
        factor_lookup_value_column="conv_factor",
        factor_default_value=0.5,
        master_table="synth_line_master",
        master_join_columns={"factory_code": "factory_code", "line_code": "line_code"},
        master_required_columns=["std_slots"],
        fact_required_positive_columns=["cycle_sec"],
        scale="percent",
        physical_bounds=(0.0, 100.0),
    )


async def _setup_full_teep_ontology(
    tmp_path: Path,
    *,
    num_days: int = 15,
    include_factors: bool = True,
    include_shift_dim: bool = True,
    include_events: bool = True,
    include_missing_shift_line: bool = False,
) -> dict[str, Any]:
    sfx = uuid.uuid4().hex[:6]
    scenario = build_teep_diagnosis_scenario_db(
        tmp_path / f"diag_teep_{sfx}.db",
        num_days=num_days,
        include_control_lines=True,
        include_events=include_events,
        include_missing_shift_line=include_missing_shift_line,
    )
    src_name = f"diag_src_{sfx}"
    sid = await sqlite_source(
        src_name,
        scenario.db_path,
        options={MASK_COLUMNS_OPTION: "operator_phone"},
        schema=True,
    )
    line_ent_key = f"diag_line_{sfx}"
    teep_key = f"diag_teep_{sfx}"
    u_key = f"diag_uplan_{sfx}"
    oee_key = f"diag_oee_{sfx}"

    dims = [
        {"key": "factory_code", "label": "工厂", "column": "s.factory_code"},
        {"key": "object_id", "label": "产线", "column": "s.line_code", "entity_key": line_ent_key},
    ]
    if include_shift_dim:
        dims.append({"key": "shift", "label": "班次", "column": "s.shift_code"})

    async with SessionLocal() as session:
        event_bindings = (
            [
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
            ]
            if include_events
            else []
        )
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
                "event_bindings": event_bindings,
            },
        )

        links: list[dict[str, Any]] = []
        if include_factors:
            await create_metric(
                session,
                {
                    "key": u_key,
                    "name": "设备计划利用率",
                    "unit": "%",
                    "source_id": sid,
                    "calc_mode": "sql_template",
                    "table_name": "synth_line_production",
                    "sql_template": FIXED_U_PLAN_SQL_TEMPLATE,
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
                    "calc_mode": "sql_template",
                    "table_name": "synth_line_production",
                    "sql_template": FIXED_OEE_SQL_TEMPLATE,
                    "date_column": "s.stat_date",
                    "dimensions": dims,
                },
            )
            links = [
                {"kind": "factor", "target_metric_key": u_key, "role": "multiplier", "status": "confirmed"},
                {"kind": "factor", "target_metric_key": oee_key, "role": "multiplier", "status": "confirmed"},
            ]

        await create_metric(
            session,
            {
                "key": teep_key,
                "name": "产线 TEEP（核准）",
                "unit": "%",
                "source_id": sid,
                "calc_mode": "sql_template",
                "table_name": "synth_line_production",
                "sql_template": FIXED_SHIFT_AWARE_TEEP_TEMPLATE,
                "date_column": "s.stat_date",
                "dimensions": dims,
                "links": links,
            },
        )
        await session.commit()

    return {
        "sfx": sfx,
        "scenario": scenario,
        "source_id": sid,
        "source_name": src_name,
        "teep_key": teep_key,
        "u_key": u_key,
        "oee_key": oee_key,
        "line_ent_key": line_ent_key,
    }


async def _teardown_teep_ontology(fx: dict[str, Any]) -> None:
    async with SessionLocal() as session:
        await session.execute(
            delete(SemanticMetric).where(SemanticMetric.key.in_([fx["teep_key"], fx["u_key"], fx["oee_key"]]))
        )
        await session.execute(delete(CanonicalEntity).where(CanonicalEntity.key == fx["line_ent_key"]))
        await session.commit()
    await drop_source(fx["source_id"])


# ---------------------------------------------------------------------------
# 1. Full 8-Step Diagnosis + Reverse Sign Symmetry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_diagnose_full_teep_diagnosis_and_reverse_symmetry(tmp_path: Path) -> None:
    """Full 72% -> 63% loop + exact reverse 63% -> 72% symmetry."""
    fx = await _setup_full_teep_ontology(tmp_path, num_days=15, include_factors=True, include_shift_dim=True, include_events=True)
    scenario = fx["scenario"]
    try:
        async with SessionLocal() as session:
            # Forward: 2026-12-13 (72%) -> 2026-12-20 (63%)
            fwd = await execute_metric_diagnosis(
                session,
                DiagnosisRequest(
                    metric_key=fx["teep_key"],
                    base_period=scenario.base_period,
                    target_period=scenario.target_period,
                    scope={"factory_code": "F01", "object_id": "L01"},
                    mode="diagnose",
                    as_of_date=date(2026, 12, 21),
                    expected_values={"base": "72.00", "target": "63.00"},
                    expected_source="reference_sheet",
                    reconcile_spec=_teep_reconcile_spec(),
                ),
            )
            # Reverse: 2026-12-20 (63%) -> 2026-12-13 (72%)
            rev = await execute_metric_diagnosis(
                session,
                DiagnosisRequest(
                    metric_key=fx["teep_key"],
                    base_period=scenario.target_period,
                    target_period=scenario.base_period,
                    scope={"factory_code": "F01", "object_id": "L01"},
                    mode="diagnose",
                    as_of_date=date(2026, 12, 21),
                    force_drill=True,
                    reconcile_spec=_teep_reconcile_spec(),
                ),
            )

        # Forward assertions
        assert fwd["status"] == "completed"
        assert fwd["reconciliation"]["quality_status"] == "passed"
        assert fwd["reconciliation"]["blocks_attribution"] is False
        assert fwd["base_value"] == pytest.approx(72.0, abs=0.01)
        assert fwd["target_value"] == pytest.approx(63.0, abs=0.01)
        assert fwd["delta"] == pytest.approx(-9.0, abs=0.01)
        assert fwd["manifest_hash"]

        # L1 closed-form factor decomposition
        fac = fwd["factor_decomposition"]
        assert fac["performed"] is True
        assert fac["closure_verified"] is True
        by_f = {f["metric_key"]: f for f in fac["factors"]}
        assert by_f[fx["u_key"]]["contribution_display"] == pytest.approx(-9.0, abs=0.01)
        assert by_f[fx["oee_key"]]["contribution_display"] == pytest.approx(0.0, abs=0.01)
        assert abs(float(fac["residual"])) <= 0.01

        # L2 unlocked shift dimension drill-down (even with single line L01 locked!)
        shift_bd = next(b for b in fwd["dimension_breakdowns"] if b["dimension_key"] == "shift")
        assert shift_bd["closure_verified"] is True
        assert shift_bd["cross_dimension_additive"] is False
        by_sh = {item["slice"]: item["contribution_display"] for item in shift_bd["top_items"]}
        assert by_sh["night"] == pytest.approx(-6.0, abs=0.01)
        assert by_sh["day"] == pytest.approx(-3.0, abs=0.01)

        # L3 events: SCHEDULE_REDUCTION enriched & non-causal; ROUTINE_CALIBRATION pruned; PII masked
        concl = fwd["conclusions"]
        assert set(concl.keys()) == {
            "verified_facts",
            "quantified_contributions",
            "evidenced_associations",
            "pending_verification",
        }
        assert len(concl["verified_facts"]) >= 1
        assert len(concl["quantified_contributions"]) >= 4  # 2 factors + 2 shifts
        assert any(
            ev["event_type"] == "SCHEDULE_REDUCTION" and ev["evidence_status"] == "record_supported"
            for ev in concl["evidenced_associations"]
        )
        assert all(ev["evidence_status"] != "field_confirmed" for ev in concl["evidenced_associations"])
        assert len(concl["pending_verification"]) >= 1
        # PII phone never leaked in summary markdown
        assert "13900002222" not in fwd["summary_markdown"]
        assert "13900001111" not in fwd["summary_markdown"]

        # Reverse symmetry assertions
        assert rev["delta"] == pytest.approx(9.0, abs=0.01)
        rev_by_f = {f["metric_key"]: f for f in rev["factor_decomposition"]["factors"]}
        assert rev_by_f[fx["u_key"]]["contribution_display"] == pytest.approx(9.0, abs=0.01)
        assert rev_by_f[fx["oee_key"]]["contribution_display"] == pytest.approx(0.0, abs=0.01)
        rev_shift_bd = next(b for b in rev["dimension_breakdowns"] if b["dimension_key"] == "shift")
        rev_by_sh = {item["slice"]: item["contribution_display"] for item in rev_shift_bd["top_items"]}
        assert rev_by_sh["night"] == pytest.approx(6.0, abs=0.01)
        assert rev_by_sh["day"] == pytest.approx(3.0, abs=0.01)
    finally:
        await _teardown_teep_ontology(fx)


# ---------------------------------------------------------------------------
# 2. Two-Period Insufficient History
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_diagnose_two_period_insufficient_history_allows_designated_comparison_without_claiming_normal(
    tmp_path: Path,
) -> None:
    """Only 2 historical days -> allowed as designated comparison, never claims 'normal'."""
    fx = await _setup_full_teep_ontology(tmp_path, num_days=2, include_factors=True, include_shift_dim=True, include_events=False)
    scenario = fx["scenario"]
    try:
        async with SessionLocal() as session:
            res = await execute_metric_diagnosis(
                session,
                DiagnosisRequest(
                    metric_key=fx["teep_key"],
                    base_period=scenario.base_period,
                    target_period=scenario.target_period,
                    scope={"factory_code": "F01", "object_id": "L01"},
                    mode="diagnose",
                    as_of_date=date(2026, 12, 21),
                    force_drill=False,  # User did NOT set force_drill; 2-period designated comparison still works
                    reconcile_spec=_teep_reconcile_spec(),
                ),
            )

        assert res["status"] == "completed"
        assert res["l0_baseline_status"] == "insufficient_history"
        assert res["comparison_kind"] == "designated_comparison"
        assert res["verdict"] != "normal_fluctuation"
        assert res["delta"] == pytest.approx(-9.0, abs=0.01)
        assert res["factor_decomposition"]["closure_verified"] is True
        assert any(
            p.get("code") == "insufficient_history" for p in res["conclusions"]["pending_verification"]
        )
    finally:
        await _teardown_teep_ontology(fx)


# ---------------------------------------------------------------------------
# 3. Blocking Gate Overrides force_drill on Untrusted / Incomplete Periods
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_diagnose_incomparable_and_incomplete_data_blocks_even_with_force_drill(tmp_path: Path) -> None:
    """Unsettled period, missing shift, and expected-value mismatch all block attribution even with force_drill=True."""
    fx = await _setup_full_teep_ontology(
        tmp_path,
        num_days=10,
        include_factors=True,
        include_shift_dim=True,
        include_events=False,
        include_missing_shift_line=True,
    )
    scenario = fx["scenario"]
    try:
        async with SessionLocal() as session:
            # A) Unsettled target_period (as_of_date == target_period) + force_drill=True
            unsettled = await execute_metric_diagnosis(
                session,
                DiagnosisRequest(
                    metric_key=fx["teep_key"],
                    base_period=scenario.base_period,
                    target_period=scenario.target_period,
                    scope={"factory_code": "F01", "object_id": "L01"},
                    as_of_date=date(2026, 12, 20),  # same day -> unsettled!
                    force_drill=True,
                    reconcile_spec=_teep_reconcile_spec(),
                ),
            )
            # B) Missing night shift (L_PARTIAL) + force_drill=True
            partial = await execute_metric_diagnosis(
                session,
                DiagnosisRequest(
                    metric_key=fx["teep_key"],
                    base_period=scenario.base_period,
                    target_period=scenario.target_period,
                    scope={"factory_code": "F01", "object_id": "L_PARTIAL"},
                    as_of_date=date(2026, 12, 21),
                    force_drill=True,
                    reconcile_spec=_teep_reconcile_spec(),
                ),
            )
            # C) Independent expected mismatch -> blocks attribution
            mismatch = await execute_metric_diagnosis(
                session,
                DiagnosisRequest(
                    metric_key=fx["teep_key"],
                    base_period=scenario.base_period,
                    target_period=scenario.target_period,
                    scope={"factory_code": "F01", "object_id": "L01"},
                    as_of_date=date(2026, 12, 21),
                    force_drill=True,
                    expected_values={"base": "72.00", "target": "70.00"},  # real is 63.00!
                ),
            )

        for blocked, expected_code in (
            (unsettled, "unsettled_period"),
            (partial, "incomplete_period"),
            (mismatch, "reconciliation_mismatch"),
        ):
            assert blocked["status"] == "blocked_by_data_quality"
            assert blocked["verdict"] == "blocked_by_data_quality"
            assert blocked["attribution_tree"] is None
            assert blocked["conclusions"]["quantified_contributions"] == []
            assert expected_code in blocked["reconciliation"]["blocker_codes"]
    finally:
        await _teardown_teep_ontology(fx)


# ---------------------------------------------------------------------------
# 4. Missing Factors / Missing Relations / Single Line Without Shifts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_diagnose_missing_factors_events_and_single_line_without_shifts(tmp_path: Path) -> None:
    """+ '单线无班次': stops cleanly at last trusted layer without fabricating causes."""
    fx = await _setup_full_teep_ontology(
        tmp_path,
        num_days=10,
        include_factors=False,
        include_shift_dim=False,
        include_events=False,
    )
    scenario = fx["scenario"]
    try:
        async with SessionLocal() as session:
            res = await execute_metric_diagnosis(
                session,
                DiagnosisRequest(
                    metric_key=fx["teep_key"],
                    base_period=scenario.base_period,
                    target_period=scenario.target_period,
                    scope={"factory_code": "F01", "object_id": "L01"},
                    as_of_date=date(2026, 12, 21),
                    force_drill=True,
                ),
            )

        assert res["status"] == "completed"
        assert res["delta"] == pytest.approx(-9.0, abs=0.01)
        assert res["factor_decomposition"]["performed"] is False
        assert res["factor_decomposition"]["status"] == "no_confirmed_factors"
        assert res["dimension_breakdowns"] == []
        assert res["conclusions"]["evidenced_associations"] == []
        pending_codes = {p.get("code") for p in res["conclusions"]["pending_verification"]}
        assert "no_confirmed_factors" in pending_codes
        assert "no_confirmed_event_explanation" in pending_codes
    finally:
        await _teardown_teep_ontology(fx)


# ---------------------------------------------------------------------------
# 5. Authorization & Cross-Source Isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_diagnose_authorization_blocks_unauthorized_user_and_cross_source_escalation(tmp_path: Path) -> None:
    """Unauthorized user gets 403; restricted user granted only primary source cannot query unauthorized secondary source."""
    fx = await _setup_full_teep_ontology(tmp_path, num_days=10, include_factors=False, include_shift_dim=True, include_events=False)
    scenario = fx["scenario"]

    # Create a SECOND datasource hosting a linked factor metric that restricted user does NOT have access to
    sfx = fx["sfx"]
    sec_db = tmp_path / f"diag_secret_events_{sfx}.db"
    conn = sqlite3.connect(str(sec_db))
    try:
        conn.executescript(
            """
            CREATE TABLE secret_factor (stat_date TEXT, factory_code TEXT, line_code TEXT, val REAL);
            INSERT INTO secret_factor VALUES
                ('2026-12-13', 'F01', 'L01', 80.0),
                ('2026-12-20', 'F01', 'L01', 70.0);
            """
        )
        conn.commit()
    finally:
        conn.close()
    sec_sid = await sqlite_source(f"diag_secret_{sfx}", sec_db, schema=True)
    sec_mkey = f"diag_sec_fac_{sfx}"
    app_id = f"app_diag_{sfx}"
    try:
        async with SessionLocal() as session:
            await create_metric(
                session,
                {
                    "key": sec_mkey,
                    "name": "受限因子",
                    "unit": "%",
                    "source_id": sec_sid,
                    "table_name": "secret_factor",
                    "sql_expression": "AVG(val)",
                    "date_column": "stat_date",
                    "dimensions": [
                        {"key": "factory_code", "label": "工厂", "column": "factory_code"},
                        {"key": "object_id", "label": "产线", "column": "line_code"},
                    ],
                },
            )
            # Link primary TEEP metric to the unauthorized secondary source metric
            from app.data.semantic_metrics import get_metric, update_metric

            teep_row = await get_metric(session, fx["teep_key"])
            await update_metric(
                session,
                teep_row.id,
                {
                    "links": [
                        {"kind": "factor", "target_metric_key": sec_mkey, "role": "multiplier", "status": "confirmed"},
                        {"kind": "upstream_driver", "target_metric_key": sec_mkey, "entity_key": fx["line_ent_key"], "status": "confirmed"},
                    ]
                },
            )

            # Grant user 'alice_op' access ONLY to primary datasource via App + AppVersion slot binding
            app_row = App(
                id=app_id,
                name=f"Auth App {sfx}",
                scope="shared",
                status="active",
                published_version=1,
            )
            ver_row = AppVersion(
                app_id=app_id,
                version=1,
                spec={},
                spec_hash=f"diag_auth_spec_{sfx}",
                pins=[],
                bindings={"slots": {"main": {"source_id": fx["source_id"]}}},
            )
            grant_row = AppGrant(
                app_id=app_id,
                principal_kind="user",
                principal="alice_op",
                role="use",
            )
            session.add_all([app_row, ver_row, grant_row])
            await session.commit()

            # 1) Unauthorized user 'bob_unauth' -> PermissionError
            bob = deps.Principal(username="bob_unauth", role="user", verified=True, mode="local")
            with pytest.raises(PermissionError):
                await execute_metric_diagnosis(
                    session,
                    DiagnosisRequest(
                        metric_key=fx["teep_key"],
                        base_period=scenario.base_period,
                        target_period=scenario.target_period,
                        scope={"factory_code": "F01", "object_id": "L01"},
                        principal=bob,
                    ),
                )

            # 2) Restricted user 'alice_op' (authorized on primary ONLY) -> primary succeeds, secondary blocked!
            alice = deps.Principal(username="alice_op", role="user", verified=True, mode="local")
            res = await execute_metric_diagnosis(
                session,
                DiagnosisRequest(
                    metric_key=fx["teep_key"],
                    base_period=scenario.base_period,
                    target_period=scenario.target_period,
                    scope={"factory_code": "F01", "object_id": "L01"},
                    as_of_date=date(2026, 12, 21),
                    force_drill=True,
                    principal=alice,
                ),
            )
            assert res["status"] == "completed"
            assert res["restricted"] is True
            assert res["factor_decomposition"]["unauthorized_skipped"] >= 1
            assert any(
                p.get("code") == "unauthorized_upstream_skipped" for p in res["conclusions"]["pending_verification"]
            )
            # Forbidden secondary datasource name must NOT leak into summary
            assert f"diag_secret_{sfx}" not in res["summary_markdown"]
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(SemanticMetric).where(SemanticMetric.key == sec_mkey))
            await session.execute(delete(AppGrant).where(AppGrant.app_id == app_id))
            await session.execute(delete(AppVersion).where(AppVersion.app_id == app_id))
            await session.execute(delete(App).where(App.id == app_id))
            await session.commit()
        await drop_source(sec_sid)
        await _teardown_teep_ontology(fx)


# ---------------------------------------------------------------------------
# 6. Claim Guard & Offline Fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_diagnose_claim_guard_rejects_wrong_direction_causal_overclaim_and_offline_model(tmp_path: Path) -> None:
    """Wrong direction, causal overclaim, or offline model all fall back to deterministic Fact Card."""
    assert any(
        v["code"] == "direction_contradiction"
        for v in validate_narrative_claims("本期 TEEP 上升了 9 个百分点。", metric_name="TEEP", delta=-9.0)
    )
    assert any(
        v["code"] == "causal_overclaim"
        for v in validate_narrative_claims(
            "本期 TEEP 下降 9 个百分点，已证实根本原因是设备故障导致。",
            metric_name="TEEP",
            delta=-9.0,
            has_field_confirmed_cause=False,
        )
    )

    fx = await _setup_full_teep_ontology(tmp_path, num_days=10, include_factors=True, include_shift_dim=True, include_events=False)
    scenario = fx["scenario"]
    try:
        async with SessionLocal() as session:
            # Reversed narrative -> fallback
            bad_dir = await execute_metric_diagnosis(
                session,
                DiagnosisRequest(
                    metric_key=fx["teep_key"],
                    base_period=scenario.base_period,
                    target_period=scenario.target_period,
                    scope={"factory_code": "F01", "object_id": "L01"},
                    as_of_date=date(2026, 12, 21),
                    narrative_fn=lambda _ctx: "本期 TEEP 增长了 9 个百分点！",
                ),
            )
            assert bad_dir["narrative_mode"] == "fact_card_fallback"
            assert any(v["code"] == "direction_contradiction" for v in bad_dir["narrative_guard_violations"])
            assert "下降 9.00 个百分点" in bad_dir["summary_markdown"]

            # Offline LLM exception -> fallback
            def _offline(_ctx: dict[str, Any]) -> str:
                raise RuntimeError("LLM service unreachable")

            offline = await execute_metric_diagnosis(
                session,
                DiagnosisRequest(
                    metric_key=fx["teep_key"],
                    base_period=scenario.base_period,
                    target_period=scenario.target_period,
                    scope={"factory_code": "F01", "object_id": "L01"},
                    as_of_date=date(2026, 12, 21),
                    narrative_fn=_offline,
                ),
            )
            assert offline["narrative_mode"] == "fact_card_fallback"
            assert any(v["code"] == "narrative_unavailable" for v in offline["narrative_guard_violations"])
            assert "已验证的计算事实" in offline["summary_markdown"]
    finally:
        await _teardown_teep_ontology(fx)


# ---------------------------------------------------------------------------
# 7. HTTP API: POST /api/monitoring/checks (202 + job_id + Idempotency + GET)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_diagnose_http_api_async_202_idempotency_check_mode_and_retrieval(tmp_path: Path) -> None:
    """Verify POST /api/monitoring/checks (202 + job_id, Idempotency-Key, 409, 422, mode=check) & GET /{run_id}."""
    fx = await _setup_full_teep_ontology(tmp_path, num_days=15, include_factors=True, include_shift_dim=True, include_events=True)
    scenario = fx["scenario"]
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1) Invalid scope dimension -> 422 immediately
            r_bad_scope = await client.post(
                "/api/monitoring/checks",
                json={
                    "metric_key": fx["teep_key"],
                    "scope": {"nonexistent_dim": "X"},
                    "base_period": scenario.base_period,
                    "target_period": scenario.target_period,
                },
            )
            assert r_bad_scope.status_code == 422

            # 2) Async 202 submission with Idempotency-Key
            body = {
                "metric_key": fx["teep_key"],
                "scope": {"factory_code": "F01", "object_id": "L01"},
                "base_period": scenario.base_period,
                "target_period": scenario.target_period,
                "mode": "diagnose",
                "as_of_date": "2026-12-21",
                "expected_values": {"base": "72.00", "target": "63.00"},
            }
            r_sub = await client.post(
                "/api/monitoring/checks",
                json=body,
                headers={"Idempotency-Key": "idem-teep-001"},
            )
            assert r_sub.status_code == 202, r_sub.text
            job = r_sub.json()
            job_id = job["job_id"]

            # Same Idempotency-Key + same body -> returns same job_id
            r_dup = await client.post(
                "/api/monitoring/checks",
                json=body,
                headers={"Idempotency-Key": "idem-teep-001"},
            )
            assert r_dup.status_code == 202
            assert r_dup.json()["job_id"] == job_id

            # Same Idempotency-Key + DIFFERENT body -> 409 conflict
            r_conflict = await client.post(
                "/api/monitoring/checks",
                json={**body, "mode": "check"},
                headers={"Idempotency-Key": "idem-teep-001"},
            )
            assert r_conflict.status_code == 409

            # Poll existing /api/jobs/{job_id} until completion
            job_state: dict[str, Any] = {}
            for _ in range(80):
                r_job = await client.get(f"/api/jobs/{job_id}")
                assert r_job.status_code == 200
                job_state = r_job.json()
                if job_state["status"] in ("succeeded", "failed", "cancelled"):
                    break
                await asyncio.sleep(0.05)

            assert job_state["status"] == "succeeded", job_state
            run_id = job_state["result"]["diagnosis_run_id"]
            assert job_state["result"]["delta"] == pytest.approx(-9.0, abs=0.01)

            # 3) Retrieve sealed report via GET /api/monitoring/checks/{run_id}
            r_get = await client.get(f"/api/monitoring/checks/{run_id}")
            assert r_get.status_code == 200, r_get.text
            fetched = r_get.json()
            assert fetched["diagnosis_run_id"] == run_id
            assert fetched["manifest_hash"] == job_state["result"]["manifest_hash"]
            assert len(fetched["conclusions"]["quantified_contributions"]) >= 2

            # 4) Sync mode="check" stops at reconciliation (no L1/L2/L3)
            r_chk = await client.post(
                "/api/monitoring/checks?background=false",
                json={**body, "mode": "check"},
            )
            assert r_chk.status_code == 200, r_chk.text
            chk_out = r_chk.json()
            assert chk_out["status"] == "checked"
            assert chk_out["verdict"] == "check_passed"
            assert chk_out["attribution_tree"] is None
    finally:
        await _teardown_teep_ontology(fx)


# ---------------------------------------------------------------------------
# 8. Chat Turn Attribution vs Standalone Diagnosis Parity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_diagnose_chat_and_standalone_monitoring_produce_identical_metrics_and_contributions(tmp_path: Path) -> None:
    """Same frozen input via chat turn and standalone monitoring yields identical values, contributions & scope."""
    fx = await _setup_full_teep_ontology(tmp_path, num_days=15, include_factors=True, include_shift_dim=True, include_events=True)
    scenario = fx["scenario"]
    conv_id = f"conv_diag_{fx['sfx']}"
    turn_id = f"turn_diag_{fx['sfx']}"
    try:
        async with SessionLocal() as session:
            conv = Conversation(id=conv_id, title="Parity Test", kind="chat")
            turn = ConversationTurn(
                id=turn_id,
                conversation_id=conv_id,
                question="分析产线 L01 TEEP 下降原因",
                status="done",
                meta={},
            )
            session.add_all([conv, turn])
            await session.commit()

            chat_res = await execute_turn_attribution(
                session,
                turn=turn,
                metric_key=fx["teep_key"],
                base_period=scenario.base_period,
                target_period=scenario.target_period,
                filters={"factory_code": "F01", "object_id": "L01"},
                use_turn_scope=False,
                actor="tester",
            )
            mon_res = await execute_metric_diagnosis(
                session,
                DiagnosisRequest(
                    metric_key=fx["teep_key"],
                    base_period=scenario.base_period,
                    target_period=scenario.target_period,
                    scope={"factory_code": "F01", "object_id": "L01"},
                    principal="tester",
                ),
            )

        assert chat_res["attribution_run_id"] != mon_res["diagnosis_run_id"]
        chat_tree = chat_res["attribution_tree"]
        mon_tree = mon_res["attribution_tree"]
        assert chat_tree["scope_filters"] == mon_tree["scope_filters"]
        assert chat_tree["stages"]["l0_gate"]["base_value"] == mon_tree["stages"]["l0_gate"]["base_value"]
        assert chat_tree["stages"]["l0_gate"]["target_value"] == mon_tree["stages"]["l0_gate"]["target_value"]
        assert chat_tree["stages"]["l0_gate"]["delta"] == mon_tree["stages"]["l0_gate"]["delta"]
        assert chat_tree["factor_decomposition"]["factors"] == mon_tree["factor_decomposition"]["factors"]
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(ConversationTurn).where(ConversationTurn.id == turn_id))
            await session.execute(delete(Conversation).where(Conversation.id == conv_id))
            await session.commit()
        await _teardown_teep_ontology(fx)
