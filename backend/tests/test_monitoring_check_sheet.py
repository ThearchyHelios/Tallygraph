"""Comprehensive Automated Verification Suite (`test_monitoring_check_sheet.py`).

Independently verifies every requirement of ("一张可以自行检查的归因单"):
1. Manufacturing TEEP (1 line 2 periods -> multi-line multi-day batch check sheet) with
   independently hand-computed expectations covering ALL 10 edge cases:
   - same-shift split rows (no daily capacity double-counting)
   - cross-period scrap (strict production-date scoping)
   - night shift crossing midnight (08:00 cutoff)
   - planned shutdown (`calendar_tags` -> `calendar_incomparable`)
   - changeover (`calendar_tags` tagged & comparability checked)
   - zero denominator (`zero_denominator` -> `insufficient_data`, attribution blocked)
   - missing data (`no_data` -> `insufficient_data`, attribution blocked)
   - late arrival / incomplete period (`unsettled_period` / `incomplete_period`)
   - same-name objects across parents (`F01/L01` vs `F02/L01` composite key isolation)
   - no matching events (cleanly reports zero hits & pending onsite confirmation)
   Plus: external reference mismatch failure blocking, factor vs dimension separation,
   and full traceable event clue provenance.
2. Second industry — 100% renamed Logistics SLA published from a blank workspace
   consumed directly by single & batch check sheets, PLUS `observation_only` boundary
   when external reference is missing and caliber lacks independent recomputation.
3. 5-Surface Single-Source Consistency on the SAME `run_id`:
   Detail API == Evidence Drawer == Follow-Up Q&A == Controlled Re-Evaluation == Weekly Report,
   PLUS strict restricted-user (`role="user"`) redaction & cross-user 403 isolation across all 5 surfaces.
"""
from __future__ import annotations

from datetime import date, timedelta
from io import BytesIO
import json
from pathlib import Path
import sqlite3
from typing import Any

from httpx import ASGITransport, AsyncClient
import openpyxl
import pytest
from sqlalchemy import select

