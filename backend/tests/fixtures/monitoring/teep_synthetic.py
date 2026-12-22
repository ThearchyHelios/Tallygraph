"""Synthetic, fully desensitized TEEP/OEE datasets and SQL templates for tests.

Strictly isolated from local development databases and any real customer data.
Covers:
1. Exact arithmetic & real SQLite integration reproduction of the two verified TEEP risks:
   - Risk 1: Multi-row per line per day double-counting theoretical daily capacity.
   - Risk 2: Unscoped scrap CTE leaking cross-period scrap and fanning out across rows.
2. Corrected pre-aggregated 1:1 grain-joined SQL template (factory_code, line_code, stat_date).
3. Multi-day, multi-line (parallel), multi-shift, cross-midnight shift, zero-denominator,
   missing conversion factor, and overlapping stop-event datasets.
4. Canonical 72% -> 63% (U_plan 80% -> 70%, OEE 90% -> 90%) factor + shift + event scenario.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
import sqlite3
from typing import Any

# ---------------------------------------------------------------------------
# Desensitized Input Dictionary (deliverable)
# ---------------------------------------------------------------------------

TEEP_INPUT_DICTIONARY: dict[str, Any] = {
    "version": "synth-teep-v1",
    "timezone": "Asia/Shanghai",
    "day_seconds": 86400,
    "default_shift_seconds": 43200,
    "default_conv_factor": 0.5,
    "tables": {
        "synth_line_production": {
            "grain": ["factory_code", "line_code", "stat_date", "shift_code"],
            "description": "Synthetic per-shift / per-batch production records (desensitized).",
            "columns": {
                "id": {"type": "INTEGER", "role": "pk"},
                "factory_code": {"type": "TEXT", "role": "dimension", "entity_key": "plant"},
                "line_code": {"type": "TEXT", "role": "dimension", "entity_key": "production_line"},
                "stat_date": {"type": "TEXT", "role": "period", "format": "YYYY-MM-DD"},
                "shift_code": {"type": "TEXT", "role": "dimension", "values": ["day", "night"]},
                "shift_start_ts": {"type": "TEXT", "role": "timestamp", "note": "Local ISO timestamp"},
                "shift_end_ts": {"type": "TEXT", "role": "timestamp", "note": "May cross midnight for night shift"},
                "plan_open_sec": {"type": "REAL", "unit": "second", "symbol": "T_open"},
                "plan_stop_sec": {"type": "REAL", "unit": "second", "symbol": "T_stop"},
                "actual_open_sec": {"type": "REAL", "unit": "second", "symbol": "T_open_act"},
                "actual_run_sec": {"type": "REAL", "unit": "second", "symbol": "T_run_act"},
                "cycle_sec": {"type": "REAL", "unit": "second/cycle", "symbol": "V_plan"},
                "plan_carriers": {"type": "REAL", "unit": "carrier/cycle", "symbol": "M_plan"},
                "trial_carriers": {"type": "REAL", "unit": "carrier/cycle", "symbol": "M_trial"},
                "actual_output": {"type": "REAL", "unit": "carrier", "symbol": "M_actual"},
                "total_cycles": {"type": "REAL", "unit": "cycle", "symbol": "N_cycle"},
                "is_valid": {"type": "INTEGER", "role": "valid_filter", "valid_value": 1},
            },
        },
        "synth_scrap_events": {
            "grain": ["id"],
            "aggregation_key": ["factory_code", "line_code", "stat_date"],
            "description": "Synthetic scrap records requiring explicit period attribution.",
            "columns": {
                "id": {"type": "INTEGER", "role": "pk"},
                "factory_code": {"type": "TEXT", "role": "dimension"},
                "line_code": {"type": "TEXT", "role": "dimension"},
                "stat_date": {"type": "TEXT", "role": "period", "nullable_for_negative_test": True},
                "shift_code": {"type": "TEXT", "role": "dimension"},
                "part_code": {"type": "TEXT", "role": "lookup_key"},
                "scrap_parts": {"type": "REAL", "unit": "piece"},
            },
        },
        "synth_carrier_factors": {
            "grain": ["part_code"],
            "description": "Synthetic piece-to-carrier conversion factor lookup.",
            "columns": {
                "part_code": {"type": "TEXT", "role": "pk"},
                "conv_factor": {"type": "REAL", "unit": "carrier/piece"},
            },
        },
        "synth_line_master": {
            "grain": ["factory_code", "line_code"],
            "description": "Synthetic line master data (standard rated slots and line type).",
            "columns": {
                "factory_code": {"type": "TEXT", "role": "pk"},
                "line_code": {"type": "TEXT", "role": "pk"},
                "line_name": {"type": "TEXT", "role": "label"},
                "line_type": {"type": "TEXT", "role": "attribute", "values": ["molding", "assembly"]},
                "std_slots": {"type": "REAL", "unit": "carrier/cycle", "symbol": "M_line"},
                "line_state": {"type": "TEXT", "role": "status", "valid_value": "active"},
            },
        },
        "synth_line_events": {
            "grain": ["event_id"],
            "description": "Synthetic stop / alarm / schedule-change discrete events.",
            "columns": {
                "event_id": {"type": "INTEGER", "role": "pk"},
                "factory_code": {"type": "TEXT", "role": "dimension"},
                "line_code": {"type": "TEXT", "role": "dimension"},
                "shift_code": {"type": "TEXT", "role": "dimension"},
                "event_time": {"type": "TEXT", "role": "timestamp"},
                "end_time": {"type": "TEXT", "role": "timestamp"},
                "event_type": {"type": "TEXT", "role": "event_type"},
                "severity": {"type": "TEXT", "role": "severity"},
                "work_order_id": {"type": "TEXT", "role": "identifier"},
                "revision": {"type": "INTEGER", "role": "version"},
                "summary": {"type": "TEXT", "role": "detail"},
                "operator_phone": {"type": "TEXT", "role": "pii_masked"},
            },
        },
    },
    "formulas": {
        "good_output": "SUM(actual_output) - SUM(scrap_parts * conv_factor)",
        "daily_full_capacity": "(86400 / cycle_sec) * std_slots (computed ONCE per unique factory+line+day)",
        "teep_direct_pct": "good_output / daily_full_capacity * 100",
        "teep_product_pct": "(oee_eff * u_plan) / 100",
        "u_plan_pct": "(u_load * u_time) / 100",
        "u_time_pct": "SUM(MAX(plan_open_sec - plan_stop_sec, 0)) / (period_days * 86400 * line_count) * 100",
        "u_load_pct": "SUM((plan_carriers + trial_carriers) * total_cycles) / SUM(std_slots * total_cycles) * 100",
        "oee_formula_pct": "good_output / SUM((MAX(plan_open_sec - plan_stop_sec, 0) / cycle_sec) * (plan_carriers + trial_carriers)) * 100",
    },
}


# ---------------------------------------------------------------------------
# Pure Python Reference vs Defective Arithmetic (verification baseline)
# ---------------------------------------------------------------------------


def pct_decimal(good: Decimal | int | float, capacity: Decimal | int | float) -> Decimal | None:
    """Exact Decimal percentage rounded to 0.01; returns None when capacity == 0."""
    cap = Decimal(str(capacity))
    if cap == 0:
        return None
    return (Decimal(str(good)) * Decimal("100") / cap).quantize(Decimal("0.01"))


def legacy_teep_arithmetic(
    row_outputs: list[int | float | Decimal],
    all_time_scrap: int | float | Decimal,
    *,
    day_seconds: int = 86400,
    cycle_sec: int = 60,
    std_slots: int = 1,
) -> Decimal | None:
    """Reproduces the defective SQL pattern: per-row full-day capacity + per-row unscoped scrap."""
    if not row_outputs:
        return None
    per_row_cap = (Decimal(day_seconds) / Decimal(cycle_sec)) * Decimal(std_slots)
    good = sum((Decimal(str(x)) for x in row_outputs), Decimal("0")) - Decimal(len(row_outputs)) * Decimal(str(all_time_scrap))
    cap = Decimal(len(row_outputs)) * per_row_cap
    return pct_decimal(good, cap)


def reference_teep_arithmetic(
    row_outputs: list[int | float | Decimal],
    day_scrap: int | float | Decimal,
    *,
    day_seconds: int = 86400,
    cycle_sec: int = 60,
    std_slots: int = 1,
) -> Decimal | None:
    """Independent reference TEEP for one line on one settled day."""
    if not row_outputs or cycle_sec <= 0 or std_slots <= 0:
        return None
    cap = (Decimal(day_seconds) / Decimal(cycle_sec)) * Decimal(std_slots)
    good = sum((Decimal(str(x)) for x in row_outputs), Decimal("0")) - Decimal(str(day_scrap))
    return pct_decimal(good, cap)


# ---------------------------------------------------------------------------
# SQL Templates: Legacy Defective Shape vs Corrected Pre-Aggregated Shape
# ---------------------------------------------------------------------------

# Intentionally mirrors the two verified bugs in local `iot_teep`:
#   1) `scr` aggregates all dates without `stat_date`, joining onto every production row.
#   2) Denominator sums `({{period_days}} * 86400.0 / cycle_sec) * std_slots` once per row.
LEGACY_DEFECTIVE_TEEP_SQL_TEMPLATE = """
WITH lc AS (
    SELECT factory_code, line_code, AVG(std_slots) AS std_slots
    FROM synth_line_master
    WHERE line_state = 'active'
    GROUP BY factory_code, line_code
),
cf AS (
    SELECT part_code, AVG(conv_factor) AS conv_factor
    FROM synth_carrier_factors
    GROUP BY part_code
),
scr AS (
    SELECT b.factory_code, b.line_code,
           SUM(b.scrap_parts * COALESCE(cf.conv_factor, 0.5)) AS scrap_carriers
    FROM synth_scrap_events b
    LEFT JOIN cf ON cf.part_code = b.part_code
    GROUP BY b.factory_code, b.line_code
)
SELECT
    {{select_dims}}
    ROUND(
        (SUM(s.actual_output) - SUM(COALESCE(scr.scrap_carriers, 0))) * 100.0
        / NULLIF(SUM(({{period_days}} * 86400.0 / NULLIF(s.cycle_sec, 0)) * lc.std_slots), 0),
        2
    ) AS legacy_teep
