"""regression suite: TEEP formula risk reproduction & corrected calculation baseline.

Proves against purely synthetic, desensitized SQLite databases (zero dependency on local
dev databases or real customer data):
1. Pure arithmetic reproduction of verification baseline (72.22% vs 34.72% vs 27.78%, zero cap -> None).
2. Real `compile_metric_sql` + `run_query` integration proving:
   - Legacy defective SQL template shape fails under multi-row-per-day and cross-period scrap.
   - Pre-aggregated 1:1 grain-joined SQL template matches independent expectations across all cases.
3. Multi-day, multi-line parallel aggregation, multi-shift, zero-denominator, and canonical 72% -> 63% scenario.
"""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import sqlite3
import uuid

import pytest

from app.data.engine import QueryLimits, run_query
from app.data.semantic_metrics import compile_metric_sql, create_metric
from app.db.base import SessionLocal
from app.db.models import DataSource
from tests.fixtures.monitoring.teep_synthetic import (
    FIXED_DAILY_TEEP_SQL_TEMPLATE,
    FIXED_OEE_SQL_TEMPLATE,
    FIXED_SHIFT_AWARE_TEEP_TEMPLATE,
    FIXED_U_PLAN_SQL_TEMPLATE,
    LEGACY_DEFECTIVE_TEEP_SQL_TEMPLATE,
    TEEP_INPUT_DICTIONARY,
    build_teep_diagnosis_scenario_db,
    build_teep_risk_case_db,
    legacy_teep_arithmetic,
    pct_decimal,
    reference_teep_arithmetic,
)
from tests.fixtures.sources import drop_source, sqlite_source


# ---------------------------------------------------------------------------
# 1. Pure Arithmetic & Dictionary Baseline (verification baseline)
# ---------------------------------------------------------------------------


def test_baseline_input_dictionary_completeness() -> None:
    """Verify the desensitized input dictionary documents all tables, grains, and formulas."""
    assert TEEP_INPUT_DICTIONARY["day_seconds"] == 86400
    assert TEEP_INPUT_DICTIONARY["default_conv_factor"] == 0.5
    tables = TEEP_INPUT_DICTIONARY["tables"]
    for required in (
        "synth_line_production",
        "synth_scrap_events",
        "synth_carrier_factors",
        "synth_line_master",
        "synth_line_events",
    ):
        assert required in tables
        assert tables[required]["columns"]
    assert "teep_direct_pct" in TEEP_INPUT_DICTIONARY["formulas"]
    assert "teep_product_pct" in TEEP_INPUT_DICTIONARY["formulas"]


@pytest.mark.parametrize(
    ("row_outputs", "all_scrap", "legacy_expected"),
    [
        ([1080], 40, Decimal("72.22")),
        ([540, 540], 40, Decimal("34.72")),
        ([540, 540], 140, Decimal("27.78")),
    ],
)
def test_baseline_pure_arithmetic_reproduces_legacy_failures_and_reference(
    row_outputs: list[int],
    all_scrap: int,
    legacy_expected: Decimal,
) -> None:
    """Exact reproduction of the 3 verification rows in verification baseline."""
    assert legacy_teep_arithmetic(row_outputs, all_scrap) == legacy_expected
    assert reference_teep_arithmetic(row_outputs, day_scrap=40) == Decimal("72.22")


def test_baseline_zero_denominator_returns_none() -> None:
    """Zero theoretical capacity must return None, never 0 or raise ZeroDivisionError."""
    assert pct_decimal(0, 0) is None
    assert pct_decimal(100, 0) is None
    assert reference_teep_arithmetic([1080], day_scrap=40, cycle_sec=0) is None
    assert reference_teep_arithmetic([1080], day_scrap=40, std_slots=0) is None


# ---------------------------------------------------------------------------
# 2. Real SQL Compiler + SQLite Execution: Integration Regression
# ---------------------------------------------------------------------------