from app.api import deps
from app.api.deps import Principal
from app.core.config import settings
from app.data import introspect as introspect_mod
from app.data.entities import create_entity
from app.data.semantic_metrics import create_metric
from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.main import app as fastapi_app
from app.modeling.samples import build_sample_file
from tests.appdb import isolated_sqlite_app_db

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _build_mfg_edge_sqlite(db_path: Path) -> None:
    """Build an isolated synthetic manufacturing SQLite DB containing all 10 edge cases.

    Independently hand-computed ground truth (NEVER derived from product code):
    - F01/L01 normal days (e.g. 2026-11-23):
      * Same-shift split rows on DAY shift: row1(40, cap=180) + row2(28, cap=180) = 68;
        NIGHT shift: row3(66, cap=180). Daily capacity ceiling = MAX(180) = 180 (NOT 540!).
      * Scrap on prod_date=2026-11-23: 4 (recorded 2026-11-24 09:00 -> cross-period record_date!).
      * Extra scrap on prod_date=2026-11-24: 4 (MUST NOT leak into 2026-11-23!).
      * Exact TEEP(F01/L01, 2026-11-23) = (68 + 66 - 4) / 180 * 100 = 130 / 180 * 100 = 72.2222% -> 72.22%.
      * Exact DAY net = (68 - 2) / 180 = 36.67%, NIGHT net = (66 - 2) / 180 = 35.56%.
    - F01/L01 anomaly day 2026-11-30:
      * DAY shift: 66 (cap=180), NIGHT shift: 50 (cap=180); total gross = 116; scrap = 4 (DAY=2, NIGHT=2).
      * Exact TEEP(F01/L01, 2026-11-30) = (116 - 4) / 180 * 100 = 112 / 180 * 100 = 62.2222% -> 62.22%.
      * Exact Delta = -10.00pp (DAY contribution = -1.11pp, NIGHT contribution = -8.89pp).
      * Matching event in mfg_line_events: EV-F01-L01-STOP at 2026-11-30 22:15:00+08:00 (night shift, factory F01, line L01, UNPLANNED_STOP, 48 min).
    - F02/L01 same-name line in second factory on 2026-11-30:
      * DAY=70, NIGHT=68, cap=180, scrap=2 -> TEEP = 136 / 180 = 75.56%.
      * Matching event: EV-F02-L01-PWR at 2026-11-30 14:00:00+08:00 (factory F02, line L01, POWER_FAULT).
        MUST NEVER bleed into F01/L01 diagnosis!
    - F01/L02 no-event line on 2026-11-23 & 2026-11-30:
      * 2026-11-23: DAY=68, NIGHT=68, cap=180, scrap=2 -> 134/180 = 74.44%.
      * 2026-11-30: DAY=64, NIGHT=60, cap=180, scrap=2 -> 122/180 = 67.78% (ZERO events in mfg_line_events!).
    - F01/L03 zero-denominator line on 2026-11-26:
      * DAY=0, NIGHT=0, theory_qty=0 -> zero_denominator!
    - F01/L01 incomplete / late-arrival day 2026-11-19:
      * Only DAY shift present (NIGHT shift missing!).
    - F01/L01 missing day 2026-12-20:
      * Zero rows!
    """
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.executescript(
        """
        CREATE TABLE mfg_shift_prod (
            row_id TEXT PRIMARY KEY,
            prod_date TEXT NOT NULL,
            factory_code TEXT NOT NULL,
            line_code TEXT NOT NULL,
            shift_code TEXT NOT NULL,
            shift_start_ts TEXT NOT NULL,
            shift_end_ts TEXT NOT NULL,
            gross_qty REAL NOT NULL,
            planned_qty REAL NOT NULL,
            theory_qty REAL NOT NULL
        );
        CREATE TABLE mfg_scrap_log (
            scrap_id TEXT PRIMARY KEY,
            prod_date TEXT NOT NULL,
            record_date TEXT NOT NULL,
            factory_code TEXT NOT NULL,
            line_code TEXT NOT NULL,
            shift_code TEXT NOT NULL,
            scrap_qty REAL NOT NULL
        );
        CREATE TABLE mfg_line_events (
            event_id TEXT PRIMARY KEY,
            event_ts TEXT NOT NULL,
            factory_code TEXT NOT NULL,
            line_code TEXT NOT NULL,
            event_type TEXT NOT NULL,
            duration_min REAL NOT NULL,
            note TEXT NOT NULL
        );
        """
    )

    prod_rows: list[tuple[Any, ...]] = []
    scrap_rows: list[tuple[Any, ...]] = []
    # Build 20 days of clean baseline history (2026-11-11 .. 2026-11-30)
    d0 = date(2026, 11, 11)
    rid = 1
    sid = 1
    for i in range(20):
        cur_d = d0 + timedelta(days=i)
        ds = cur_d.isoformat()
        next_ds = (cur_d + timedelta(days=1)).isoformat()

        # F01/L01
        if ds == "2026-11-19":
            # Missing NIGHT shift (late arrival / incomplete sub-grain)
            prod_rows.append((f"P{rid}", ds, "F01", "L01", "DAY", f"{ds} 08:00:00+08:00", f"{ds} 20:00:00+08:00", 68.0, 150.0, 180.0))
            rid += 1
            scrap_rows.append((f"S{sid}", ds, ds, "F01", "L01", "DAY", 2.0))
            sid += 1
        elif ds == "2026-11-23":
            # Same-shift split rows on DAY (40 + 28 = 68, BOTH carry daily cap 180!) + NIGHT (66, crosses midnight!)
            prod_rows.append((f"P{rid}", ds, "F01", "L01", "DAY", f"{ds} 08:00:00+08:00", f"{ds} 14:00:00+08:00", 40.0, 90.0, 180.0))
            rid += 1
            prod_rows.append((f"P{rid}", ds, "F01", "L01", "DAY", f"{ds} 14:00:00+08:00", f"{ds} 20:00:00+08:00", 28.0, 60.0, 180.0))
            rid += 1
            prod_rows.append((f"P{rid}", ds, "F01", "L01", "NIGHT", f"{ds} 20:00:00+08:00", f"{next_ds} 07:30:00+08:00", 66.0, 150.0, 180.0))
            rid += 1
            # Cross-period scrap recorded next day (record_date=2026-11-24, prod_date=2026-11-23)!
            scrap_rows.append((f"S{sid}", ds, next_ds, "F01", "L01", "DAY", 2.0))
            sid += 1
            scrap_rows.append((f"S{sid}", ds, next_ds, "F01", "L01", "NIGHT", 2.0))
            sid += 1
        elif ds == "2026-11-30":
            # Target anomaly day: gross 66 + 50 = 116, scrap 4 -> net 112 / 180 = 62.22% (-10.00pp)
            prod_rows.append((f"P{rid}", ds, "F01", "L01", "DAY", f"{ds} 08:00:00+08:00", f"{ds} 20:00:00+08:00", 66.0, 150.0, 180.0))
            rid += 1
            prod_rows.append((f"P{rid}", ds, "F01", "L01", "NIGHT", f"{ds} 20:00:00+08:00", f"{next_ds} 07:30:00+08:00", 50.0, 130.0, 180.0))
            rid += 1
            scrap_rows.append((f"S{sid}", ds, ds, "F01", "L01", "DAY", 2.0))
            sid += 1
            scrap_rows.append((f"S{sid}", ds, next_ds, "F01", "L01", "NIGHT", 2.0))
            sid += 1
        else:
            prod_rows.append((f"P{rid}", ds, "F01", "L01", "DAY", f"{ds} 08:00:00+08:00", f"{ds} 20:00:00+08:00", 68.0, 150.0, 180.0))
            rid += 1
            prod_rows.append((f"P{rid}", ds, "F01", "L01", "NIGHT", f"{ds} 20:00:00+08:00", f"{next_ds} 07:30:00+08:00", 66.0, 150.0, 180.0))
            rid += 1
            scrap_rows.append((f"S{sid}", ds, ds, "F01", "L01", "DAY", 2.0))
            sid += 1
            scrap_rows.append((f"S{sid}", ds, ds, "F01", "L01", "NIGHT", 2.0))
            sid += 1

        # F01/L02 (no matching events on 2026-11-30)
        l02_day = 64.0 if ds == "2026-11-30" else 68.0
        l02_night = 60.0 if ds == "2026-11-30" else 68.0
        prod_rows.append((f"P{rid}", ds, "F01", "L02", "DAY", f"{ds} 08:00:00+08:00", f"{ds} 20:00:00+08:00", l02_day, 150.0, 180.0))
        rid += 1
        prod_rows.append((f"P{rid}", ds, "F01", "L02", "NIGHT", f"{ds} 20:00:00+08:00", f"{next_ds} 07:30:00+08:00", l02_night, 150.0, 180.0))
        rid += 1
        scrap_rows.append((f"S{sid}", ds, ds, "F01", "L02", "DAY", 1.0))
        sid += 1
        scrap_rows.append((f"S{sid}", ds, ds, "F01", "L02", "NIGHT", 1.0))
        sid += 1

        # F01/L03 (zero denominator on 2026-11-26!)
        cap_l03 = 0.0 if ds == "2026-11-26" else 180.0
        qty_l03 = 0.0 if ds == "2026-11-26" else 66.0
        prod_rows.append((f"P{rid}", ds, "F01", "L03", "DAY", f"{ds} 08:00:00+08:00", f"{ds} 20:00:00+08:00", qty_l03, cap_l03, cap_l03))
        rid += 1
        prod_rows.append((f"P{rid}", ds, "F01", "L03", "NIGHT", f"{ds} 20:00:00+08:00", f"{next_ds} 07:30:00+08:00", qty_l03, cap_l03, cap_l03))
        rid += 1

        # F02/L01 (same-name line L01 in second factory F02!)
        prod_rows.append((f"P{rid}", ds, "F02", "L01", "DAY", f"{ds} 08:00:00+08:00", f"{ds} 20:00:00+08:00", 70.0, 155.0, 180.0))
        rid += 1
        prod_rows.append((f"P{rid}", ds, "F02", "L01", "NIGHT", f"{ds} 20:00:00+08:00", f"{next_ds} 07:30:00+08:00", 68.0, 155.0, 180.0))
        rid += 1
        scrap_rows.append((f"S{sid}", ds, ds, "F02", "L01", "DAY", 1.0))
        sid += 1
        scrap_rows.append((f"S{sid}", ds, ds, "F02", "L01", "NIGHT", 1.0))
        sid += 1

    cur.executemany("INSERT INTO mfg_shift_prod VALUES (?,?,?,?,?,?,?,?,?,?)", prod_rows)
    cur.executemany("INSERT INTO mfg_scrap_log VALUES (?,?,?,?,?,?,?)", scrap_rows)

    # Events: F01/L01 gets UNPLANNED_STOP on 2026-11-30 night shift (before 08:00 next day cutoff -> 2026-11-30!)
    # F02/L01 gets POWER_FAULT on 2026-11-30 -> MUST NEVER leak into F01/L01!
    # F01/L02 gets ZERO events!
    event_rows = [
        ("EV-F01-L01-STOP", "2026-11-30 22:15:00+08:00", "F01", "L01", "UNPLANNED_STOP", 48.0, "发泡机夜班非计划停机 48 分钟"),
        ("EV-F02-L01-PWR", "2026-11-30 14:00:00+08:00", "F02", "L01", "POWER_FAULT", 35.0, "二厂同名产线供电波动"),
        # Historical routine event on F01/L01 (baseline history so lift/self-history works!)
        ("EV-F01-L01-HIST-1", "2026-11-15 10:00:00+08:00", "F01", "L01", "ROUTINE_CHECK", 10.0, "日常巡检"),
        ("EV-F01-L01-HIST-2", "2026-11-18 10:00:00+08:00", "F01", "L01", "ROUTINE_CHECK", 10.0, "日常巡检"),
    ]
    cur.executemany("INSERT INTO mfg_line_events VALUES (?,?,?,?,?,?,?)", event_rows)
    conn.commit()
    conn.close()