FROM synth_line_production s
LEFT JOIN lc ON lc.factory_code = s.factory_code AND lc.line_code = s.line_code
LEFT JOIN scr ON scr.factory_code = s.factory_code AND scr.line_code = s.line_code
WHERE 1=1 {{and_where}}
{{group_by}}
{{order_by}}
""".strip()


# Corrected SQL template:
#   1) Pre-aggregates production to unique (factory_code, line_code, stat_date) first.
#   2) Pre-aggregates scrap to unique (factory_code, line_code, stat_date) with date scope!
#   3) Computes daily full capacity ONCE per unique (factory_code, line_code, stat_date).
#   4) Performs 1:1 LEFT JOIN on (factory_code, line_code, stat_date), safe for multi-row days,
#      multi-day ranges, and multi-line parallel aggregation.
FIXED_DAILY_TEEP_SQL_TEMPLATE = """
WITH lc AS (
    SELECT factory_code, line_code, AVG(std_slots) AS std_slots
    FROM synth_line_master
    WHERE line_state = 'active'
    GROUP BY factory_code, line_code
),
cf AS (
    SELECT part_code, AVG(conv_factor) AS conv_factor
    FROM synth_carrier_factors
    GROUP BY part_code
),
prod_day AS (
    SELECT
        p.factory_code,
        p.line_code,
        p.stat_date,
        SUM(p.actual_output) AS actual_output_day,
        AVG(CASE WHEN p.cycle_sec > 0 THEN p.cycle_sec END) AS cycle_sec_day
    FROM synth_line_production p
    WHERE p.is_valid = 1
    GROUP BY p.factory_code, p.line_code, p.stat_date
),
scr_day AS (
    SELECT
        b.factory_code,
        b.line_code,
        b.stat_date,
        SUM(b.scrap_parts * COALESCE(cf.conv_factor, 0.5)) AS scrap_carriers_day
    FROM synth_scrap_events b
    LEFT JOIN cf ON cf.part_code = b.part_code
    WHERE b.stat_date IS NOT NULL
    GROUP BY b.factory_code, b.line_code, b.stat_date
),
daily_joined AS (
    SELECT
        pd.factory_code,
        pd.line_code,
        pd.stat_date,
        pd.actual_output_day - COALESCE(sc.scrap_carriers_day, 0.0) AS good_carriers,
        (86400.0 / NULLIF(pd.cycle_sec_day, 0)) * lc.std_slots AS full_capacity_carriers
    FROM prod_day pd
    LEFT JOIN lc ON lc.factory_code = pd.factory_code AND lc.line_code = pd.line_code
    LEFT JOIN scr_day sc
      ON sc.factory_code = pd.factory_code
     AND sc.line_code = pd.line_code
     AND sc.stat_date = pd.stat_date
)
SELECT
    {{select_dims}}
    ROUND(
        SUM(s.good_carriers) * 100.0 / NULLIF(SUM(s.full_capacity_carriers), 0),
        2
    ) AS fixed_teep