async def _register_teep_metrics(source_id: str, suffix: str) -> tuple[Any, Any, DataSource]:
    dims = [
        {"key": "factory_code", "label": "工厂", "column": "s.factory_code"},
        {"key": "object_id", "label": "产线", "column": "s.line_code"},
    ]
    async with SessionLocal() as session:
        legacy_m, ds = await create_metric(
            session,
            {
                "key": f"base_legacy_teep_{suffix}",
                "name": "旧模板 TEEP（反例）",
                "unit": "%",
                "source_id": source_id,
                "calc_mode": "sql_template",
                "table_name": "synth_line_production",
                "sql_template": LEGACY_DEFECTIVE_TEEP_SQL_TEMPLATE,
                "date_column": "s.stat_date",
                "filter_sql": "s.is_valid = 1",
                "dimensions": dims,
            },
        )
        fixed_m, _ = await create_metric(
            session,
            {
                "key": f"base_fixed_teep_{suffix}",
                "name": "修正口径 TEEP（预聚合1:1关联）",
                "unit": "%",
                "source_id": source_id,
                "calc_mode": "sql_template",
                "table_name": "synth_line_production",
                "sql_template": FIXED_DAILY_TEEP_SQL_TEMPLATE,
                "date_column": "s.stat_date",
                "filter_sql": "",
                "dimensions": dims,
            },
        )
        await session.commit()
        session.expunge(legacy_m)
        session.expunge(fixed_m)
        session.expunge(ds)
        return legacy_m, fixed_m, ds


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_name", "d1_outputs", "d1_scrap", "d2_scrap", "other_line_scrap", "legacy_expected", "fixed_expected"),
    [
        ("single_row_baseline", [1080.0], 40.0, 0.0, 0.0, Decimal("72.22"), Decimal("72.22")),
        ("two_rows_same_day_double_cap_and_scrap", [540.0, 540.0], 40.0, 0.0, 0.0, Decimal("34.72"), Decimal("72.22")),
        ("two_rows_plus_d2_cross_period_scrap_and_other_line", [540.0, 540.0], 40.0, 100.0, 200.0, Decimal("27.78"), Decimal("72.22")),
    ],
)
async def test_baseline_compiled_sql_reproduces_defects_and_validates_fix(
    tmp_path: Path,
    case_name: str,
    d1_outputs: list[float],
    d1_scrap: float,
    d2_scrap: float,
    other_line_scrap: float,
    legacy_expected: Decimal,
    fixed_expected: Decimal,
) -> None:
    """Compile both legacy and fixed SQL templates through real `compile_metric_sql` and execute on SQLite."""
    sfx = uuid.uuid4().hex[:6]
    db_path = build_teep_risk_case_db(
        tmp_path / f"teep_{case_name}_{sfx}.db",
        d1_outputs=d1_outputs,
        d1_scrap_carriers=d1_scrap,
        d2_scrap_carriers=d2_scrap,
        other_line_d1_scrap=other_line_scrap,
        include_zero_cap_line=True,
    )
    sid = await sqlite_source(f"synth_teep_{sfx}", db_path, schema=True)
    try:
        legacy_m, fixed_m, ds = await _register_teep_metrics(sid, sfx)
        scope = {"factory_code": "F01", "object_id": "L01"}

        legacy_sql, _ = compile_metric_sql(
            legacy_m,
            source=ds,
            date_from="2026-12-01",
            date_to="2026-12-01",
            filters=scope,
        )
        fixed_sql, _ = compile_metric_sql(
            fixed_m,
            source=ds,
            date_from="2026-12-01",
            date_to="2026-12-01",
            filters=scope,
        )

        legacy_res = await run_query(ds, legacy_sql, limits=QueryLimits(timeout_seconds=10, max_rows=50))
        fixed_res = await run_query(ds, fixed_sql, limits=QueryLimits(timeout_seconds=10, max_rows=50))

        legacy_val = Decimal(str(legacy_res.rows[0][0])).quantize(Decimal("0.01"))
        fixed_val = Decimal(str(fixed_res.rows[0][0])).quantize(Decimal("0.01"))

        assert legacy_val == legacy_expected, f"[{case_name}] legacy={legacy_val} != {legacy_expected}"
        assert fixed_val == fixed_expected, f"[{case_name}] fixed={fixed_val} != {fixed_expected}"

        # Also prove zero-capacity line returns NULL (None), never 0
        zero_sql, _ = compile_metric_sql(
            fixed_m,
            source=ds,
            date_from="2026-12-01",
            date_to="2026-12-01",
            filters={"factory_code": "F01", "object_id": "L_ZERO"},
        )
        zero_res = await run_query(ds, zero_sql, limits=QueryLimits(timeout_seconds=10, max_rows=50))
        assert zero_res.rows == [[None]]
    finally:
        await drop_source(sid)