async def _register_mfg_metric_and_factors(session, db_path: Path) -> tuple[str, str]:
    """Register datasource + TEEP metric + 2 multiplicative factors + composite-key entity."""
    ds = DataSource(
        name="cs_mfg_edge_db",
        kind="sqlite",
        database=str(db_path),
        readonly=True,
        enabled=True,
        description="synthetic manufacturing edge-case DB",
    )
    session.add(ds)
    await session.flush()
    ds.schema_cache = await introspect_mod.introspect(ds)
    await session.commit()

    await create_entity(
        session,
        {
            "key": "mfg_line_ent",
            "label": "制造产线",
            "description": "按工厂+产线复合主键隔离的产线实体",
            "bindings": [
                {
                    "source_id": ds.id,
                    "source_name": ds.name,
                    "table_name": "mfg_shift_prod",
                    "column_name": "line_code",
                    "label_column": "line_code",
                }
            ],
            "event_bindings": [
                {
                    "source_id": ds.id,
                    "source_name": ds.name,
                    "table_name": "mfg_line_events",
                    "entity_column": "line_code",
                    "parent_scope_columns": {"factory_code": "factory_code"},
                    "timestamp_column": "event_ts",
                    "event_type_column": "event_type",
                    "record_id_column": "event_id",
                    "timezone": "Asia/Shanghai",
                    "business_day_cutoff_hour": 8,
                    "calendar_ref": "factory_2shift",
                    "event_window_lag_periods": 0,
                    "rule_version": "cs-mfg-v1",
                    "rule_source": "business_confirmed",
                    "timestamp_kind": "offset_aware",
                }
            ],
        },
    )

    # Factor 1: Plan Utilization = SUM(planned_qty) / SUM(daily_cap)
    # Wait: planned_qty per day = 300? Better make multiplicative closure exact:
    # TEEP = (net_good / theory) = (net_good / planned) * (planned / theory)
    # Use daily MAX(theory_qty) & MAX(planned_qty) where planned_qty per shift is additive -> SUM(planned_qty)/2?
    # Simplest exact closure: factor1 = net_good / gross_qty (Yield), factor2 = gross_qty / theory_qty (Output Rate)
    # Yield * Output Rate = (net_good / gross_qty) * (gross_qty / theory_qty) == net_good / theory_qty == TEEP!
    teep_tpl = """
    WITH _daily AS (
        SELECT
            prod_date,
            factory_code,
            line_code,
            shift_code,
            SUM(gross_qty) AS gross_qty,
            MAX(theory_qty) AS cap_qty
        FROM mfg_shift_prod
        WHERE {{where}}
        GROUP BY prod_date, factory_code, line_code, shift_code
    ),
    _cap AS (
        SELECT prod_date, factory_code, line_code, MAX(cap_qty) AS day_cap, COUNT(*) AS shift_cnt
        FROM _daily
        GROUP BY prod_date, factory_code, line_code
    ),
    _scrap AS (
        SELECT prod_date AS s_date, factory_code AS s_factory, line_code AS s_line, shift_code AS s_shift, SUM(scrap_qty) AS scrap_qty
        FROM mfg_scrap_log
        WHERE {{where}}
        GROUP BY prod_date, factory_code, line_code, shift_code
    ),
    _joined AS (
        SELECT
            d.prod_date,
            d.factory_code,
            d.line_code,
            d.shift_code,
            d.gross_qty,
            COALESCE(s.scrap_qty, 0) AS scrap_qty,
            CAST(c.day_cap AS REAL) / NULLIF(c.shift_cnt, 0) AS day_cap_alloc
        FROM _daily d
        JOIN _cap c ON c.prod_date = d.prod_date AND c.factory_code = d.factory_code AND c.line_code = d.line_code
        LEFT JOIN _scrap s ON s.s_date = d.prod_date AND s.s_factory = d.factory_code AND s.s_line = d.line_code AND s.s_shift = d.shift_code
    )
    SELECT {{select_dims}}
        CASE WHEN SUM(day_cap_alloc) > 0
             THEN (SUM(gross_qty) - SUM(scrap_qty)) * 100.0 / SUM(day_cap_alloc)
             ELSE NULL END AS value
    FROM _joined
    {{group_by}}
    """
    yield_tpl = """
    WITH _daily AS (
        SELECT prod_date, factory_code, line_code, shift_code, SUM(gross_qty) AS gross_qty
        FROM mfg_shift_prod WHERE {{where}} GROUP BY prod_date, factory_code, line_code, shift_code
    ),
    _scrap AS (
        SELECT prod_date AS s_date, factory_code AS s_factory, line_code AS s_line, shift_code AS s_shift, SUM(scrap_qty) AS scrap_qty
        FROM mfg_scrap_log WHERE {{where}} GROUP BY prod_date, factory_code, line_code, shift_code
    ),
    _joined AS (
        SELECT d.prod_date, d.factory_code, d.line_code, d.shift_code, d.gross_qty, COALESCE(s.scrap_qty, 0) AS scrap_qty
        FROM _daily d
        LEFT JOIN _scrap s ON s.s_date = d.prod_date AND s.s_factory = d.factory_code AND s.s_line = d.line_code AND s.s_shift = d.shift_code
    )
    SELECT {{select_dims}}
        CASE WHEN SUM(gross_qty) > 0 THEN (SUM(gross_qty) - SUM(scrap_qty)) * 100.0 / SUM(gross_qty) ELSE NULL END AS value
    FROM _joined
    {{group_by}}
    """
    output_rate_tpl = """
    WITH _daily AS (
        SELECT prod_date, factory_code, line_code, shift_code, SUM(gross_qty) AS gross_qty, MAX(theory_qty) AS cap_qty
        FROM mfg_shift_prod WHERE {{where}} GROUP BY prod_date, factory_code, line_code, shift_code
    ),
    _cap AS (
        SELECT prod_date, factory_code, line_code, MAX(cap_qty) AS day_cap, COUNT(*) AS shift_cnt
        FROM _daily GROUP BY prod_date, factory_code, line_code
    ),
    _joined AS (
        SELECT d.prod_date, d.factory_code, d.line_code, d.shift_code, d.gross_qty,
               CAST(c.day_cap AS REAL) / NULLIF(c.shift_cnt, 0) AS day_cap_alloc
        FROM _daily d
        JOIN _cap c ON c.prod_date = d.prod_date AND c.factory_code = d.factory_code AND c.line_code = d.line_code
    )
    SELECT {{select_dims}}
        CASE WHEN SUM(day_cap_alloc) > 0 THEN SUM(gross_qty) * 100.0 / SUM(day_cap_alloc) ELSE NULL END AS value
    FROM _joined
    {{group_by}}
    """
    dims = [
        {"key": "factory_code", "label": "工厂", "column": "factory_code"},
        {"key": "line_code", "label": "产线", "column": "line_code", "entity_key": "mfg_line_ent"},
        {"key": "shift_code", "label": "班次", "column": "shift_code"},
    ]
    await create_metric(
        session,
        {
            "key": "cs_mfg_yield",
            "name": "良品率",
            "unit": "%",
            "source_id": ds.id,
            "calc_mode": "sql_template",
            "table_name": "mfg_shift_prod",
            "sql_template": yield_tpl,
            "date_column": "prod_date",
            "dimensions": dims,
            "default_time_grain": "day",
            "status": "enabled",
        },
    )
    await create_metric(
        session,
        {
            "key": "cs_mfg_output_rate",
            "name": "产出负荷率",
            "unit": "%",
            "source_id": ds.id,
            "calc_mode": "sql_template",
            "table_name": "mfg_shift_prod",
            "sql_template": output_rate_tpl,
            "date_column": "prod_date",
            "dimensions": dims,
            "default_time_grain": "day",
            "status": "enabled",
        },
    )
    await create_metric(
        session,
        {
            "key": "cs_mfg_teep",
            "name": "产线 TEEP",
            "unit": "%",
            "source_id": ds.id,
            "calc_mode": "sql_template",
            "table_name": "mfg_shift_prod",
            "sql_template": teep_tpl,
            "date_column": "prod_date",
            "dimensions": dims,
            "default_time_grain": "day",
            "status": "enabled",
            "links": [
                {
                    "kind": "factor",
                    "target_metric_key": "cs_mfg_yield",
                    "role": "multiplier",
                    "status": "confirmed",
                    "applicable_scope": {
                        "scope_mode": "restricted",
                        "verified_scopes": [
                            {"factory_code": "F01", "line_code": "L01"},
                            {"factory_code": "F01", "line_code": "L02"},
                            {"factory_code": "F02", "line_code": "L01"},
                        ],
                        "excluded_scopes": [
                            {"scope": {"factory_code": "F01", "line_code": "L03"}, "reason": "存在零分母停产日"},
                        ],
                    },
                },
                {
                    "kind": "factor",
                    "target_metric_key": "cs_mfg_output_rate",
                    "role": "multiplier",
                    "status": "confirmed",
                    "applicable_scope": {
                        "scope_mode": "restricted",
                        "verified_scopes": [
                            {"factory_code": "F01", "line_code": "L01"},
                            {"factory_code": "F01", "line_code": "L02"},
                            {"factory_code": "F02", "line_code": "L01"},
                        ],
                        "excluded_scopes": [
                            {"scope": {"factory_code": "F01", "line_code": "L03"}, "reason": "存在零分母停产日"},
                        ],
                    },
                },
            ],
        },
    )
    await session.commit()
    return ds.id, "cs_mfg_teep"