FROM daily_joined s
WHERE 1=1 {{and_where}}
{{group_by}}
{{order_by}}
""".strip()


# Factor-consistent shift/day TEEP, U_plan, and OEE templates (when scrap is scoped to shift too)
FIXED_SHIFT_AWARE_TEEP_TEMPLATE = """
WITH lc AS (
    SELECT factory_code, line_code, AVG(std_slots) AS std_slots
    FROM synth_line_master
    WHERE line_state = 'active'
    GROUP BY factory_code, line_code
),
cf AS (
    SELECT part_code, AVG(conv_factor) AS conv_factor
    FROM synth_carrier_factors
    GROUP BY part_code
),
prod_shift AS (
    SELECT
        p.factory_code,
        p.line_code,
        p.stat_date,
        p.shift_code,
        SUM(p.actual_output) AS actual_output,
        SUM(CASE WHEN p.plan_open_sec IS NOT NULL AND p.plan_stop_sec IS NOT NULL
                 THEN MAX(p.plan_open_sec - p.plan_stop_sec, 0) END) AS plan_run_sec,
        AVG(CASE WHEN p.cycle_sec > 0 THEN p.cycle_sec END) AS cycle_sec,
        AVG(p.plan_carriers + p.trial_carriers) AS carriers_per_cycle,
        43200.0 AS shift_calendar_sec
    FROM synth_line_production p
    WHERE p.is_valid = 1
    GROUP BY p.factory_code, p.line_code, p.stat_date, p.shift_code
),
scr_shift AS (
    SELECT
        b.factory_code,
        b.line_code,
        b.stat_date,
        b.shift_code,
        SUM(b.scrap_parts * COALESCE(cf.conv_factor, 0.5)) AS scrap_carriers
    FROM synth_scrap_events b
    LEFT JOIN cf ON cf.part_code = b.part_code
    WHERE b.stat_date IS NOT NULL
    GROUP BY b.factory_code, b.line_code, b.stat_date, b.shift_code
),
joined AS (
    SELECT
        ps.factory_code,
        ps.line_code,
        ps.stat_date,
        ps.shift_code,
        ps.actual_output - COALESCE(ss.scrap_carriers, 0.0) AS good_carriers,
        (ps.shift_calendar_sec / NULLIF(ps.cycle_sec, 0)) * lc.std_slots AS full_cap_carriers
    FROM prod_shift ps
    LEFT JOIN lc ON lc.factory_code = ps.factory_code AND lc.line_code = ps.line_code
    LEFT JOIN scr_shift ss
      ON ss.factory_code = ps.factory_code
     AND ss.line_code = ps.line_code
     AND ss.stat_date = ps.stat_date
     AND ss.shift_code = ps.shift_code
)
SELECT
    {{select_dims}}
    ROUND(SUM(s.good_carriers) * 100.0 / NULLIF(SUM(s.full_cap_carriers), 0), 2) AS teep_shift_aware
