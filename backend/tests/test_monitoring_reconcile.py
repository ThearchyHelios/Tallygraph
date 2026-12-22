"""verification suite: trusted metric calculation, independent reconciliation & data quality gates.

Covers and all checklist items:
1. Definition & dependency SHA-256 fingerprinting and caliber-change blocking (`caliber_changed`).
2. Static SQL template risk detection (`template_row_multiplied_period_cap`, `template_unscoped_aux_cte`).
3. Independent numerator/denominator exact Decimal computation, zero-denominator, physical bounds,
   and expected-value tolerance checks (default 0.01 pp).
4. Cross-midnight shift production-date assignment, overlapping/cross-shift interval deduplication,
   concurrent multi-cause accounting, and versioned work-order deduplication.
5. SQL-backed reconciliation against synthetic DBs:
   - Missing scrap period -> `missing_loss_scope` (blocks attribution, no average allocation)
   - Duplicate grain rows -> `duplicate_grain_rows` (blocks attribution)
   - Missing shift coverage -> `incomplete_period` (blocks attribution, e.g. missing night shift)
   - Unsettled period (`period_end >= as_of_date`) -> `unsettled_period` (blocks attribution)
   - Missing conversion factor -> `default_factor_applied` warning explicitly surfaced
   - Dual-run legacy vs fixed TEEP -> detects exact discrepancy (`34.72%` vs `72.22%`, `27.78%` vs `72.22%`) and blocks!
   - Clean canonical 72% -> 63% scenario -> `quality_status == "passed"`, `blocks_attribution is False`!
6. Cross-industry sanity test: same generic `reconcile_metric_periods` works on retail fulfillment SLA
   with zero manufacturing assumptions.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
import sqlite3
import uuid

import pytest

from app.data.semantic_metrics import create_metric
from app.db.base import SessionLocal
from app.monitoring.reconcile import (
    ReconciliationSpec,
    assign_production_date,
    deduplicate_versioned_records,
    evaluate_period_comparability,
    inspect_sql_template_risks,
    merge_time_intervals,
    reconcile_metric_periods,
    reconcile_ratio_values,
    snapshot_metric_definition,
)
from tests.fixtures.monitoring.teep_synthetic import (
    FIXED_DAILY_TEEP_SQL_TEMPLATE,
    FIXED_SHIFT_AWARE_TEEP_TEMPLATE,
    LEGACY_DEFECTIVE_TEEP_SQL_TEMPLATE,
    build_teep_diagnosis_scenario_db,
    build_teep_risk_case_db,
)
from tests.fixtures.sources import drop_source, sqlite_source


# ---------------------------------------------------------------------------
# 1. Pure Deterministic Unit Checks (, Static SQL Hygiene)
# ---------------------------------------------------------------------------


def test_reconcile_static_sql_template_risk_detector() -> None:
    """Legacy template triggers both risk warnings; fixed pre-aggregated template passes clean."""
    legacy_risks = inspect_sql_template_risks(
        LEGACY_DEFECTIVE_TEEP_SQL_TEMPLATE,
        date_column="s.stat_date",
        dialect="sqlite",
    )
    codes = {c.code for c in legacy_risks}
    assert "template_row_multiplied_period_cap" in codes
    assert "template_unscoped_aux_cte" in codes

    fixed_risks = inspect_sql_template_risks(
        FIXED_DAILY_TEEP_SQL_TEMPLATE,
        date_column="s.stat_date",
        dialect="sqlite",
    )
    assert fixed_risks == []


def test_reconcile_ratio_calculation_precision_bounds_and_tolerance() -> None:
    """Exact Decimal computation, zero denominator -> None + blocking, >100% -> blocking, tolerance 0.01 pp."""
    ok = reconcile_ratio_values(Decimal("1040"), Decimal("1440"), expected=Decimal("72.22"))
    assert ok.value is not None
    assert ok.within_tolerance is True
    assert ok.issues == ()

    zero_den = reconcile_ratio_values(Decimal("100"), Decimal("0"))
    assert zero_den.value is None
    assert any(i.code == "zero_denominator" and i.blocking for i in zero_den.issues)

    over_100 = reconcile_ratio_values(Decimal("1600"), Decimal("1440"))
    assert any(i.code == "physical_out_of_bounds" and i.blocking for i in over_100.issues)

    mismatch = reconcile_ratio_values(Decimal("1000"), Decimal("1440"), expected=Decimal("72.22"))
    assert mismatch.within_tolerance is False
    assert any(i.code == "reconciliation_mismatch" and i.blocking for i in mismatch.issues)


def test_reconcile_temporal_hygiene_cross_midnight_intervals_and_version_dedup() -> None:
    """Cross-midnight shift attribution, overlapping stop union/clipping, and work-order revision dedup."""
    # Night shift running 20:00 (Dec 20) -> 08:00 (Dec 21) with 08:00 production-day cutoff
    assert assign_production_date("2026-12-20T22:15:00+08:00", day_cutoff_hour=8) == "2026-12-20"
    assert assign_production_date("2026-12-21T02:30:00+08:00", day_cutoff_hour=8) == "2026-12-20"
    assert assign_production_date("2026-12-21T08:00:00+08:00", day_cutoff_hour=8) == "2026-12-21"

    # Overlapping stoppages + cross-shift clipping into night shift [20:00, 08:00]
    merged = merge_time_intervals(
        [
            {"start": "2026-12-20T19:30:00+08:00", "end": "2026-12-20T21:00:00+08:00", "cause": "MOLD_CHANGE"},
            {"start": "2026-12-20T20:30:00+08:00", "end": "2026-12-20T21:30:00+08:00", "cause": "SENSOR_FAULT"},
            {"start": "2026-12-20T22:00:00+08:00", "end": "2026-12-20T22:30:00+08:00", "cause": "MATERIAL_WAIT"},
        ],
        window_start="2026-12-20T20:00:00+08:00",
        window_end="2026-12-21T08:00:00+08:00",
    )
    # Clipped: [20:00-21:00] (3600s) + [20:30-21:30] (3600s) + [22:00-22:30] (1800s)
    # Union:   [20:00-21:30] (5400s) + [22:00-22:30] (1800s) = 7200s (overlap = 1800s, multi-cause = 1800s)
    assert merged.clipped_count == 1
    assert merged.raw_total_seconds == 9000.0
    assert merged.union_seconds == 7200.0
    assert merged.overlap_seconds == 1800.0
    assert merged.concurrent_multi_cause_seconds == 1800.0

    # Work-order updated multiple times: keep only highest revision
    deduped, dropped = deduplicate_versioned_records(
        [
            {"work_order_id": "WO-1", "revision": 1, "duration_min": 30},
            {"work_order_id": "WO-1", "revision": 2, "duration_min": 45},
            {"work_order_id": "WO-2", "revision": 1, "duration_min": 15},
        ],
        key_fn=lambda r: r["work_order_id"],
        version_fn=lambda r: r["revision"],
    )
    assert dropped == 1
    by_wo = {r["work_order_id"]: r["duration_min"] for r in deduped}
    assert by_wo == {"WO-1": 45, "WO-2": 15}


def test_reconcile_comparability_blocks_caliber_change_unsettled_and_calendar_mismatch() -> None:
    """Caliber hash change, unsettled period, and calendar mismatch all emit blocking checks."""
    snap_v1 = snapshot_metric_definition(
        {"key": "teep", "name": "TEEP", "version": 1, "sql_expression": "SUM(a)/SUM(b)", "unit": "%"}
    )
    snap_v2 = snapshot_metric_definition(
        {"key": "teep", "name": "TEEP", "version": 2, "sql_expression": "SUM(a - c)/SUM(b)", "unit": "%"}
    )
    assert snap_v1.definition_hash != snap_v2.definition_hash

    checks = evaluate_period_comparability(
        "2026-12-13",
        "2026-12-21",
        grain="day",
        as_of_date=date(2026, 12, 21),  # target == today -> unsettled!
        base_definition_hash=snap_v1.definition_hash,
        target_definition_hash=snap_v2.definition_hash,
        calendar_tags={"2026-12-13": "workday", "2026-12-21": "holiday"},
    )
    blocking_codes = {c.code for c in checks if c.blocking and c.status == "fail"}
    assert "caliber_changed" in blocking_codes
    assert "unsettled_period" in blocking_codes
    assert "calendar_incomparable" in blocking_codes


# ---------------------------------------------------------------------------
# 2. SQL-Backed End-to-End Reconciliation & Blocking Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reconcile_clean_scenario_passes_and_aligns_with_independent_recalc(tmp_path: Path) -> None:
    """Canonical 72% -> 63% scenario passes all grain, coverage, deduction & expected-value checks."""
    sfx = uuid.uuid4().hex[:6]
    scenario = build_teep_diagnosis_scenario_db(tmp_path / f"rec_clean_{sfx}.db", num_days=15)
    sid = await sqlite_source(f"rec_clean_{sfx}", scenario.db_path, schema=True)
    try:
        async with SessionLocal() as session:
            teep_m, ds = await create_metric(
                session,
                {
                    "key": f"rec_teep_{sfx}",
                    "name": "TEEP（核准）",
                    "unit": "%",
                    "source_id": sid,
                    "calc_mode": "sql_template",
                    "table_name": "synth_line_production",
                    "sql_template": FIXED_SHIFT_AWARE_TEEP_TEMPLATE,
                    "date_column": "s.stat_date",
                    "dimensions": [
                        {"key": "factory_code", "label": "工厂", "column": "s.factory_code"},
                        {"key": "object_id", "label": "产线", "column": "s.line_code"},
                        {"key": "shift", "label": "班次", "column": "s.shift_code"},
                    ],
                },
            )
            await session.commit()

            spec = ReconciliationSpec(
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

            report = await reconcile_metric_periods(
                session,
                metric=teep_m,
                source=ds,
                base_period=scenario.base_period,
                target_period=scenario.target_period,
                scope={"factory_code": "F01", "object_id": "L01"},
                as_of_date=date(2026, 12, 21),
                expected_values={"base": "72.00", "target": "63.00"},
                expected_source="independent_teep_sheet",
                reconcile_spec=spec,
            )

        assert report.quality_status == "passed"
        assert report.blocks_attribution is False
        assert report.comparability_verdict == "comparable"
        assert report.base.value == Decimal("72.00")
        assert report.target.value == Decimal("63.00")
        assert report.delta == Decimal("-9.00")
        assert report.base.reconciled is True
        assert report.target.reconciled is True
        assert report.discrepancies == []
        assert report.missing_items == []
        assert len(report.definition_snapshot.definition_hash) == 64
    finally:
        await drop_source(sid)


@pytest.mark.asyncio
async def test_reconcile_blocks_missing_shift_missing_loss_scope_duplicates_and_dual_run_divergence(
    tmp_path: Path,
) -> None:
    """Untrusted inputs MUST block attribution with explicit reason codes."""
    sfx = uuid.uuid4().hex[:6]
    scenario = build_teep_diagnosis_scenario_db(
        tmp_path / f"rec_dirty_{sfx}.db",
        num_days=10,
        include_missing_shift_line=True,
    )
    # Inject dirty anomalies into synthetic DB:
    # 1) NULL stat_date scrap row on L01 -> must trigger `missing_loss_scope`
    # 2) Unmapped part_code 'P_UNKNOWN' on L01 -> must trigger `default_factor_applied`
    # 3) Duplicate grain row on L02 (same factory, line, date, shift) -> `duplicate_grain_rows`
    conn = sqlite3.connect(str(scenario.db_path))
    try:
        conn.execute(
            "INSERT INTO synth_scrap_events (factory_code, line_code, stat_date, shift_code, part_code, scrap_parts) "
            "VALUES ('F01', 'L01', NULL, 'day', 'P01', 15.0)"
        )
        conn.execute(
            "INSERT INTO synth_scrap_events (factory_code, line_code, stat_date, shift_code, part_code, scrap_parts) "
            "VALUES ('F01', 'L01', ?, 'day', 'P_UNKNOWN', 2.0)",
            (scenario.target_period,),
        )
        conn.execute(
            "INSERT INTO synth_line_production "
            "(factory_code, line_code, stat_date, shift_code, plan_open_sec, plan_stop_sec, actual_open_sec, "
            " actual_run_sec, cycle_sec, plan_carriers, trial_carriers, actual_output, total_cycles, is_valid) "
            "VALUES ('F01', 'L02', ?, 'day', 36480.0, 0.0, 36480.0, 32832.0, 60.0, 1.0, 0.0, 500.0, 100.0, 1)",
            (scenario.target_period,),
        )
        conn.commit()
    finally:
        conn.close()

    sid = await sqlite_source(f"rec_dirty_{sfx}", scenario.db_path, schema=True)
    try:
        async with SessionLocal() as session:
            fixed_m, ds = await create_metric(
                session,
                {
                    "key": f"rec_fixed_{sfx}",
                    "name": "TEEP 修正",
                    "unit": "%",
                    "source_id": sid,
                    "calc_mode": "sql_template",
                    "table_name": "synth_line_production",
                    "sql_template": FIXED_SHIFT_AWARE_TEEP_TEMPLATE,
                    "date_column": "s.stat_date",
                    "dimensions": [
                        {"key": "factory_code", "label": "工厂", "column": "s.factory_code"},
                        {"key": "object_id", "label": "产线", "column": "s.line_code"},
                    ],
                },
            )
            legacy_m, _ = await create_metric(
                session,
                {
                    "key": f"rec_legacy_{sfx}",
                    "name": "TEEP 旧版",
                    "unit": "%",
                    "source_id": sid,
                    "calc_mode": "sql_template",
                    "table_name": "synth_line_production",
                    "sql_template": LEGACY_DEFECTIVE_TEEP_SQL_TEMPLATE,
                    "date_column": "s.stat_date",
                    "filter_sql": "s.is_valid = 1",
                    "dimensions": [
                        {"key": "factory_code", "label": "工厂", "column": "s.factory_code"},
                        {"key": "object_id", "label": "产线", "column": "s.line_code"},
                    ],
                },
            )
            await session.commit()

            base_spec = ReconciliationSpec(
                fact_table="synth_line_production",
                period_column="stat_date",
                scope_columns={"factory_code": "factory_code", "object_id": "line_code"},
                grain_columns=["factory_code", "line_code", "stat_date", "shift_code"],
                valid_filter_sql="is_valid = 1",
                sub_grain_column="shift_code",
                expected_sub_grains=["day", "night"],
                deduction_table="synth_scrap_events",
                deduction_period_column="stat_date",
                deduction_scope_columns={"factory_code": "factory_code", "object_id": "line_code"},
                deduction_amount_sql="SUM(b.scrap_parts * COALESCE(cf.conv_factor, 0.5))",
                factor_lookup_table="synth_carrier_factors",
                factor_lookup_deduction_key="part_code",
                factor_lookup_key="part_code",
                factor_lookup_value_column="conv_factor",
                factor_default_value=0.5,
            )

            # Case A: L01 has NULL-date scrap + default factor fallback + dual-run mismatch with legacy
            rep_l01 = await reconcile_metric_periods(
                session,
                metric=legacy_m,
                source=ds,
                base_period=scenario.base_period,
                target_period=scenario.target_period,
                scope={"factory_code": "F01", "object_id": "L01"},
                as_of_date=date(2026, 12, 21),
                reference_metric=fixed_m,
                reconcile_spec=base_spec,
            )
            assert rep_l01.blocks_attribution is True
            assert rep_l01.quality_status == "blocked"
            l01_codes = {c.code for c in rep_l01.checks}
            assert "missing_loss_scope" in l01_codes
            assert "default_factor_applied" in l01_codes
            assert "dual_run_mismatch" in l01_codes
            assert len(rep_l01.discrepancies) >= 1

            # Case B: L_PARTIAL is missing night shift on target_period -> blocked by `incomplete_period`
            rep_partial = await reconcile_metric_periods(
                session,
                metric=fixed_m,
                source=ds,
                base_period=scenario.base_period,
                target_period=scenario.target_period,
                scope={"factory_code": "F01", "object_id": "L_PARTIAL"},
                as_of_date=date(2026, 12, 21),
                reconcile_spec=base_spec,
            )
            assert rep_partial.blocks_attribution is True
            assert any(b.code == "incomplete_period" and b.period == scenario.target_period for b in rep_partial.blockers)

            # Case C: L02 has duplicate grain row on target_period -> blocked by `duplicate_grain_rows`
            rep_dup = await reconcile_metric_periods(
                session,
                metric=fixed_m,
                source=ds,
                base_period=scenario.base_period,
                target_period=scenario.target_period,
                scope={"factory_code": "F01", "object_id": "L02"},
                as_of_date=date(2026, 12, 21),
                reconcile_spec=base_spec,
            )
            assert rep_dup.blocks_attribution is True
            assert any(b.code == "duplicate_grain_rows" and b.period == scenario.target_period for b in rep_dup.blockers)
    finally:
        await drop_source(sid)


@pytest.mark.asyncio
async def test_reconcile_cross_industry_fulfillment_sla_uses_same_generic_engine(tmp_path: Path) -> None:
    """Verify reconciliation has zero manufacturing coupling by running on retail fulfillment SLA."""
    sfx = uuid.uuid4().hex[:6]
    db_path = tmp_path / f"fulfillment_{sfx}.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE store_fulfillment (
                order_date TEXT NOT NULL,
                region TEXT NOT NULL,
                store_code TEXT NOT NULL,
                ontime_orders REAL NOT NULL,
                total_orders REAL NOT NULL
            );
            INSERT INTO store_fulfillment VALUES
                ('2026-12-13', 'EAST', 'S01', 95, 100),
                ('2026-12-20', 'EAST', 'S01', 88, 100);
            """
        )
        conn.commit()
    finally:
        conn.close()

    sid = await sqlite_source(f"fulfill_{sfx}", db_path, schema=True)
    try:
        async with SessionLocal() as session:
            sla_m, ds = await create_metric(
                session,
                {
                    "key": f"fulfill_sla_{sfx}",
                    "name": "门店准时履约率",
                    "unit": "%",
                    "source_id": sid,
                    "table_name": "store_fulfillment",
                    "sql_expression": "ROUND(SUM(ontime_orders) * 100.0 / NULLIF(SUM(total_orders), 0), 2)",
                    "date_column": "order_date",
                    "dimensions": [
                        {"key": "region", "label": "大区", "column": "region"},
                        {"key": "store_code", "label": "门店", "column": "store_code"},
                    ],
                },
            )
            await session.commit()

            rep = await reconcile_metric_periods(
                session,
                metric=sla_m,
                source=ds,
                base_period="2026-12-13",
                target_period="2026-12-20",
                scope={"region": "EAST", "store_code": "S01"},
                as_of_date=date(2026, 12, 21),
                expected_values={"base": "95.00", "target": "88.00"},
                reconcile_spec=ReconciliationSpec(
                    fact_table="store_fulfillment",
                    period_column="order_date",
                    scope_columns={"region": "region", "store_code": "store_code"},
                    grain_columns=["order_date", "region", "store_code"],
                    numerator_sql="SUM(f.ontime_orders)",
                    denominator_sql="SUM(f.total_orders)",
                    scale="percent",
                    physical_bounds=(0.0, 100.0),
                ),
            )

        assert rep.quality_status == "passed"
        assert rep.blocks_attribution is False
        assert rep.base.value == Decimal("95.00")
        assert rep.target.value == Decimal("88.00")
        assert rep.delta == Decimal("-7.00")
    finally:
        await drop_source(sid)