MFG_RECONCILE_SPEC: dict[str, Any] = {
    "fact_table": "mfg_shift_prod",
    "period_column": "prod_date",
    "scope_columns": {"factory_code": "factory_code", "line_code": "line_code", "shift_code": "shift_code"},
    "grain_columns": ["prod_date", "factory_code", "line_code", "shift_code"],
    "sub_grain_column": "shift_code",
    "expected_sub_grains": ["DAY", "NIGHT"],
    "allow_split_rows_in_grain": True,
    "split_row_key_columns": ["prod_date", "factory_code", "line_code", "shift_code", "shift_start_ts", "shift_end_ts"],
    "numerator_sql": "SUM(f.gross_qty)",
    "denominator_sql": "MAX(f.theory_qty)",
    "denominator_dedup_column": "theory_qty",
    "denominator_dedup_grain": ["prod_date", "factory_code", "line_code"],
    "deduction_table": "mfg_scrap_log",
    "deduction_period_column": "prod_date",
    "deduction_scope_columns": {"factory_code": "factory_code", "line_code": "line_code", "shift_code": "shift_code"},
    "deduction_amount_sql": "SUM(b.scrap_qty)",
    "scale": "percent",
    "physical_bounds": [0.0, 100.0],
}


@pytest.fixture
async def iso_check_sheet_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AGENTLAB_DISABLE_DOTENV", "1")
    async with isolated_sqlite_app_db(tmp_path) as session:
        async with AsyncClient(
            transport=ASGITransport(app=fastapi_app),
            base_url="http://test",
        ) as client:
            yield session, client, tmp_path


def _assert_no_sensitive_leaks(obj: Any, *, forbidden_substrings: tuple[str, ...]) -> None:
    """Recursively verify zero SQL/table/source leaks inside restricted API responses."""
    import json

    blob = json.dumps(obj, ensure_ascii=False)
    for tok in forbidden_substrings:
        assert tok not in blob, f"Restricted response leaked forbidden token {tok!r}!"