FROM joined s
WHERE 1=1 {{and_where}}
{{group_by}}
{{order_by}}
""".strip()


FIXED_U_PLAN_SQL_TEMPLATE = """
WITH lc AS (
    SELECT factory_code, line_code, AVG(std_slots) AS std_slots
    FROM synth_line_master
    WHERE line_state = 'active'
    GROUP BY factory_code, line_code
),
prod_shift AS (
    SELECT
        p.factory_code,
        p.line_code,
        p.stat_date,
        p.shift_code,
        SUM(CASE WHEN p.plan_open_sec IS NOT NULL AND p.plan_stop_sec IS NOT NULL
                 THEN MAX(p.plan_open_sec - p.plan_stop_sec, 0) END) AS plan_run_sec,
        AVG(CASE WHEN p.cycle_sec > 0 THEN p.cycle_sec END) AS cycle_sec,
        AVG(p.plan_carriers + p.trial_carriers) AS carriers_per_cycle,
        43200.0 AS shift_calendar_sec
    FROM synth_line_production p
    WHERE p.is_valid = 1
    GROUP BY p.factory_code, p.line_code, p.stat_date, p.shift_code
),
joined AS (
    SELECT
        ps.factory_code,
        ps.line_code,
        ps.stat_date,
        ps.shift_code,
        (ps.plan_run_sec / NULLIF(ps.cycle_sec, 0)) * ps.carriers_per_cycle AS planned_theory_carriers,
        (ps.shift_calendar_sec / NULLIF(ps.cycle_sec, 0)) * lc.std_slots AS full_cap_carriers
    FROM prod_shift ps
    LEFT JOIN lc ON lc.factory_code = ps.factory_code AND lc.line_code = ps.line_code
)
SELECT
    {{select_dims}}
    ROUND(SUM(s.planned_theory_carriers) * 100.0 / NULLIF(SUM(s.full_cap_carriers), 0), 2) AS u_plan
FROM joined s
WHERE 1=1 {{and_where}}
{{group_by}}
{{order_by}}
""".strip()


FIXED_OEE_SQL_TEMPLATE = """
WITH cf AS (
    SELECT part_code, AVG(conv_factor) AS conv_factor
    FROM synth_carrier_factors
    GROUP BY part_code
),
prod_shift AS (
    SELECT
        p.factory_code,
        p.line_code,
        p.stat_date,
        p.shift_code,
        SUM(p.actual_output) AS actual_output,
        SUM(CASE WHEN p.plan_open_sec IS NOT NULL AND p.plan_stop_sec IS NOT NULL
                 THEN MAX(p.plan_open_sec - p.plan_stop_sec, 0) END) AS plan_run_sec,
        AVG(CASE WHEN p.cycle_sec > 0 THEN p.cycle_sec END) AS cycle_sec,
        AVG(p.plan_carriers + p.trial_carriers) AS carriers_per_cycle
    FROM synth_line_production p
    WHERE p.is_valid = 1
    GROUP BY p.factory_code, p.line_code, p.stat_date, p.shift_code
),
scr_shift AS (
    SELECT
        b.factory_code,
        b.line_code,
        b.stat_date,
        b.shift_code,
        SUM(b.scrap_parts * COALESCE(cf.conv_factor, 0.5)) AS scrap_carriers
    FROM synth_scrap_events b
    LEFT JOIN cf ON cf.part_code = b.part_code
    WHERE b.stat_date IS NOT NULL
    GROUP BY b.factory_code, b.line_code, b.stat_date, b.shift_code
),
joined AS (
    SELECT
        ps.factory_code,
        ps.line_code,
        ps.stat_date,
        ps.shift_code,
        ps.actual_output - COALESCE(ss.scrap_carriers, 0.0) AS good_carriers,
        (ps.plan_run_sec / NULLIF(ps.cycle_sec, 0)) * ps.carriers_per_cycle AS planned_theory_carriers
    FROM prod_shift ps
    LEFT JOIN scr_shift ss
      ON ss.factory_code = ps.factory_code
     AND ss.line_code = ps.line_code
     AND ss.stat_date = ps.stat_date
     AND ss.shift_code = ps.shift_code
)
SELECT
    {{select_dims}}
    ROUND(SUM(s.good_carriers) * 100.0 / NULLIF(SUM(s.planned_theory_carriers), 0), 2) AS oee_eff