@pytest.mark.asyncio
async def test_baseline_multi_day_multi_line_and_canonical_72_to_63_scenario(tmp_path: Path) -> None:
    """Verify multi-day, parallel multi-line weighting, and the canonical 72% -> 63% U * OEE identity."""
    sfx = uuid.uuid4().hex[:6]
    scenario = build_teep_diagnosis_scenario_db(
        tmp_path / f"teep_diag_{sfx}.db",
        num_days=15,
        include_control_lines=True,
    )
    sid = await sqlite_source(f"synth_diag_{sfx}", scenario.db_path, schema=True)
    try:
        dims = [
            {"key": "factory_code", "label": "工厂", "column": "s.factory_code"},
            {"key": "object_id", "label": "产线", "column": "s.line_code"},
            {"key": "shift", "label": "班次", "column": "s.shift_code"},
        ]
        async with SessionLocal() as session:
            teep_m, ds = await create_metric(
                session,
                {
                    "key": f"base_teep_scn_{sfx}",
                    "name": "TEEP（核准口径）",
                    "unit": "%",
                    "source_id": sid,
                    "calc_mode": "sql_template",
                    "table_name": "synth_line_production",
                    "sql_template": FIXED_SHIFT_AWARE_TEEP_TEMPLATE,
                    "date_column": "s.stat_date",
                    "dimensions": dims,
                },
            )
            u_m, _ = await create_metric(
                session,
                {
                    "key": f"base_uplan_scn_{sfx}",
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
            oee_m, _ = await create_metric(
                session,
                {
                    "key": f"base_oee_scn_{sfx}",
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
            await session.commit()
            for obj in (teep_m, u_m, oee_m, ds):
                session.expunge(obj)

        scope = {"factory_code": scenario.factory_code, "object_id": scenario.target_line}

        async def _eval_metric(m_obj: Any, period: str, group_by: list[str] | None = None) -> list[list[Any]]:
            sql, _ = compile_metric_sql(
                m_obj,
                source=ds,
                date_from=period,
                date_to=period,
                group_by=group_by,
                filters=scope,
            )
            res = await run_query(ds, sql, limits=QueryLimits(timeout_seconds=10, max_rows=50))
            return res.rows

        # Base period: U=80%, OEE=90%, TEEP=72%
        assert Decimal(str((await _eval_metric(u_m, scenario.base_period))[0][0])).quantize(Decimal("0.01")) == scenario.expected_u_plan_base
        assert Decimal(str((await _eval_metric(oee_m, scenario.base_period))[0][0])).quantize(Decimal("0.01")) == scenario.expected_oee_base
        assert Decimal(str((await _eval_metric(teep_m, scenario.base_period))[0][0])).quantize(Decimal("0.01")) == scenario.expected_base_teep

        # Target period: U=70%, OEE=90%, TEEP=63%
        assert Decimal(str((await _eval_metric(u_m, scenario.target_period))[0][0])).quantize(Decimal("0.01")) == scenario.expected_u_plan_target
        assert Decimal(str((await _eval_metric(oee_m, scenario.target_period))[0][0])).quantize(Decimal("0.01")) == scenario.expected_oee_target
        assert Decimal(str((await _eval_metric(teep_m, scenario.target_period))[0][0])).quantize(Decimal("0.01")) == scenario.expected_target_teep

        # Per-shift target breakdown: day=66.00%, night=60.00%
        shift_rows = dict(await _eval_metric(teep_m, scenario.target_period, group_by=["shift"]))
        assert Decimal(str(shift_rows["day"])).quantize(Decimal("0.01")) == Decimal("66.00")
        assert Decimal(str(shift_rows["night"])).quantize(Decimal("0.01")) == Decimal("60.00")

        # Multi-line parallel aggregation on target_period:
        # L01=63.0% (cap 1440, good 907.2), L02/L03/L04 each 76.0% (cap 1440, good 1094.4)
        # Weighted total = (907.2 + 3*1094.4) / (4*1440) = 4190.4 / 5760 = 72.75%
        all_sql, _ = compile_metric_sql(
            teep_m,
            source=ds,
            date_from=scenario.target_period,
            date_to=scenario.target_period,
            filters={"factory_code": scenario.factory_code},
        )
        all_res = await run_query(ds, all_sql, limits=QueryLimits(timeout_seconds=10, max_rows=50))
        assert Decimal(str(all_res.rows[0][0])).quantize(Decimal("0.01")) == Decimal("72.75")
    finally:
        await drop_source(sid)