# ---------------------------------------------------------------------------
# Test 1: Manufacturing TEEP — 1 line 2 periods + Multi-line Multi-day + All 10 Edge Cases
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_check_sheet_manufacturing_teep_all_10_edges_and_batch_matrix(iso_check_sheet_env):
    session, client, tmp_path = iso_check_sheet_env
    mfg_db = tmp_path / "cs_mfg.db"
    _build_mfg_edge_sqlite(mfg_db)
    _, metric_key = await _register_mfg_metric_and_factors(session, mfg_db)

    # 1. Single line, 2 periods WITH independent external reference -> covers:
    #    same-shift split rows (2026-11-23), cross-period scrap, night shift (2026-11-30),
    #    same-name cross-parent isolation (F01/L01 vs F02/L01), factor vs dimension separation,
    #    and traceable event clue!
    res = await client.post(
        "/api/monitoring/checks?background=false",
        json={
            "metric_key": metric_key,
            "scope": {"factory_code": "F01", "line_code": "L01"},
            "base_period": "2026-11-23",
            "target_period": "2026-11-30",
            "mode": "diagnose",
            "force_drill": True,
            "tolerance_pp": 0.05,
            "expected_values": {"2026-11-23": 72.22, "2026-11-30": 62.22},
            "expected_source": "独立手工核算日报",
            "reconcile_spec": MFG_RECONCILE_SPEC,
        },
    )
    assert res.status_code == 200, res.text
    rep = res.json()
    cs = rep["check_sheet"]
    assert cs["status"] == "verified"
    assert cs["verification_basis"] == "external_reference_and_independent"
    assert cs["observation_only"] is False
    assert cs["attribution_allowed"] is True
    assert cs["unit"] == "%"
    assert cs["delta_unit"] == "个百分点"
    assert cs["rounding"]["decimals"] == 2
    assert cs["tolerance"] == 0.05
    assert cs["external_reference_provided"] is True
    assert cs["external_reference_source"] == "独立手工核算日报"
    assert "严禁" in cs["perspectives_separation_note"]

    b_row, t_row = cs["periods"][0], cs["periods"][1]
    assert b_row["period"] == "2026-11-23" and b_row["primary_value"] == 72.22
    assert b_row["independent_value"] == 72.22 and b_row["external_reference"] == 72.22
    assert b_row["numerator"] == 130.0 and b_row["denominator"] == 180.0 and b_row["deduction"] == 4.0
    assert abs(b_row["diff_vs_reference"]) <= 0.05 and abs(b_row["diff_vs_independent"]) <= 0.05
    assert b_row["status"] == "verified"

    assert t_row["period"] == "2026-11-30" and t_row["primary_value"] == 62.22
    assert t_row["independent_value"] == 62.22 and t_row["external_reference"] == 62.22
    assert t_row["numerator"] == 112.0 and t_row["denominator"] == 180.0 and t_row["deduction"] == 4.0
    assert cs["period_delta"]["delta"] == -10.0

    # Separate perspectives: L1 multiplicative factors closed (-10.00pp) AND L2 shift breakdown closed (-10.00pp)
    fd = rep["factor_decomposition"]
    assert fd["performed"] is True and fd["closure_verified"] is True
    assert abs(sum(f["contribution_display"] for f in fd["factors"]) - (-10.0)) <= 0.05

    shift_bd = next(b for b in rep["dimension_breakdowns"] if b["dimension_key"] == "shift_code")
    by_shift = {it["slice"]: it["contribution_display"] for it in shift_bd["top_items"]}
    assert abs(by_shift["NIGHT"] - (-8.89)) <= 0.05
    assert abs(by_shift["DAY"] - (-1.11)) <= 0.05

    # Event clue traceability & cross-factory same-name isolation (F01/L01 sees UNPLANNED_STOP, NEVER F02's POWER_FAULT!)
    ev_assocs = [a for a in rep["conclusions"]["evidenced_associations"] if a.get("kind") == "enriched_event"]
    ev_types = [a["event_type"] for a in ev_assocs]
    assert "UNPLANNED_STOP" in ev_types
    assert "POWER_FAULT" not in ev_types
    ev0 = next(a for a in ev_assocs if a["event_type"] == "UNPLANNED_STOP")
    assert "F01" in str(ev0.get("full_object_label") or "") and "L01" in str(ev0.get("full_object_label") or "")
    assert ev0.get("business_period") == "2026-11-30"
    assert ev0.get("event_timestamp") and ev0.get("rule_version") == "cs-mfg-v1"
    assert ev0.get("source_record_id") == "EV-F01-L01-STOP"
    assert len(rep["conclusions"]["pending_verification"]) >= 1

    # 2. Negative test: External reference mismatch (> tolerance) -> blocked_failed, attribution suppressed!
    res_mismatch = await client.post(
        "/api/monitoring/checks?background=false",
        json={
            "metric_key": metric_key,
            "scope": {"factory_code": "F01", "line_code": "L01"},
            "base_period": "2026-11-23",
            "target_period": "2026-11-30",
            "mode": "diagnose",
            "tolerance_pp": 0.05,
            "expected_values": {"2026-11-23": 72.22, "2026-11-30": 70.00},
            "expected_source": "偏差外部日报",
            "reconcile_spec": MFG_RECONCILE_SPEC,
        },
    )
    assert res_mismatch.status_code == 200, res_mismatch.text
    rep_mm = res_mismatch.json()
    assert rep_mm["status"] == "blocked_by_data_quality"
    assert rep_mm["check_sheet"]["status"] == "blocked_failed"
    assert rep_mm["check_sheet"]["attribution_allowed"] is False
    assert rep_mm["factor_decomposition"]["performed"] is False
    assert any(r["code"] == "reconciliation_mismatch" for r in rep_mm["check_sheet"]["failure_reasons"])

    # 3. Planned shutdown & Changeover edge cases (`calendar_tags`)
    res_shutdown = await client.post(
        "/api/monitoring/checks?background=false",
        json={
            "metric_key": metric_key,
            "scope": {"factory_code": "F01", "line_code": "L01"},
            "base_period": "2026-11-23",
            "target_period": "2026-11-28",
            "mode": "diagnose",
            "calendar_tags": {"2026-11-28": "planned_shutdown"},
            "reconcile_spec": MFG_RECONCILE_SPEC,
        },
    )
    assert res_shutdown.status_code == 200
    assert res_shutdown.json()["status"] == "blocked_by_data_quality"
    assert res_shutdown.json()["check_sheet"]["attribution_allowed"] is False
    assert res_shutdown.json()["check_sheet"]["periods"][1]["calendar_tag"] == "planned_shutdown"
    assert any(r["code"] == "calendar_incomparable" for r in res_shutdown.json()["check_sheet"]["failure_reasons"])

    res_changeover = await client.post(
        "/api/monitoring/checks?background=false",
        json={
            "metric_key": metric_key,
            "scope": {"factory_code": "F01", "line_code": "L01"},
            "base_period": "2026-11-23",
            "target_period": "2026-11-27",
            "mode": "diagnose",
            "calendar_tags": {"2026-11-27": "changeover"},
            "reconcile_spec": MFG_RECONCILE_SPEC,
        },
    )
    assert res_changeover.status_code == 200
    assert res_changeover.json()["check_sheet"]["periods"][1]["calendar_tag"] == "changeover"
    assert any(r["code"] == "calendar_incomparable" for r in res_changeover.json()["check_sheet"]["failure_reasons"])

    # 4. Zero denominator edge case (F01/L03 on 2026-11-26 -> insufficient_data, attribution blocked!)
    res_zero = await client.post(
        "/api/monitoring/checks?background=false",
        json={
            "metric_key": metric_key,
            "scope": {"factory_code": "F01", "line_code": "L03"},
            "base_period": "2026-11-23",
            "target_period": "2026-11-26",
            "mode": "diagnose",
            "reconcile_spec": MFG_RECONCILE_SPEC,
        },
    )
    assert res_zero.status_code == 200
    rz = res_zero.json()
    assert rz["status"] == "blocked_by_data_quality"
    assert rz["check_sheet"]["status"] == "insufficient_data"
    assert rz["check_sheet"]["periods"][1]["status"] == "zero_denominator"
    assert rz["check_sheet"]["attribution_allowed"] is False

    # 5. Missing data edge case (2026-12-20 has zero rows -> missing_data + blocked!)
    res_miss = await client.post(
        "/api/monitoring/checks?background=false",
        json={
            "metric_key": metric_key,
            "scope": {"factory_code": "F01", "line_code": "L01"},
            "base_period": "2026-11-23",
            "target_period": "2026-12-20",
            "mode": "diagnose",
            "reconcile_spec": MFG_RECONCILE_SPEC,
        },
    )
    assert res_miss.status_code == 200
    rm = res_miss.json()
    assert rm["status"] == "blocked_by_data_quality"
    assert rm["check_sheet"]["periods"][1]["status"] == "missing_data"
    assert any(r["code"] == "no_data" for r in rm["check_sheet"]["failure_reasons"])

    # 6. Late arrival / incomplete shift edge case (2026-11-19 missing NIGHT shift -> blocked!)
    res_late = await client.post(
        "/api/monitoring/checks?background=false",
        json={
            "metric_key": metric_key,
            "scope": {"factory_code": "F01", "line_code": "L01"},
            "base_period": "2026-11-12",
            "target_period": "2026-11-19",
            "mode": "diagnose",
            "reconcile_spec": MFG_RECONCILE_SPEC,
        },
    )
    assert res_late.status_code == 200
    rl = res_late.json()
    assert rl["status"] == "blocked_by_data_quality"
    assert rl["check_sheet"]["status"] == "insufficient_data"
    assert any(r["code"] == "incomplete_period" for r in rl["check_sheet"]["failure_reasons"])

    # 7. No matching events edge case (F01/L02 on 2026-11-30 -> verified calculation, 0 events, clean pending notice!)
    res_noev = await client.post(
        "/api/monitoring/checks?background=false",
        json={
            "metric_key": metric_key,
            "scope": {"factory_code": "F01", "line_code": "L02"},
            "base_period": "2026-11-23",
            "target_period": "2026-11-30",
            "mode": "diagnose",
            "force_drill": True,
            "reconcile_spec": MFG_RECONCILE_SPEC,
        },
    )
    assert res_noev.status_code == 200
    rne = res_noev.json()
    assert rne["check_sheet"]["status"] == "verified"
    assert rne["check_sheet"]["periods"][0]["primary_value"] == 74.44
    assert rne["check_sheet"]["periods"][1]["primary_value"] == 67.78
    assert [a for a in rne["conclusions"]["evidenced_associations"] if a.get("kind") == "enriched_event"] == []
    assert len(rne["conclusions"]["pending_verification"]) >= 1

    # 8. Multi-line × Multi-day Batch Check Sheet (`POST /api/monitoring/checks/batch`)
    batch_res = await client.post(
        "/api/monitoring/checks/batch",
        json={
            "metric_key": metric_key,
            "scopes": [
                {"factory_code": "F01", "line_code": "L01"},
                {"factory_code": "F01", "line_code": "L02"},
                {"factory_code": "F01", "line_code": "L03"},
                {"factory_code": "F02", "line_code": "L01"},
            ],
            "period_pairs": [
                {"base_period": "2026-11-23", "target_period": "2026-11-30"},
                {"base_period": "2026-11-23", "target_period": "2026-11-26"},
            ],
            "expected_entries": [
                {"scope": {"factory_code": "F01", "line_code": "L01"}, "period": "2026-11-23", "expected_value": 72.22},
                {"scope": {"factory_code": "F01", "line_code": "L01"}, "period": "2026-11-30", "expected_value": 62.22},
                {"scope": {"factory_code": "F02", "line_code": "L01"}, "period": "2026-11-30", "expected_value": 75.56},
            ],
            "mode": "check",
            "tolerance_pp": 0.05,
            "reconcile_spec": MFG_RECONCILE_SPEC,
        },
    )
    assert batch_res.status_code == 200, batch_res.text
    bdata = batch_res.json()
    assert bdata["summary"]["total"] == 8
    assert bdata["summary"]["verified"] == 7
    assert bdata["summary"]["insufficient_data"] == 1  # F01/L03 on 2026-11-26 zero_denominator!
    l03_row = next(
        r for r in bdata["rows"]
        if r["scope"] == {"factory_code": "F01", "line_code": "L03"} and r["target_period"] == "2026-11-26"
    )
    assert l03_row["check_sheet"]["periods"][1]["status"] == "zero_denominator"
    assert l03_row["link"].startswith("/monitoring/checks/")