FROM joined s
WHERE 1=1 {{and_where}}
{{group_by}}
{{order_by}}
""".strip()


# ---------------------------------------------------------------------------
# SQLite Schema & Synthetic Dataset Builders
# ---------------------------------------------------------------------------

_SCHEMA_SQL = """
CREATE TABLE synth_line_master (
    factory_code TEXT NOT NULL,
    line_code TEXT NOT NULL,
    line_name TEXT NOT NULL,
    line_type TEXT NOT NULL DEFAULT 'molding',
    std_slots REAL NOT NULL,
    line_state TEXT NOT NULL DEFAULT 'active',
    PRIMARY KEY (factory_code, line_code)
);

CREATE TABLE synth_carrier_factors (
    part_code TEXT PRIMARY KEY,
    conv_factor REAL NOT NULL
);

CREATE TABLE synth_line_production (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    factory_code TEXT NOT NULL,
    line_code TEXT NOT NULL,
    stat_date TEXT NOT NULL,
    shift_code TEXT NOT NULL DEFAULT 'day',
    shift_start_ts TEXT,
    shift_end_ts TEXT,
    plan_open_sec REAL,
    plan_stop_sec REAL,
    actual_open_sec REAL,
    actual_run_sec REAL,
    cycle_sec REAL,
    plan_carriers REAL,
    trial_carriers REAL DEFAULT 0,
    actual_output REAL,
    total_cycles REAL DEFAULT 100,
    is_valid INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE synth_scrap_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    factory_code TEXT NOT NULL,
    line_code TEXT NOT NULL,
    stat_date TEXT,
    shift_code TEXT DEFAULT 'day',
    part_code TEXT NOT NULL,
    scrap_parts REAL NOT NULL
);