# ---------------------------------------------------------------------------
# Test 2: Second Industry (100% Renamed Logistics SLA from Blank Workspace)
#         + Observation-Only Boundary when Reference & Reconcile Spec Are Absent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_check_sheet_logistics_renamed_published_model_and_observation_only_boundary(iso_check_sheet_env):
    session, client, _ = iso_check_sheet_env
    _, _, log_data = build_sample_file("logistics_sla_renamed_pack", "data_xlsx")
    _, _, log_spec = build_sample_file("logistics_sla_renamed_pack", "spec_docx")
    _, _, log_ref = build_sample_file("logistics_sla_renamed_pack", "reference_xlsx")

    # 1. Build & publish 100% renamed Logistics SLA from a completely blank workspace (ZERO hardcoded SQL!)
    up = await client.post(
        "/api/datasources/upload",
        files={"file": ("log.xlsx", log_data, XLSX_MIME)},
        data={"name": "cs_log_src"},
    )
    assert up.status_code == 201, up.text
    ds_id = up.json()["source"]["id"]

    ws_id = (
        await client.post(
            "/api/modeling/workspaces",
            json={"name": "物流履约空白建模", "domain_label": "供应链物流", "source_ids": [ds_id]},
        )
    ).json()["id"]
    await client.post(
        f"/api/modeling/workspaces/{ws_id}/documents/upload",
        files={"file": ("spec.docx", log_spec, DOCX_MIME)},
        data={"title": "物流履约规范", "doc_role": "business_spec", "version_label": "v1"},
    )
    await client.post(
        f"/api/modeling/workspaces/{ws_id}/documents/upload",
        files={"file": ("ref.xlsx", log_ref, XLSX_MIME)},
        data={"title": "物流核对表", "doc_role": "reference_answer", "version_label": "v1"},
    )
    assert (await client.post(f"/api/modeling/workspaces/{ws_id}/analyze")).status_code == 200
    assert (
        await client.put(
            f"/api/modeling/workspaces/{ws_id}/field-mappings",
            json={
                "fact_table_name": "ops_daily_fact",
                "date_column": "biz_dt",
                "numerator_column": "pkg_delivered_ok",
                "denominator_column": "pkg_total",
                "intermediate_column": "pkg_shipped_ok",
                "parent_object_column": "hub_zone",
                "object_column": "depot_id",
                "subgrain_column": "vendor_id",
                "event_table_name": "ops_incident_log",
                "event_timestamp_column": "log_ts",
                "event_entity_column": "depot_id",
                "event_type_column": "issue_cat",
                "event_parent_columns": {"hub_zone": "hub_zone"},
                "denominator_is_capacity_ceiling": False,
                "reanalyze": True,
            },
        )
    ).status_code == 200
    det = (await client.get(f"/api/modeling/workspaces/{ws_id}")).json()
    for q in det["questions"]:
        if q["status"] == "open":
            opt = q.get("recommended_option") or q["options"][0]["key"]
            await client.post(
                f"/api/modeling/workspaces/{ws_id}/questions/{q['id']}/resolve",
                json={"expected_revision": q["revision"], "action": "answer", "selected_option": opt},
            )
    assert (await client.post(f"/api/modeling/workspaces/{ws_id}/verify", json={"tolerance_pp": 0.05})).status_code == 200
    det2 = (await client.get(f"/api/modeling/workspaces/{ws_id}")).json()
    pub_keys = [
        c["candidate_key"]
        for c in det2["candidates"]
        if c["status"] != "rejected" and (not c["blocks_formal_alert"] or c["verification_status"] == "verified_restricted")
    ]
    pub = await client.post(
        f"/api/modeling/workspaces/{ws_id}/publish",
        json={"expected_revision": det2["revision"], "selected_candidate_keys": pub_keys, "request_id": "cs_pub_log"},
    )
    assert pub.status_code == 200, pub.text
    det_pub = (await client.get(f"/api/modeling/workspaces/{ws_id}")).json()
    mkey = next(c["target_ref"] for c in det_pub["candidates"] if c["candidate_key"] == "cand_ops_daily_fact_rate")

    # 2. Consume published model DIRECTLY in Check Sheet WITHOUT passing reconcile_spec!
    #    Auto-resolves published reconcile_spec -> verified independent recomputation (90.00 -> 80.00)!
    chk = await client.post(
        "/api/monitoring/checks?background=false",
        json={
            "metric_key": mkey,
            "scope": {"hub_zone": "EAST", "depot_id": "WH01"},
            "base_period": "2026-12-04",
            "target_period": "2026-12-11",
            "mode": "diagnose",
            "force_drill": True,
            "tolerance_pp": 0.05,
        },
    )
    assert chk.status_code == 200, chk.text
    rep_log = chk.json()
    cs_log = rep_log["check_sheet"]
    assert cs_log["status"] == "verified"
    assert cs_log["reconcile_spec_source"] == "published_model"
    assert cs_log["periods"][0]["primary_value"] == 90.0 and cs_log["periods"][0]["independent_value"] == 90.0
    assert cs_log["periods"][1]["primary_value"] == 80.0 and cs_log["periods"][1]["independent_value"] == 80.0
    assert cs_log["period_delta"]["delta"] == -10.0
    assert rep_log["factor_decomposition"]["performed"] is True, json.dumps(rep_log["factor_decomposition"], ensure_ascii=False)

    from app.monitoring.fact_bundle import resolve_facts
    sealed = await resolve_facts(session, rep_log, run_id=rep_log["diagnosis_run_id"])
    assert sealed["context"]["workspace_id"] == ws_id
    assert sealed["facts"]["target"]["value"] == "80.0"
    assert sealed["facts"]["delta"]["unit"] == "pp"
    factors = [f for f in sealed["facts"].values() if f["kind"] == "factor"]
    assert factors and abs(sum(float(f["value"]) for f in factors) + 10) < 0.01
    assert all(f["object_path"]["scope"] == {"hub_zone": "EAST", "depot_id": "WH01"} for f in factors)
    # Multi-object batch check sheet via monitoring_target per_object on renamed schema!
    batch_log = await client.post(
        "/api/monitoring/checks/batch",
        json={
            "metric_key": mkey,
            "monitoring_target": {"mode": "per_object", "split_by": ["depot_id"], "include_parent_dims": True},
            "period_pairs": [{"base_period": "2026-12-04", "target_period": "2026-12-11"}],
            "mode": "check",
            "tolerance_pp": 0.05,
        },
    )
    assert batch_log.status_code == 200, batch_log.text
    assert batch_log.json()["summary"]["total"] >= 2
    assert batch_log.json()["summary"]["verified"] == batch_log.json()["summary"]["total"]

    # 3. Observation-Only Boundary: unverified raw metric with NO reconcile_spec & NO external reference!
    await create_metric(
        session,
        {
            "key": "cs_obs_only_metric",
            "name": "未核准观测指标",
            "unit": "%",
            "source_id": ds_id,
            "calc_mode": "expression",
            "table_name": "ops_daily_fact",
            "sql_expression": "SUM(pkg_delivered_ok) * 100.0 / NULLIF(SUM(pkg_total), 0)",
            "date_column": "biz_dt",
            "dimensions": [
                {"key": "hub_zone", "label": "大区", "column": "hub_zone"},
                {"key": "depot_id", "label": "仓库", "column": "depot_id"},
            ],
            "default_time_grain": "day",
            "status": "enabled",
        },
    )
    await session.commit()

    obs_res = await client.post(
        "/api/monitoring/checks?background=false",
        json={
            "metric_key": "cs_obs_only_metric",
            "scope": {"hub_zone": "EAST", "depot_id": "WH01"},
            "base_period": "2026-12-04",
            "target_period": "2026-12-11",
            "mode": "diagnose",
            "force_drill": True,
        },
    )
    assert obs_res.status_code == 200, obs_res.text
    obs_rep = obs_res.json()
    assert obs_rep["trust_level"] == "unverified_observational"
    assert obs_rep["check_sheet"]["status"] == "observation_only"
    assert obs_rep["check_sheet"]["observation_only"] is True
    assert "观测级分析边界" in (obs_rep["check_sheet"]["observation_boundary_note"] or "")

    # And with require_verified_trust=True -> explicitly blocked!
    obs_strict = await client.post(
        "/api/monitoring/checks?background=false",
        json={
            "metric_key": "cs_obs_only_metric",
            "scope": {"hub_zone": "EAST", "depot_id": "WH01"},
            "base_period": "2026-12-04",
            "target_period": "2026-12-11",
            "mode": "diagnose",
            "require_verified_trust": True,
        },
    )
    assert obs_strict.status_code == 200
    assert obs_strict.json()["status"] == "blocked_by_data_quality"
    assert obs_strict.json()["verdict"] == "blocked_by_unverified_trust"
    assert obs_strict.json()["check_sheet"]["attribution_allowed"] is False


# ---------------------------------------------------------------------------
# Test 3: 5-Surface Consistency on SAME run_id + Restricted User Redaction & Isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_check_sheet_five_surface_consistency_and_restricted_redaction(iso_check_sheet_env, monkeypatch: pytest.MonkeyPatch):
    session, client, tmp_path = iso_check_sheet_env
    mfg_db = tmp_path / "cs_mfg_5surf.db"
    _build_mfg_edge_sqlite(mfg_db)
    ds_id, metric_key = await _register_mfg_metric_and_factors(session, mfg_db)

    # Run as normal builder/admin first to check 5-surface consistency
    create_res = await client.post(
        "/api/monitoring/checks?background=false",
        json={
            "metric_key": metric_key,
            "scope": {"factory_code": "F01", "line_code": "L01"},
            "base_period": "2026-11-23",
            "target_period": "2026-11-30",
            "mode": "diagnose",
            "force_drill": True,
            "tolerance_pp": 0.05,
            "expected_values": {"2026-11-23": 72.22, "2026-11-30": 62.22},
            "expected_source": "独立手工核对",
            "reconcile_spec": MFG_RECONCILE_SPEC,
        },
    )
    assert create_res.status_code == 200, create_res.text
    created = create_res.json()
    run_id = created["diagnosis_run_id"]

    # Surface 1 & 2: Detail Page & Evidence Drawer (`GET /api/monitoring/checks/{run_id}`)
    detail = (await client.get(f"/api/monitoring/checks/{run_id}")).json()
    assert detail["diagnosis_run_id"] == run_id
    assert detail["check_sheet"]["periods"][0]["primary_value"] == 72.22
    assert detail["check_sheet"]["periods"][1]["primary_value"] == 62.22
    assert detail["check_sheet"]["period_delta"]["delta"] == -10.0
    assert detail["reconciliation"]["trust_level"] == detail["trust_level"] == "verified_trusted"
    assert len(detail["evidence_refs"]) >= 1

    # Surface 3: Contextual Follow-Up Q&A (`POST /api/monitoring/checks/{run_id}/ask`)
    ask_res = await client.post(
        f"/api/monitoring/checks/{run_id}/ask",
        json={"question": "请核对检查单、夜班贡献与关联停机事件线索"},
    )
    assert ask_res.status_code == 200, ask_res.text
    ask = ask_res.json()
    assert ask["inherited_context"]["diagnosis_run_id"] == run_id
    assert "72.22" in ask["answer_markdown"] and "62.22" in ask["answer_markdown"]
    assert "UNPLANNED_STOP" in ask["answer_markdown"]
    assert "EV-F01-L01-STOP" in ask["answer_markdown"]

    # Surface 4: Controlled Re-Evaluation (`POST /api/monitoring/checks/{run_id}/reevaluate`)
    reeval_res = await client.post(
        f"/api/monitoring/checks/{run_id}/reevaluate",
        json={"reason": "五端一致性核验重评", "use_current_policy": False},
    )
    assert reeval_res.status_code == 200, reeval_res.text
    reeval = reeval_res.json()
    assert reeval["diagnosis_run_id"] != run_id
    assert reeval["reevaluation_audit"]["original_run_id"] == run_id
    assert reeval["check_sheet"]["periods"][0]["primary_value"] == 72.22
    assert reeval["check_sheet"]["periods"][1]["primary_value"] == 62.22
    assert reeval["check_sheet"]["periods"][0]["external_reference"] == 72.22
    assert reeval["check_sheet"]["periods"][1]["external_reference"] == 62.22
    # Original sealed run remains untouched!
    detail_after = (await client.get(f"/api/monitoring/checks/{run_id}")).json()
    assert detail_after["manifest_hash"] == detail["manifest_hash"]

    # Surface 5: Weekly Report (`GET /api/monitoring/reports/weekly` JSON & Markdown)
    wk_res = await client.get(f"/api/monitoring/reports/weekly?days=14&metric_key={metric_key}")
    assert wk_res.status_code == 200, wk_res.text
    wk = wk_res.json()
    sc_match = next((s for s in (wk.get("standalone_checks") or []) if s["run_id"] == run_id), None)
    assert sc_match is not None, wk
    assert sc_match["base_value"] == 72.22 and sc_match["target_value"] == 62.22 and sc_match["delta"] == -10.0
    assert sc_match["trust_level"] == "verified_trusted"
    assert any("UNPLANNED_STOP" in cl and "EV-F01-L01-STOP" in cl for cl in sc_match["event_clues_summary"])
    assert sc_match["link"] == f"/monitoring/checks/{run_id}"
    assert run_id in wk["markdown"]

    # --- Restricted-User (`role="user"`) Redaction & Cross-User Isolation across ALL 5 Surfaces ---
    # Enable local auth mode + grant alice ONLY datasource access via production App/AppVersion/AppGrant RBAC
    import uuid
    from app.db.models_apps import App, AppGrant, AppVersion

    alice = Principal(username="alice", role="user", verified=True, mode="local")
    bob = Principal(username="bob", role="user", verified=True, mode="local")
    monkeypatch.setattr(deps, "auth_mode", lambda: "local")

    app_row = App(id=uuid.uuid4().hex, name="产线指标应用", published_version=1, status="active", created_by="admin")
    app_ver = AppVersion(
        app_id=app_row.id,
        version=1,
        spec={},
        spec_hash="cs-hash-v1",
        pins=[],
        bindings={"slots": {"main": {"source_id": ds_id}}},
    )
    grant = AppGrant(app_id=app_row.id, principal_kind="user", principal="alice", role="use")
    session.add_all([app_row, app_ver, grant])
    await session.commit()

    active_principal = {"p": alice}
    monkeypatch.setattr(deps, "current_principal", lambda: active_principal["p"])
    monkeypatch.setattr(deps, "restricted", lambda: True)

    forbidden_tokens = (
        "mfg_shift_prod",
        "mfg_scrap_log",
        "mfg_line_events",
        "sql_template_preview",
        "SELECT ",
        "FROM ",
        ds_id,
    )

    csrf = {"x-agentlab-request": "1"}
    # Restricted metric picker MUST work for role="user" and ONLY return authorized metrics with ZERO technical fields!
    alice_metrics_res = await client.get("/api/monitoring/metrics")
    assert alice_metrics_res.status_code == 200, alice_metrics_res.text
    am_data = alice_metrics_res.json()
    assert am_data["restricted"] is True
    assert any(m["key"] == metric_key for m in am_data["items"])
    _assert_no_sensitive_leaks(am_data, forbidden_substrings=forbidden_tokens)

    # Alice runs her own check & inspects all 5 surfaces
    alice_create = await client.post(
        "/api/monitoring/checks?background=false",
        headers=csrf,
        json={
            "metric_key": metric_key,
            "scope": {"factory_code": "F01", "line_code": "L01"},
            "base_period": "2026-11-23",
            "target_period": "2026-11-30",
            "mode": "diagnose",
            "force_drill": True,
            "tolerance_pp": 0.05,
            "expected_values": {"2026-11-23": 72.22, "2026-11-30": 62.22},
            "reconcile_spec": MFG_RECONCILE_SPEC,
        },
    )
    assert alice_create.status_code == 200, alice_create.text
    a_rep = alice_create.json()
    a_run_id = a_rep["diagnosis_run_id"]
    assert a_rep["restricted"] is True
    _assert_no_sensitive_leaks(a_rep, forbidden_substrings=forbidden_tokens)

    a_get = (await client.get(f"/api/monitoring/checks/{a_run_id}")).json()
    _assert_no_sensitive_leaks(a_get, forbidden_substrings=forbidden_tokens)

    a_ask = (
        await client.post(
            f"/api/monitoring/checks/{a_run_id}/ask",
            headers=csrf,
            json={"question": "请说明停机事件线索与核对检查结果"},
        )
    ).json()
    _assert_no_sensitive_leaks(a_ask, forbidden_substrings=forbidden_tokens)

    a_reeval = (
        await client.post(
            f"/api/monitoring/checks/{a_run_id}/reevaluate",
            headers=csrf,
            json={"reason": "受限用户重评检查"},
        )
    ).json()
    _assert_no_sensitive_leaks(a_reeval, forbidden_substrings=forbidden_tokens)

    a_wk = (await client.get(f"/api/monitoring/reports/weekly?days=14&metric_key={metric_key}")).json()
    _assert_no_sensitive_leaks(a_wk, forbidden_substrings=forbidden_tokens)
    assert any(s["run_id"] == a_run_id for s in a_wk.get("standalone_checks") or [])

    # Switch to Bob (unauthorized for datasource & Alice's run): MUST get 403 everywhere & 0 leakage in weekly report!
    active_principal["p"] = bob
    bob_metrics_res = await client.get("/api/monitoring/metrics")
    assert bob_metrics_res.status_code == 200 and bob_metrics_res.json()["items"] == []
    assert (await client.get(f"/api/monitoring/checks/{a_run_id}")).status_code == 403
    assert (await client.post(f"/api/monitoring/checks/{a_run_id}/ask", headers=csrf, json={"question": "详情"})).status_code == 403
    assert (await client.post(f"/api/monitoring/checks/{a_run_id}/reevaluate", headers=csrf, json={"reason": "试探"})).status_code == 403
    assert (
        await client.post(
            "/api/monitoring/checks?background=false",
            headers=csrf,
            json={
                "metric_key": metric_key,
                "scope": {"factory_code": "F01", "line_code": "L01"},
                "base_period": "2026-11-23",
                "target_period": "2026-11-30",
            },
        )
    ).status_code == 403
    bob_wk = (await client.get(f"/api/monitoring/reports/weekly?days=14&metric_key={metric_key}")).json()
    assert all(s["run_id"] != a_run_id for s in bob_wk.get("standalone_checks") or [])
    assert a_run_id not in bob_wk["markdown"]