CREATE TABLE synth_line_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    factory_code TEXT NOT NULL,
    line_code TEXT NOT NULL,
    shift_code TEXT,
    event_time TEXT NOT NULL,
    end_time TEXT,
    event_type TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'WARN',
    work_order_id TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    summary TEXT NOT NULL DEFAULT '',
    operator_phone TEXT NOT NULL DEFAULT '13800000000'
);
"""


def _init_db(db_path: Path) -> sqlite3.Connection:
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(str(db_path))
    conn.executescript(_SCHEMA_SQL)
    return conn


def build_teep_risk_case_db(
    db_path: Path,
    *,
    d1_outputs: list[float],
    d1_scrap_carriers: float = 40.0,
    d2_scrap_carriers: float = 0.0,
    other_line_d1_scrap: float = 0.0,
    cycle_sec: float = 60.0,
    std_slots: float = 1.0,
    include_zero_cap_line: bool = False,
) -> Path:
    """Create a minimal synthetic SQLite DB reproducing / monitoring baseline cases.

    Line L01 in factory F01 has 1 slot, 60s/unit -> daily capacity = 86400 / 60 * 1 = 1440.
    Part P01 has conv_factor = 1.0 so scrap_parts == scrap_carriers.
    """
    conn = _init_db(db_path)
    try:
        conn.execute(
            "INSERT INTO synth_line_master (factory_code, line_code, line_name, line_type, std_slots, line_state) "
            "VALUES ('F01', 'L01', 'Synthetic Line 01', 'molding', ?, 'active')",
            (std_slots,),
        )
        conn.execute(
            "INSERT INTO synth_line_master (factory_code, line_code, line_name, line_type, std_slots, line_state) "
            "VALUES ('F01', 'L02', 'Synthetic Line 02', 'molding', 2.0, 'active')"
        )
        if include_zero_cap_line:
            conn.execute(
                "INSERT INTO synth_line_master (factory_code, line_code, line_name, line_type, std_slots, line_state) "
                "VALUES ('F01', 'L_ZERO', 'Zero Capacity Line', 'molding', 0.0, 'active')"
            )
            conn.execute(
                "INSERT INTO synth_line_production "
                "(factory_code, line_code, stat_date, shift_code, plan_open_sec, plan_stop_sec, actual_open_sec, "
                " actual_run_sec, cycle_sec, plan_carriers, trial_carriers, actual_output, total_cycles, is_valid) "
                "VALUES ('F01', 'L_ZERO', '2026-12-01', 'day', 0, 0, 0, 0, 0, 0, 0, 0, 0, 1)"
            )

        conn.execute("INSERT INTO synth_carrier_factors (part_code, conv_factor) VALUES ('P01', 1.0)")

        shifts = ["day", "night", "extra_1", "extra_2"]
        for idx, qty in enumerate(d1_outputs):
            sh = shifts[idx % len(shifts)]
            conn.execute(
                "INSERT INTO synth_line_production "
                "(factory_code, line_code, stat_date, shift_code, plan_open_sec, plan_stop_sec, actual_open_sec, "
                " actual_run_sec, cycle_sec, plan_carriers, trial_carriers, actual_output, total_cycles, is_valid) "
                "VALUES ('F01', 'L01', '2026-12-01', ?, 43200, 0, 43200, 40000, ?, ?, 0, ?, 100, 1)",
                (sh, cycle_sec, std_slots, qty),
            )

        if d1_scrap_carriers > 0:
            conn.execute(
                "INSERT INTO synth_scrap_events (factory_code, line_code, stat_date, shift_code, part_code, scrap_parts) "
                "VALUES ('F01', 'L01', '2026-12-01', 'day', 'P01', ?)",
                (d1_scrap_carriers,),
            )
        if d2_scrap_carriers > 0:
            conn.execute(
                "INSERT INTO synth_scrap_events (factory_code, line_code, stat_date, shift_code, part_code, scrap_parts) "
                "VALUES ('F01', 'L01', '2026-12-02', 'day', 'P01', ?)",
                (d2_scrap_carriers,),
            )
        if other_line_d1_scrap > 0:
            conn.execute(
                "INSERT INTO synth_scrap_events (factory_code, line_code, stat_date, shift_code, part_code, scrap_parts) "
                "VALUES ('F01', 'L02', '2026-12-01', 'day', 'P01', ?)",
                (other_line_d1_scrap,),
            )
        conn.commit()
    finally:
        conn.close()
    return db_path


@dataclass(frozen=True)
class CanonicalTeepScenario:
    """Metadata and exact independent expectations for the 72% -> 63% TEEP diagnosis scenario."""

    db_path: Path
    factory_code: str
    target_line: str
    control_lines: tuple[str, ...]
    base_period: str
    target_period: str
    expected_base_teep: Decimal
    expected_target_teep: Decimal
    expected_delta_pp: Decimal
    expected_u_plan_base: Decimal
    expected_u_plan_target: Decimal
    expected_u_plan_contrib_pp: Decimal
    expected_oee_base: Decimal
    expected_oee_target: Decimal
    expected_oee_contrib_pp: Decimal
    expected_day_shift_contrib_pp: Decimal
    expected_night_shift_contrib_pp: Decimal


def build_teep_diagnosis_scenario_db(
    db_path: Path,
    *,
    num_days: int = 15,
    base_period: str = "2026-12-13",
    target_period: str = "2026-12-20",
    include_control_lines: bool = True,
    include_events: bool = True,
    include_missing_shift_line: bool = False,
) -> CanonicalTeepScenario:
    """Build a synthetic TEEP diagnosis DB reproducing the exact monitoring scenario math.

    For target line L01 (factory F01):
    - 1 slot, cycle_sec = 60s/carrier -> 720 carriers full cap per 12h shift (1,440 / day).
    - Baseline days (including base_period 2026-12-13):
      * Day shift:   plan_run = 576 min (34,560 s) -> U_day = 80%, theory = 576, good = 518.4 (OEE = 90%, TEEP = 72%)
      * Night shift: plan_run = 576 min (34,560 s) -> U_night = 80%, theory = 576, good = 518.4 (OEE = 90%, TEEP = 72%)
      * Full day:    U_plan = 80.00%, OEE_eff = 90.00%, TEEP = 72.00%
    - Target day (2026-12-20):
      * Day shift:   plan_run = 528 min (31,680 s, -48 min) -> theory = 528, good = 475.2 (OEE = 90%, TEEP_day = 66.0%)
      * Night shift: plan_run = 480 min (28,800 s, -96 min) -> theory = 480, good = 432.0 (OEE = 90%, TEEP_night = 60.0%)
      * Full day:    U_plan = 70.00%, OEE_eff = 90.00%, TEEP = 63.00% (delta = -9.00 pp)
      * Factor contribs: U_plan = -9.00 pp, OEE = 0.00 pp (exact closure!)
      * Shift contribs (equal capacity weights 0.5 / 0.5):
        - Day shift:   (66.0 - 72.0) * 0.5 = -3.00 pp
        - Night shift: (60.0 - 72.0) * 0.5 = -6.00 pp
        - Sum = -9.00 pp (exact closure!)
    - Historical days before target have tiny deterministic jitter (+/-0.5 pp) on non-base days so MAD > 0.
    """
    conn = _init_db(db_path)
    control_lines = ("L02", "L03", "L04") if include_control_lines else ()
    try:
        lines = [("F01", "L01", "Synthetic Foam Line A03", "molding", 1.0)]
        for lc in control_lines:
            lines.append(("F01", lc, f"Synthetic Control Line {lc}", "molding", 1.0))
        if include_missing_shift_line:
            lines.append(("F01", "L_PARTIAL", "Synthetic Partial Line B02", "molding", 1.0))

        conn.executemany(
            "INSERT INTO synth_line_master (factory_code, line_code, line_name, line_type, std_slots, line_state) "
            "VALUES (?, ?, ?, ?, ?, 'active')",
            lines,
        )
        conn.execute("INSERT INTO synth_carrier_factors (part_code, conv_factor) VALUES ('P01', 1.0)")

        t_date = date.fromisoformat(target_period)
        b_date = date.fromisoformat(base_period)
        if num_days == 2:
            all_dates = [b_date, t_date]
        else:
            start_d = min(b_date, t_date - timedelta(days=num_days - 1))
            total_span = (t_date - start_d).days + 1
            all_dates = [start_d + timedelta(days=i) for i in range(total_span)]

        jitter_seq = [0.0, 0.4, -0.3, 0.5, -0.4, 0.2, -0.2, 0.3, -0.5, 0.1]

        for idx, d in enumerate(all_dates):
            ds_str = d.isoformat()
            next_str = (d + timedelta(days=1)).isoformat()

            # --- Target Line L01 ---
            if d == t_date:
                # Day: 528 min = 31680s; Night: 480 min = 28800s; OEE = 90%
                shift_specs = [
                    ("day", f"{ds_str} 08:00:00", f"{ds_str} 20:00:00", 34560.0, 2880.0, 495.2, 20.0),
                    ("night", f"{ds_str} 20:00:00", f"{next_str} 08:00:00", 34560.0, 5760.0, 452.0, 20.0),
                ]
            elif d == b_date:
                # Exact 80% * 90% = 72% on both shifts
                shift_specs = [
                    ("day", f"{ds_str} 08:00:00", f"{ds_str} 20:00:00", 34560.0, 0.0, 538.4, 20.0),
                    ("night", f"{ds_str} 20:00:00", f"{next_str} 08:00:00", 34560.0, 0.0, 538.4, 20.0),
                ]
            else:
                j_min = jitter_seq[idx % len(jitter_seq)] * 4.0  # small variation +/-2 min
                plan_run_s = (576.0 + j_min) * 60.0
                good_c = (plan_run_s / 60.0) * 0.90
                shift_specs = [
                    ("day", f"{ds_str} 08:00:00", f"{ds_str} 20:00:00", plan_run_s, 0.0, good_c + 20.0, 20.0),
                    ("night", f"{ds_str} 20:00:00", f"{next_str} 08:00:00", plan_run_s, 0.0, good_c + 20.0, 20.0),
                ]

            for sh, st_ts, en_ts, p_open, p_stop, actual_out, scrap_c in shift_specs:
                p_run = max(p_open - p_stop, 0.0)
                conn.execute(
                    "INSERT INTO synth_line_production "
                    "(factory_code, line_code, stat_date, shift_code, shift_start_ts, shift_end_ts, "
                    " plan_open_sec, plan_stop_sec, actual_open_sec, actual_run_sec, cycle_sec, "
                    " plan_carriers, trial_carriers, actual_output, total_cycles, is_valid) "
                    "VALUES ('F01', 'L01', ?, ?, ?, ?, ?, ?, ?, ?, 60.0, 1.0, 0.0, ?, 100.0, 1)",
                    (ds_str, sh, st_ts, en_ts, p_open, p_stop, p_open, p_run * 0.9, actual_out),
                )
                if scrap_c > 0:
                    conn.execute(
                        "INSERT INTO synth_scrap_events "
                        "(factory_code, line_code, stat_date, shift_code, part_code, scrap_parts) "
                        "VALUES ('F01', 'L01', ?, ?, 'P01', ?)",
                        (ds_str, sh, scrap_c),
                    )

            # --- Control Lines L02..L04 (stable at ~76% TEEP across all days) ---
            for c_idx, lc in enumerate(control_lines):
                c_jitter = jitter_seq[(idx + c_idx) % len(jitter_seq)] * 2.0
                p_run_s = (608.0 + c_jitter) * 60.0  # ~84.4% U * 90% OEE = ~76%
                if d in (b_date, t_date):
                    p_run_s = 608.0 * 60.0
                good_c = (p_run_s / 60.0) * 0.90
                for sh, st_ts, en_ts in (
                    ("day", f"{ds_str} 08:00:00", f"{ds_str} 20:00:00"),
                    ("night", f"{ds_str} 20:00:00", f"{next_str} 08:00:00"),
                ):
                    conn.execute(
                        "INSERT INTO synth_line_production "
                        "(factory_code, line_code, stat_date, shift_code, shift_start_ts, shift_end_ts, "
                        " plan_open_sec, plan_stop_sec, actual_open_sec, actual_run_sec, cycle_sec, "
                        " plan_carriers, trial_carriers, actual_output, total_cycles, is_valid) "
                        "VALUES ('F01', ?, ?, ?, ?, ?, ?, 0.0, ?, ?, 60.0, 1.0, 0.0, ?, 100.0, 1)",
                        (lc, ds_str, sh, st_ts, en_ts, p_run_s, p_run_s, p_run_s * 0.9, good_c + 10.0),
                    )
                    conn.execute(
                        "INSERT INTO synth_scrap_events "
                        "(factory_code, line_code, stat_date, shift_code, part_code, scrap_parts) "
                        "VALUES ('F01', ?, ?, ?, 'P01', 10.0)",
                        (lc, ds_str, sh),
                    )

            # --- Partial line (only day shift on target_period, missing night shift) ---
            if include_missing_shift_line:
                shifts_to_write = ["day"] if d == t_date else ["day", "night"]
                for sh in shifts_to_write:
                    st_ts = f"{ds_str} 08:00:00" if sh == "day" else f"{ds_str} 20:00:00"
                    en_ts = f"{ds_str} 20:00:00" if sh == "day" else f"{next_str} 08:00:00"
                    conn.execute(
                        "INSERT INTO synth_line_production "
                        "(factory_code, line_code, stat_date, shift_code, shift_start_ts, shift_end_ts, "
                        " plan_open_sec, plan_stop_sec, actual_open_sec, actual_run_sec, cycle_sec, "
                        " plan_carriers, trial_carriers, actual_output, total_cycles, is_valid) "
                        "VALUES ('F01', 'L_PARTIAL', ?, ?, ?, ?, 34560.0, 0.0, 34560.0, 31104.0, 60.0, 1.0, 0.0, 528.4, 100.0, 1)",
                        (ds_str, sh, st_ts, en_ts),
                    )

            # --- Events ---
            if include_events:
                # Background routine event occurring across ALL lines on ALL days
                for lc in ("L01", *control_lines):
                    conn.execute(
                        "INSERT INTO synth_line_events "
                        "(factory_code, line_code, shift_code, event_time, end_time, event_type, severity, work_order_id, revision, summary, operator_phone) "
                        "VALUES ('F01', ?, 'day', ?, ?, 'ROUTINE_CALIBRATION', 'INFO', ?, 1, 'Daily startup calibration', '13900001111')",
                        (lc, f"{ds_str} 08:05:00", f"{ds_str} 08:15:00", f"WO-CAL-{lc}-{ds_str}"),
                    )
                # Target-day specific schedule reduction event ONLY on L01 (never in history!)
                if d == t_date:
                    conn.execute(
                        "INSERT INTO synth_line_events "
                        "(factory_code, line_code, shift_code, event_time, end_time, event_type, severity, work_order_id, revision, summary, operator_phone) "
                        "VALUES ('F01', 'L01', 'night', ?, ?, 'SCHEDULE_REDUCTION', 'WARN', 'WO-SCH-001', 1, 'Night shift schedule reduced by 96 min', '13900002222')",
                        (f"{ds_str} 20:00:00", f"{ds_str} 21:36:00"),
                    )
                    # Overlapping/updated event on same work_order_id to test deduplication
                    conn.execute(
                        "INSERT INTO synth_line_events "
                        "(factory_code, line_code, shift_code, event_time, end_time, event_type, severity, work_order_id, revision, summary, operator_phone) "
                        "VALUES ('F01', 'L01', 'day', ?, ?, 'SCHEDULE_REDUCTION', 'WARN', 'WO-SCH-002', 2, 'Day shift schedule reduced by 48 min', '13900002222')",
                        (f"{ds_str} 11:00:00", f"{ds_str} 11:48:00"),
                    )

        conn.commit()
    finally:
        conn.close()

    return CanonicalTeepScenario(
        db_path=db_path,
        factory_code="F01",
        target_line="L01",
        control_lines=control_lines,
        base_period=base_period,
        target_period=target_period,
        expected_base_teep=Decimal("72.00"),
        expected_target_teep=Decimal("63.00"),
        expected_delta_pp=Decimal("-9.00"),
        expected_u_plan_base=Decimal("80.00"),
        expected_u_plan_target=Decimal("70.00"),
        expected_u_plan_contrib_pp=Decimal("-9.00"),
        expected_oee_base=Decimal("90.00"),
        expected_oee_target=Decimal("90.00"),
        expected_oee_contrib_pp=Decimal("0.00"),
        expected_day_shift_contrib_pp=Decimal("-3.00"),
        expected_night_shift_contrib_pp=Decimal("-6.00"),
    )
