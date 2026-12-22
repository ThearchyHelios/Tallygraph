"""Permanent Regression Suite: Composite Event Scope, Confirmed Time Windows,
Factor Scope Alignment, Traceability, Domain-Neutral Wording, Real Scheduler & Re-Evaluation.

Covers all 12 independent audit cases (`T, U, W, AA, AB, Z, X, Y, AC, AD, AE, AF`) plus
boundary/negative/permission/re-evaluation/real-scheduler invariants:
- Cross-factory & cross-region same-name event isolation, mixed same-timestamp events,
  anti-Cartesian 2x2 tuple disjunction, missing parent key refusal (`事件归属无法核实`),
  renamed parent columns, 3-level hierarchies, unauthorized source & restricted redaction.
- Business-confirmed `event_window_lag_periods` (`0` vs `1`), target-day routine event
  does NOT suppress `target-1` when `lag=1`, `base_period` NEVER widens window, no out-of-window
  fallback, rule change + withdraw + republish + frozen `MetricWatchVersion` isolation & rollback,
  cross-month/cross-year/UTC-TZ/cross-midnight cutoff, and unconfirmed legacy conservative `lag=0`.
- P1: Full-matrix factor verification aligned with primary metric required dates & live objects,
  independent `single_object_evidence` / `sub_grain_evidence` / `rollup_evidence`, partial re-verify
  preserving failures, primary-only publish decoupling, and runtime `applicable_scope` enforcement
  blocking L01 zero-denominator while decomposing L02/L03/L04 cleanly.
- §6: Full per-event provenance (`full_object_scope`, `business_period`, `event_timestamp`,
  `timezone`, `source_record_id`/`trace_ref`, `rule_version`, `inclusion_reason`), domain-neutral
  & logistics wording, single-source consistency across Detail / Follow-Up Q&A / Weekly Report,
  real `monitoring_scheduler_tick` E2E, and controlled affected old-report audit + re-evaluation.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal
from app.core.artifact_store import load as load_artifact, put_json
from app.data.entities import create_entity
from app.data.semantic_metrics import create_metric, get_metric
from app.db.models import Artifact, DataSource, Run
from app.db.models_monitoring import MetricIncident, MetricIncidentEvent, MetricObservation, MetricWatch, MetricWatchVersion
from app.modeling.analyzer import (
    add_source_document,
    create_workspace,
    get_workspace_detail,
    run_workspace_analysis,
)
from app.modeling.publisher import (
    create_watch_draft_from_modeling,
    preview_publish_impact,
    publish_workspace_candidates,
)
from app.modeling.questions import resolve_modeling_question
from app.modeling.verifier import verify_workspace_candidates
from app.monitoring.ai_runtime import answer_diagnosis_followup
from app.monitoring.diagnose import (
    DiagnosisRequest,
    audit_potentially_affected_reports,
    execute_metric_diagnosis,
    reevaluate_diagnosis_report,
)
from app.monitoring.reporting import build_weekly_report
from app.monitoring.store import (
    create_watch,
    create_watch_version,
    rollback_watch_version,
    transition_watch_state,
)
from app.monitoring.worker import execute_watch_check, monitoring_scheduler_tick
from tests.appdb import isolated_sqlite_app_db
from tests.test_modeling_reconciliation_regressions import _register_with_schema


@pytest.fixture
async def db_session(tmp_path: Path):
    async with isolated_sqlite_app_db(tmp_path) as session:
        yield session


# ---------------------------------------------------------------------------
# Helpers: Clean Synthetic Multi-Factory & Multi-Region Raw Databases
# ---------------------------------------------------------------------------


def _build_double_factory_db(
    tmp_path: Path,
    *,
    name: str = "double_factory.db",
    include_factory_in_events: bool = True,
    factory_col_ev: str = "factory_code",
    line_col_ev: str = "line_code",
    extra_events: list[tuple] | None = None,
    l01_zero_planned_dates: set[str] | None = None,
) -> Path:
    """Build a 45-day double-factory (F01 & F02 both have L01..L04) SQLite DB."""
    db_path = tmp_path / name
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE line_shift_daily (
            stat_date TEXT NOT NULL,
            factory_code TEXT NOT NULL,
            line_code TEXT NOT NULL,
            shift_code TEXT NOT NULL,
            good_racks REAL NOT NULL,
            planned_racks REAL NOT NULL,
            day_theory_racks REAL NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE scrap_daily (
            scrap_date TEXT NOT NULL,
            factory_code TEXT NOT NULL,
            line_code TEXT NOT NULL,
            scrap_racks REAL NOT NULL
        )
        """
    )
    if include_factory_in_events:
        conn.execute(
            f"""
            CREATE TABLE equip_events (
                event_id TEXT PRIMARY KEY,
                event_ts TEXT NOT NULL,
                {factory_col_ev} TEXT NOT NULL,
                {line_col_ev} TEXT NOT NULL,
                event_type TEXT NOT NULL,
                duration_min REAL,
                summary TEXT
            )
            """
        )
    else:
        conn.execute(
            f"""
            CREATE TABLE equip_events (
                event_id TEXT PRIMARY KEY,
                event_ts TEXT NOT NULL,
                {line_col_ev} TEXT NOT NULL,
                event_type TEXT NOT NULL,
                duration_min REAL,
                summary TEXT
            )
            """
        )

    zero_dates = l01_zero_planned_dates or set()
    start = date(2026, 10, 20)
    rows = []
    scrap_rows = []
    for i in range(45):
        d = (start + timedelta(days=i)).isoformat()
        for fcode in ("F01", "F02"):
            for lcode in ("L01", "L02", "L03", "L04"):
                scrap_rows.append((d, fcode, lcode, 4.0))
                for sh in ("DAY", "NIGHT"):
                    good = 67.0
                    planned = 80.0
                    if fcode == "F01" and lcode == "L01" and d in ("2026-11-29", "2026-11-30"):
                        good = 66.0 if sh == "DAY" else 50.0
                        planned = 76.0 if sh == "DAY" else 60.0
                    if lcode == "L01" and d in zero_dates:
                        planned = 0.0
                    rows.append((d, fcode, lcode, sh, good, planned, 180.0))
    conn.executemany(
        "INSERT INTO line_shift_daily VALUES (?,?,?,?,?,?,?)",
        rows,
    )
    conn.executemany(
        "INSERT INTO scrap_daily VALUES (?,?,?,?)",
        scrap_rows,
    )

    if extra_events:
        placeholders = ",".join("?" for _ in extra_events[0])
        conn.executemany(f"INSERT INTO equip_events VALUES ({placeholders})", extra_events)
    conn.commit()
    conn.close()
    return db_path


def _build_double_region_logistics_db(tmp_path: Path, *, name: str = "double_region_sla.db") -> Path:
    """Build a 45-day double-region (EAST & SOUTH both have WH01, WH02) logistics SLA DB."""
    db_path = tmp_path / name
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE fulfillment_daily (
            order_date TEXT NOT NULL,
            region_code TEXT NOT NULL,
            warehouse_code TEXT NOT NULL,
            carrier_code TEXT NOT NULL,
            delivered_on_time REAL NOT NULL,
            total_orders REAL NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE warehouse_events (
            event_id TEXT PRIMARY KEY,
            event_time TEXT NOT NULL,
            region_code TEXT NOT NULL,
            warehouse_code TEXT NOT NULL,
            event_type TEXT NOT NULL,
            delay_min REAL,
            detail TEXT
        )
        """
    )
    start = date(2026, 10, 20)
    rows = []
    for i in range(45):
        d = (start + timedelta(days=i)).isoformat()
        for reg in ("EAST", "SOUTH"):
            for wh in ("WH01", "WH02"):
                for car in ("C1", "C2"):
                    tot = 100.0
                    ontime = 95.0
                    if reg == "EAST" and wh == "WH01" and d in ("2026-11-29", "2026-11-30"):
                        ontime = 94.0 if car == "C1" else 76.0
                    rows.append((d, reg, wh, car, ontime, tot))
    conn.executemany("INSERT INTO fulfillment_daily VALUES (?,?,?,?,?,?)", rows)
    # Event ONLY in SOUTH/WH01 — EAST/WH01 has NO delay event!
    conn.execute(
        "INSERT INTO warehouse_events VALUES (?,?,?,?,?,?,?)",
        ("WEV-S-01", "2026-11-30 14:20:00", "SOUTH", "WH01", "CARRIER_DELAY", 90.0, "南区承运商干线拥堵"),
    )
    conn.commit()
    conn.close()
    return db_path


async def _register_teep_metric_and_entity(
    session: AsyncSession,
    *,
    ds: DataSource,
    metric_key: str,
    entity_key: str,
    event_binding: dict,
    members: list[dict] | None = None,
) -> None:
    await create_entity(
        session,
        {
            "key": entity_key,
            "label": "产线",
            "bindings": [
                {
                    "source_id": ds.id,
                    "source_name": ds.name,
                    "table_name": "line_shift_daily",
                    "column_name": "line_code",
                    "status": "confirmed",
                }
            ],
            "members": members or [],
            "event_bindings": [event_binding],
        },
    )
    await create_metric(
        session,
        {
            "key": metric_key,
            "name": "产线 TEEP",
            "source_id": ds.id,
            "status": "enabled",
            "unit": "%",
            "calc_mode": "sql_template",
            "sql_template": (
                "SELECT stat_date AS period, "
                "ROUND(SUM(good_racks) * 100.0 / NULLIF(SUM(day_theory_racks) / COUNT(DISTINCT shift_code), 0), 2) AS value "
                "FROM line_shift_daily WHERE {{where}} GROUP BY stat_date"
            ),
            "date_column": "stat_date",
            "default_time_grain": "day",
            "dimensions": [
                {"key": "factory_code", "label": "工厂", "column": "factory_code"},
                {"key": "line_code", "label": "产线", "column": "line_code", "entity_key": entity_key},
                {"key": "shift_code", "label": "班次", "column": "shift_code"},
            ],
        },
    )
    await session.commit()


# ---------------------------------------------------------------------------
# 1. Composite Object Identity & Cross-Parent Event Isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0a_cross_factory_same_line_no_false_event_and_mixed_same_ts(
    db_session: AsyncSession, tmp_path: Path
):
    """Case W + mixed same-timestamp: F01/L01 must NEVER cite F02/L01 events, and must isolate exact same-timestamp F01 vs F02 events."""
    db_path = _build_double_factory_db(
        tmp_path,
        extra_events=[
            ("EV-F02-01", "2026-11-30 22:15:00", "F02", "L01", "EQUIPMENT_STOP", 52.0, "F02 厂区 L01 液压泵停机"),
        ],
    )
    ds = await _register_with_schema(db_session, name="p0a_double_factory", db_path=db_path)
    await _register_teep_metric_and_entity(
        db_session,
        ds=ds,
        metric_key="m58_teep_w",
        entity_key="m58_line_w",
        event_binding={
            "source_id": ds.id,
            "source_name": ds.name,
            "table_name": "equip_events",
            "entity_column": "line_code",
            "scope_columns": {"factory_code": "factory_code"},
            "parent_scope_columns": {"factory_code": "factory_code"},
            "timestamp_column": "event_ts",
            "event_type_column": "event_type",
            "record_id_column": "event_id",
            "detail_columns": ["duration_min", "summary"],
            "event_window_lag_periods": 0,
            "rule_source": "business_confirmed",
            "rule_version": "ws:test:v1",
            "status": "confirmed",
        },
    )

    # 1. Pure cross-factory negative: F01/L01 has NO event, F02/L01 has EQUIPMENT_STOP
    rep_clean = await execute_metric_diagnosis(
        db_session,
        DiagnosisRequest(
            metric_key="m58_teep_w",
            base_period="2026-11-23",
            target_period="2026-11-30",
            scope={"factory_code": "F01", "line_code": "L01"},
            force_drill=True,
        ),
    )
    assert rep_clean["conclusions"]["evidenced_associations"] == []
    assert any(p.get("code") == "no_confirmed_event_explanation" for p in rep_clean["conclusions"]["pending_verification"])

    # 2. Mixed positive + negative at IDENTICAL timestamp: insert F01/L01 PRESS_ALARM at exact same ts
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO equip_events VALUES (?,?,?,?,?,?,?)",
            ("EV-F01-01", "2026-11-30 22:15:00", "F01", "L01", "PRESS_ALARM", 36.0, "F01 厂区 L01 压机压力报警"),
        )
        conn.commit()

    rep_mixed = await execute_metric_diagnosis(
        db_session,
        DiagnosisRequest(
            metric_key="m58_teep_w",
            base_period="2026-11-23",
            target_period="2026-11-30",
            scope={"factory_code": "F01", "line_code": "L01"},
            force_drill=True,
        ),
    )
    assocs = rep_mixed["conclusions"]["evidenced_associations"]
    assert [a["event_type"] for a in assocs] == ["PRESS_ALARM"]
    a0 = assocs[0]
    assert a0["full_object_scope"] == {"factory_code": "F01", "line_code": "L01"}
    assert a0["business_period"] == "2026-11-30"
    assert a0["source_record_id"] == "EV-F01-01"
    assert a0["trace_degraded"] is False
    assert a0["rule_version"] == "ws:test:v1"
    assert "F02" not in a0["claim"] and "EQUIPMENT_STOP" not in a0["claim"]


@pytest.mark.asyncio
async def test_p0a_anti_cartesian_2x2_composite_pairs(db_session: AsyncSession, tmp_path: Path):
    """2x2 composite cohorts (F01/L01 + F02/L02 anomalous vs F01/L02 + F02/L01 control) must NEVER suffer Cartesian IN×IN leakage."""
    db_path = tmp_path / "cartesian_2x2.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE line_daily (
            stat_date TEXT NOT NULL,
            factory_code TEXT NOT NULL,
            line_code TEXT NOT NULL,
            good_racks REAL NOT NULL,
            theory_racks REAL NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE equip_events (
            event_id TEXT PRIMARY KEY,
            event_ts TEXT NOT NULL,
            factory_code TEXT NOT NULL,
            line_code TEXT NOT NULL,
            event_type TEXT NOT NULL
        )
        """
    )
    start = date(2026, 11, 1)
    for i in range(30):
        d = (start + timedelta(days=i)).isoformat()
        for fcode, lcode in (("F01", "L01"), ("F01", "L02"), ("F02", "L01"), ("F02", "L02")):
            good = 144.0
            # Diagonal pair (F01, L01) and (F02, L02) drop sharply on 2026-11-30
            if d == "2026-11-30" and (fcode, lcode) in {("F01", "L01"), ("F02", "L02")}:
                good = 90.0
            conn.execute("INSERT INTO line_daily VALUES (?,?,?,?,?)", (d, fcode, lcode, good, 180.0))
    # Events ONLY on the OFF-DIAGONAL control pairs (F01, L02) and (F02, L01)!
    # A naive `factory_code IN ('F01','F02') AND line_code IN ('L01','L02')` would falsely match both!
    conn.execute("INSERT INTO equip_events VALUES ('E1', '2026-11-30 10:00:00', 'F01', 'L02', 'CROSS_PAIR_EVENT')")
    conn.execute("INSERT INTO equip_events VALUES ('E2', '2026-11-30 10:00:00', 'F02', 'L01', 'CROSS_PAIR_EVENT')")
    conn.commit()
    conn.close()

    ds = await _register_with_schema(db_session, name="cartesian_ds", db_path=db_path)
    await create_entity(
        db_session,
        {
            "key": "cart_line",
            "label": "产线",
            "bindings": [{"source_id": ds.id, "source_name": ds.name, "table_name": "line_daily", "column_name": "line_code", "status": "confirmed"}],
            "event_bindings": [
                {
                    "source_id": ds.id,
                    "source_name": ds.name,
                    "table_name": "equip_events",
                    "entity_column": "line_code",
                    "scope_columns": {"factory_code": "factory_code"},
                    "parent_scope_columns": {"factory_code": "factory_code"},
                    "timestamp_column": "event_ts",
                    "event_type_column": "event_type",
                    "record_id_column": "event_id",
                    "event_window_lag_periods": 0,
                    "rule_source": "business_confirmed",
                    "status": "confirmed",
                }
            ],
        },
    )
    await create_metric(
        db_session,
        {
            "key": "m58_cart_teep",
            "name": "跨厂产线利用率",
            "source_id": ds.id,
            "status": "enabled",
            "unit": "%",
            "calc_mode": "expression",
            "aggregation": "ratio",
            "table_name": "line_daily",
            "date_column": "stat_date",
            "sql_expression": "ROUND(SUM(good_racks) * 100.0 / NULLIF(SUM(theory_racks), 0), 2)",
            "numerator_expr": "SUM(good_racks) * 100.0",
            "denominator_expr": "SUM(theory_racks)",
            "default_time_grain": "day",
            "dimensions": [
                {"key": "factory_code", "label": "工厂", "column": "factory_code"},
                {"key": "line_code", "label": "产线", "column": "line_code", "entity_key": "cart_line"},
            ],
        },
    )
    await db_session.commit()
    rep = await execute_metric_diagnosis(
        db_session,
        DiagnosisRequest(
            metric_key="m58_cart_teep",
            base_period="2026-11-23",
            target_period="2026-11-30",
            scope={},
            force_drill=True,
        ),
    )
    assert rep["conclusions"]["evidenced_associations"] == []


@pytest.mark.asyncio
async def test_p0a_cross_region_logistics_and_domain_neutral_wording(
    db_session: AsyncSession, tmp_path: Path
):
    """Case AA + §6: EAST/WH01 must NEVER cite SOUTH/WH01 event AND must use logistics wording (zero manufacturing copy!)."""
    db_path = _build_double_region_logistics_db(tmp_path)
    ds = await _register_with_schema(db_session, name="p0a_logistics_aa", db_path=db_path)
    await create_entity(
        db_session,
        {
            "key": "m58_wh_aa",
            "label": "仓库",
            "bindings": [{"source_id": ds.id, "source_name": ds.name, "table_name": "fulfillment_daily", "column_name": "warehouse_code", "status": "confirmed"}],
            "event_bindings": [
                {
                    "source_id": ds.id,
                    "source_name": ds.name,
                    "table_name": "warehouse_events",
                    "entity_column": "warehouse_code",
                    "scope_columns": {"region_code": "region_code"},
                    "parent_scope_columns": {"region_code": "region_code"},
                    "timestamp_column": "event_time",
                    "event_type_column": "event_type",
                    "record_id_column": "event_id",
                    "detail_columns": ["delay_min", "detail"],
                    "event_window_lag_periods": 0,
                    "rule_source": "business_confirmed",
                    "status": "confirmed",
                }
            ],
        },
    )
    await create_metric(
        db_session,
        {
            "key": "m58_sla_aa",
            "name": "订单准时履约率",
            "source_id": ds.id,
            "status": "enabled",
            "unit": "%",
            "calc_mode": "expression",
            "aggregation": "ratio",
            "table_name": "fulfillment_daily",
            "date_column": "order_date",
            "sql_expression": "ROUND(SUM(delivered_on_time) * 100.0 / NULLIF(SUM(total_orders), 0), 2)",
            "numerator_expr": "SUM(delivered_on_time) * 100.0",
            "denominator_expr": "SUM(total_orders)",
            "default_time_grain": "day",
            "dimensions": [
                {"key": "region_code", "label": "大区", "column": "region_code"},
                {"key": "warehouse_code", "label": "仓库", "column": "warehouse_code", "entity_key": "m58_wh_aa"},
                {"key": "carrier_code", "label": "承运商", "column": "carrier_code"},
            ],
        },
    )
    await db_session.commit()
    rep = await execute_metric_diagnosis(
        db_session,
        DiagnosisRequest(
            metric_key="m58_sla_aa",
            base_period="2026-11-23",
            target_period="2026-11-30",
            scope={"region_code": "EAST", "warehouse_code": "WH01"},
            force_drill=True,
        ),
    )
    assert rep["conclusions"]["evidenced_associations"] == []
    pending_text = " ".join(
        f"{p.get('claim', '')} {p.get('action', '')}"
        for p in rep["conclusions"]["pending_verification"]
    )
    assert "仓库" in pending_text or "运单" in pending_text or "发运" in pending_text
    for forbidden_mfg in ("停机", "排产", "产线", "维修工单"):
        assert forbidden_mfg not in pending_text


@pytest.mark.asyncio
async def test_p0a_missing_parent_key_stops_as_unverifiable(db_session: AsyncSession, tmp_path: Path):
    """Case AB: Missing parent key in event table MUST stop cleanly with `event_ownership_unverifiable` while preserving numeric facts."""
    db_path = _build_double_factory_db(
        tmp_path,
        name="missing_parent.db",
        include_factory_in_events=False,
        extra_events=[
            ("EV-AMBIG-01", "2026-11-30 22:00:00", "L01", "EQUIPMENT_STOP", 48.0, "未记录厂区的停机事件"),
        ],
    )
    ds = await _register_with_schema(db_session, name="p0a_missing_parent", db_path=db_path)
    await _register_teep_metric_and_entity(
        db_session,
        ds=ds,
        metric_key="m58_teep_ab",
        entity_key="m58_line_ab",
        event_binding={
            "source_id": ds.id,
            "source_name": ds.name,
            "table_name": "equip_events",
            "entity_column": "line_code",
            "timestamp_column": "event_ts",
            "event_type_column": "event_type",
            "record_id_column": "event_id",
            "event_window_lag_periods": 0,
            "rule_source": "business_confirmed",
            "status": "confirmed",
        },
    )
    rep = await execute_metric_diagnosis(
        db_session,
        DiagnosisRequest(
            metric_key="m58_teep_ab",
            base_period="2026-11-23",
            target_period="2026-11-30",
            scope={"factory_code": "F01", "line_code": "L01"},
            reconcile_spec={
                "fact_table": "line_shift_daily",
                "date_column": "stat_date",
                "numerator_expr": "SUM(good_racks)",
                "denominator_expr": "MAX(day_theory_racks)",
                "denominator_is_constant_ceiling": True,
                "scale": 100.0,
                "dimension_columns": {"factory_code": "factory_code", "line_code": "line_code", "shift_code": "shift_code"},
            },
            force_drill=True,
        ),
    )
    assert rep["conclusions"]["evidenced_associations"] == []
    assert any(p.get("code") == "event_ownership_unverifiable" for p in rep["conclusions"]["pending_verification"])
    assert rep["fact_card"]["unverifiable_event_bindings"]
    assert rep["delta"] < 0
    assert rep["conclusions"]["verified_facts"]
    assert rep["reconciliation"]["base"]["value"] is not None
    assert rep["reconciliation"]["target"]["value"] is not None


@pytest.mark.asyncio
async def test_p0a_renamed_parent_columns_and_three_level_hierarchy(db_session: AsyncSession, tmp_path: Path):
    """Case Z + 3-level hierarchy: renamed `plant_id`/`line_id` AND `country -> region -> warehouse` both isolate cleanly."""
    # Part 1: Renamed parent & entity columns
    db_path = _build_double_factory_db(
        tmp_path,
        name="renamed_cols.db",
        factory_col_ev="plant_id",
        line_col_ev="line_id",
        extra_events=[
            ("EV-R-F02", "2026-11-30 21:00:00", "F02", "L01", "OTHER_PLANT_STOP", 60.0, "F02 停机"),
            ("EV-R-F01", "2026-11-30 21:00:00", "F01", "L01", "TARGET_PLANT_STOP", 40.0, "F01 停机"),
        ],
    )
    ds = await _register_with_schema(db_session, name="p0a_renamed_ds", db_path=db_path)
    await _register_teep_metric_and_entity(
        db_session,
        ds=ds,
        metric_key="m58_teep_z",
        entity_key="m58_line_z",
        event_binding={
            "source_id": ds.id,
            "source_name": ds.name,
            "table_name": "equip_events",
            "entity_column": "line_id",
                    "scope_columns": {"factory_code": "plant_id"},
                    "parent_scope_columns": {"factory_code": "plant_id"},
            "timestamp_column": "event_ts",
            "event_type_column": "event_type",
            "record_id_column": "event_id",
            "event_window_lag_periods": 0,
            "rule_source": "business_confirmed",
            "status": "confirmed",
        },
    )
    rep_z = await execute_metric_diagnosis(
        db_session,
        DiagnosisRequest(
            metric_key="m58_teep_z",
            base_period="2026-11-23",
            target_period="2026-11-30",
            scope={"factory_code": "F01", "line_code": "L01"},
            force_drill=True,
        ),
    )
    assert [e["event_type"] for e in rep_z["conclusions"]["evidenced_associations"]] == ["TARGET_PLANT_STOP"]

    # Part 2: 3-level hierarchy (country -> region -> warehouse): CN/EAST/WH01 vs US/EAST/WH01
    db3 = tmp_path / "three_level.db"
    conn = sqlite3.connect(db3)
    conn.execute(
        "CREATE TABLE wh_daily (order_date TEXT, country_code TEXT, region_code TEXT, warehouse_code TEXT, ok_orders REAL, total_orders REAL)"
    )
    conn.execute(
        "CREATE TABLE wh_ev (event_id TEXT PRIMARY KEY, event_ts TEXT, country_code TEXT, region_code TEXT, warehouse_code TEXT, event_type TEXT)"
    )
    start = date(2026, 11, 1)
    for i in range(30):
        d = (start + timedelta(days=i)).isoformat()
        for cc in ("CN", "US"):
            ok_v = 72.0 if (cc == "CN" and d == "2026-11-30") else 96.0
            conn.execute("INSERT INTO wh_daily VALUES (?,?,?,?,?,?)", (d, cc, "EAST", "WH01", ok_v, 100.0))
    conn.execute("INSERT INTO wh_ev VALUES ('E-US', '2026-11-30 10:00:00', 'US', 'EAST', 'WH01', 'US_PORT_HOLD')")
    conn.commit()
    conn.close()
    ds3 = await _register_with_schema(db_session, name="p0a_3lvl", db_path=db3)
    await create_entity(
        db_session,
        {
            "key": "m58_wh_3lvl",
            "label": "仓库",
            "bindings": [{"source_id": ds3.id, "source_name": ds3.name, "table_name": "wh_daily", "column_name": "warehouse_code", "status": "confirmed"}],
            "event_bindings": [
                {
                    "source_id": ds3.id,
                    "source_name": ds3.name,
                    "table_name": "wh_ev",
                    "entity_column": "warehouse_code",
                    "scope_columns": {"country_code": "country_code", "region_code": "region_code"},
                    "parent_scope_columns": {"country_code": "country_code", "region_code": "region_code"},
                    "timestamp_column": "event_ts",
                    "event_type_column": "event_type",
                    "record_id_column": "event_id",
                    "event_window_lag_periods": 0,
                    "rule_source": "business_confirmed",
                    "status": "confirmed",
                }
            ],
        },
    )
    await create_metric(
        db_session,
        {
            "key": "m58_sla_3lvl",
            "name": "跨国仓履约率",
            "source_id": ds3.id,
            "status": "enabled",
            "unit": "%",
            "calc_mode": "expression",
            "aggregation": "ratio",
            "table_name": "wh_daily",
            "date_column": "order_date",
            "sql_expression": "ROUND(SUM(ok_orders) * 100.0 / NULLIF(SUM(total_orders), 0), 2)",
            "numerator_expr": "SUM(ok_orders) * 100.0",
            "denominator_expr": "SUM(total_orders)",
            "default_time_grain": "day",
            "dimensions": [
                {"key": "country_code", "label": "国家", "column": "country_code"},
                {"key": "region_code", "label": "大区", "column": "region_code"},
                {"key": "warehouse_code", "label": "仓库", "column": "warehouse_code", "entity_key": "m58_wh_3lvl"},
            ],
        },
    )
    await db_session.commit()
    rep3 = await execute_metric_diagnosis(
        db_session,
        DiagnosisRequest(
            metric_key="m58_sla_3lvl",
            base_period="2026-11-23",
            target_period="2026-11-30",
            scope={"country_code": "CN", "region_code": "EAST", "warehouse_code": "WH01"},
            force_drill=True,
        ),
    )
    assert rep3["conclusions"]["evidenced_associations"] == []


@pytest.mark.asyncio
async def test_p0a_restricted_user_permission_and_trace_redaction(db_session: AsyncSession, tmp_path: Path):
    """Restricted principal without event source permission skips event source; with permission gets redacted trace_ref."""
    db_fact = _build_double_factory_db(tmp_path, name="fact_only.db")
    db_ev = _build_double_factory_db(
        tmp_path,
        name="secret_events.db",
        extra_events=[("EV-SEC-1", "2026-11-30 22:00:00", "F01", "L01", "PRESS_FAULT", 42.0, "主压故障")],
    )
    ds_fact = await _register_with_schema(db_session, name="fact_src", db_path=db_fact)
    ds_ev = await _register_with_schema(db_session, name="secret_ev_src", db_path=db_ev)
    await _register_teep_metric_and_entity(
        db_session,
        ds=ds_fact,
        metric_key="m58_teep_rbac",
        entity_key="m58_line_rbac",
        members=[
            {
                "value": "L01",
                "label": "L01",
                "source_values": {ds_fact.name: "L01", ds_ev.name: "L01"},
            }
        ],
        event_binding={
            "source_id": ds_ev.id,
            "source_name": ds_ev.name,
            "table_name": "equip_events",
            "entity_column": "line_code",
            "scope_columns": {"factory_code": "factory_code"},
            "parent_scope_columns": {"factory_code": "factory_code"},
            "timestamp_column": "event_ts",
            "event_type_column": "event_type",
            "record_id_column": "event_id",
            "event_window_lag_periods": 0,
            "rule_source": "business_confirmed",
            "status": "confirmed",
        },
    )
    viewer = Principal(username="biz_viewer", role="viewer", mode="local")

    # 1. Viewer permitted ONLY on ds_fact (NOT ds_ev) -> skips secret_ev_src cleanly
    with patch("app.monitoring.diagnose.authorized_metric_source_ids", return_value={ds_fact.id}):
        rep_denied = await execute_metric_diagnosis(
            db_session,
            DiagnosisRequest(
                metric_key="m58_teep_rbac",
                base_period="2026-11-23",
                target_period="2026-11-30",
                scope={"factory_code": "F01", "line_code": "L01"},
                force_drill=True,
                principal=viewer,
            ),
        )
    assert rep_denied["conclusions"]["evidenced_associations"] == []
    assert any(p.get("code") == "unauthorized_upstream_skipped" for p in rep_denied["conclusions"]["pending_verification"])

    # 2. Viewer permitted on BOTH ds_fact and ds_ev -> receives trace_ref WITHOUT physical table/datasource name!
    with patch("app.monitoring.diagnose.authorized_metric_source_ids", return_value={ds_fact.id, ds_ev.id}):
        rep_ok = await execute_metric_diagnosis(
            db_session,
            DiagnosisRequest(
                metric_key="m58_teep_rbac",
                base_period="2026-11-23",
                target_period="2026-11-30",
                scope={"factory_code": "F01", "line_code": "L01"},
                force_drill=True,
                principal=viewer,
            ),
        )
    assocs = rep_ok["conclusions"]["evidenced_associations"]
    assert [a["event_type"] for a in assocs] == ["PRESS_FAULT"]
    assert str(assocs[0]["trace_ref"]).startswith("ref:")
    assert "secret_ev_src" not in str(assocs[0])
    assert "equip_events" not in str(assocs[0]["trace_ref"])


# ---------------------------------------------------------------------------
# 2. Business-Confirmed Event Time Windows & Watch Version Freezing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0b_confirmed_lag0_vs_lag1_republish_watch_freeze_and_rollback(
    db_session: AsyncSession, tmp_path: Path
):
    """Cases X, Y, AC, AD + watch version freeze:
    - Confirming lag=0 excludes target-1 & target-5.
    - Confirming lag=1 includes target-1 EVEN WHEN target has routine event, and STILL excludes target-5.
    - Republishing lag=0 later does NOT rewrite existing watch v1 (frozen lag=1); rollback restores frozen lag=1.
    """
    db_path = _build_double_factory_db(
        tmp_path,
        name="p0b_window.db",
        extra_events=[
            # Routine event on target day (every day in history so pruned as background!)
            *[(f"RT-{i}", f"{(date(2026,10,20)+timedelta(days=i)).isoformat()} 08:00:00", "F01", "L01", "ROUTINE_CHECK", 5.0, "常规点检") for i in range(42)],
            # Prev-day sudden event (target-1 = 2026-11-29)
            ("EV-LAG1", "2026-11-29 22:30:00", "F01", "L01", "PREV_DAY_STOP", 48.0, "前一日夜班停机"),
            # Old event at target-5 (2026-11-25) — between base_period (11-23) and target (11-30)
            ("EV-OLD5", "2026-11-25 14:00:00", "F01", "L01", "OLD_FIVE_DAY_STOP", 70.0, "五天前故障"),
        ],
    )
    ds = await _register_with_schema(db_session, name="p0b_win_ds", db_path=db_path)

    ws = await create_workspace(db_session, name="P0B 窗口建模", source_ids=[ds.id], owner="builder")
    await add_source_document(
        db_session,
        workspace_id=ws["id"],
        title="TEEP 口径与事件窗口规范",
        doc_role="business_spec",
        raw_text=(
            "产线 TEEP = (SUM(good_racks) - SUM(scrap_racks)) / (SUM(day_theory_racks) / COUNT(DISTINCT shift_code)) * 100%。\n"
            "仅统计当期关联设备停机事件，不允许自动将关联事件描述为确定因果。"
        ),
        actor="builder",
    )
    await add_source_document(
        db_session,
        workspace_id=ws["id"],
        title="独立日报",
        doc_role="reference_answer",
        structured_tables=[
            {
                "sheet": "daily",
                "columns": ["stat_date", "factory_code", "line_code", "teep"],
                "rows": [
                    {"stat_date": "2026-11-23", "factory_code": "F01", "line_code": "L01", "teep": 72.22},
                    {"stat_date": "2026-11-30", "factory_code": "F01", "line_code": "L01", "teep": 62.22},
                ],
            }
        ],
        actor="builder",
    )
    await run_workspace_analysis(db_session, ws["id"], actor="builder")
    det = await get_workspace_detail(db_session, ws["id"])

    # Confirm all open questions: set event window to strict_same_period_only (lag=0) first!
    ev_q_id = None
    for q in det["questions"]:
        if q["status"] != "open":
            continue
        opt = q.get("recommended_option") or (q["options"][0]["key"] if q.get("options") else None)
        if q["question_key"] == "event_window_and_verification_boundary":
            ev_q_id = q["id"]
            opt = "strict_same_period_only"
        await resolve_modeling_question(
            db_session,
            workspace_id=ws["id"],
            question_id=q["id"],
            expected_revision=q["revision"],
            action="answer",
            selected_option=opt,
            actor="biz_owner",
        )
    assert ev_q_id is not None

    await verify_workspace_candidates(db_session, ws["id"])
    det = await get_workspace_detail(db_session, ws["id"])
    pub_keys = [
        c["candidate_key"]
        for c in det["candidates"]
        if c["kind"] in ("metric", "entity", "event_binding") and not c["blocks_formal_alert"]
    ]
    pub1 = await publish_workspace_candidates(
        db_session,
        workspace_id=ws["id"],
        expected_revision=det["revision"],
        selected_candidate_keys=pub_keys,
        request_id="pub_p0b_lag0",
        actor="builder",
    )
    metric_key = (pub1["applied_summary"].get("metrics_published") or [None])[0]
    if not metric_key:
        det_p = await get_workspace_detail(db_session, ws["id"])
        metric_key = next(c["target_ref"] for c in det_p["candidates"] if c["kind"] == "metric" and not c["payload"].get("is_factor_child"))

    # 1. With lag=0: BOTH PREV_DAY_STOP (11-29) and OLD_FIVE_DAY_STOP (11-25) are EXCLUDED!
    rep_lag0 = await execute_metric_diagnosis(
        db_session,
        DiagnosisRequest(
            metric_key=metric_key,
            base_period="2026-11-23",
            target_period="2026-11-30",
            scope={"factory_code": "F01", "line_code": "L01"},
            force_drill=True,
        ),
    )
    assert rep_lag0["conclusions"]["evidenced_associations"] == []
    win0 = rep_lag0["attribution_tree"]["stages"]["l3_topology_events"]["event_windows_checked"][0]
    assert win0["lag_periods"] == 0
    assert win0["start_period"] == "2026-11-30" and win0["end_period"] == "2026-11-30"

    # 2. Withdraw & change to same_period_with_onsite_check (lag=1), republish!
    det = await get_workspace_detail(db_session, ws["id"])
    ev_q = next(q for q in det["questions"] if q["id"] == ev_q_id)
    await resolve_modeling_question(
        db_session,
        workspace_id=ws["id"],
        question_id=ev_q_id,
        expected_revision=ev_q["revision"],
        action="withdraw",
        actor="biz_owner",
    )
    det = await get_workspace_detail(db_session, ws["id"])
    ev_q = next(q for q in det["questions"] if q["id"] == ev_q_id)
    await resolve_modeling_question(
        db_session,
        workspace_id=ws["id"],
        question_id=ev_q_id,
        expected_revision=ev_q["revision"],
        action="answer",
        selected_option="same_period_with_onsite_check",
        actor="biz_owner",
    )
    det = await get_workspace_detail(db_session, ws["id"])
    ev_keys = [c["candidate_key"] for c in det["candidates"] if c["kind"] == "event_binding"]
    await publish_workspace_candidates(
        db_session,
        workspace_id=ws["id"],
        expected_revision=det["revision"],
        selected_candidate_keys=ev_keys,
        request_id="pub_p0b_lag1",
        actor="builder",
    )

    # With lag=1: PREV_DAY_STOP (11-29) IS INCLUDED despite routine 11-30 event; OLD_FIVE_DAY_STOP (11-25) stays EXCLUDED!
    rep_lag1 = await execute_metric_diagnosis(
        db_session,
        DiagnosisRequest(
            metric_key=metric_key,
            base_period="2026-11-23",
            target_period="2026-11-30",
            scope={"factory_code": "F01", "line_code": "L01"},
            force_drill=True,
        ),
    )
    assert [e["event_type"] for e in rep_lag1["conclusions"]["evidenced_associations"]] == ["PREV_DAY_STOP"]

    # 3. Create watch v1 while lag=1 is live -> freezes lag=1 on MetricWatchVersion!
    w = await create_watch(
        db_session,
        owner="builder",
        name="P0B 冻结版本验证",
        metric_key=metric_key,
        draft_config={
            "scope": {"factory_code": "F01", "line_code": "L01"},
            "grain": "day",
            "baseline": {"kind": "same_weekday_prev_week"},
            "rule": {"direction": "down", "drop_pp": 3.0, "change_unit": "pp", "consecutive": 1},
            "budget": {"max_queries": 12, "max_depth": 2, "max_hops": 1, "max_llm_calls": 0},
        },
    )
    v1 = await create_watch_version(db_session, watch_id=w["id"], expected_revision=w["revision"], config=None, actor="builder")
    assert next(iter(v1["event_policy"].values()))["event_window_lag_periods"] == 1
    await transition_watch_state(
        db_session, watch_id=w["id"], expected_revision=v1["watch_revision"], target_state="shadow"
    )

    # 4. Now switch entity back to lag=0 & republish! Watch v1 MUST keep frozen lag=1!
    det = await get_workspace_detail(db_session, ws["id"])
    ev_q = next(q for q in det["questions"] if q["id"] == ev_q_id)
    await resolve_modeling_question(
        db_session, workspace_id=ws["id"], question_id=ev_q_id, expected_revision=ev_q["revision"], action="withdraw", actor="biz_owner"
    )
    det = await get_workspace_detail(db_session, ws["id"])
    ev_q = next(q for q in det["questions"] if q["id"] == ev_q_id)
    await resolve_modeling_question(
        db_session, workspace_id=ws["id"], question_id=ev_q_id, expected_revision=ev_q["revision"], action="answer", selected_option="strict_same_period_only", actor="biz_owner"
    )
    det = await get_workspace_detail(db_session, ws["id"])
    await publish_workspace_candidates(
        db_session,
        workspace_id=ws["id"],
        expected_revision=det["revision"],
        selected_candidate_keys=ev_keys,
        request_id="pub_p0b_back_lag0",
        actor="builder",
    )

    # Watch v1 check on 2026-11-30 MUST still find PREV_DAY_STOP because v1 froze lag=1!
    chk_v1 = await execute_watch_check(
        db_session, watch_id=w["id"], target_period="2026-11-30", run_diagnosis_inline=True
    )
    run_id_v1 = chk_v1["observation"]["diagnosis_run_id"]
    art_v1 = (
        await db_session.execute(select(Artifact).where(Artifact.run_id == run_id_v1, Artifact.kind == "diagnosis_report").limit(1))
    ).scalars().first()
    rep_v1 = load_artifact(art_v1.id)
    assert [e["event_type"] for e in rep_v1["conclusions"]["evidenced_associations"]] == ["PREV_DAY_STOP"]

    # Create watch v2 (freezes new lag=0), then rollback to v1 -> rollback restores frozen lag=1!
    w_row = await db_session.get(MetricWatch, w["id"])
    v2 = await create_watch_version(db_session, watch_id=w["id"], expected_revision=w_row.revision, config=None, actor="builder")
    assert next(iter(v2["event_policy"].values()))["event_window_lag_periods"] == 0
    v3_rb = await rollback_watch_version(
        db_session, watch_id=w["id"], expected_revision=v2["watch_revision"], target_version=1, actor="builder"
    )
    assert next(iter(v3_rb["event_policy"].values()))["event_window_lag_periods"] == 1


@pytest.mark.asyncio
async def test_p0b_cross_month_cross_year_utc_timezone_cutoff_and_unconfirmed_default(
    db_session: AsyncSession, tmp_path: Path
):
    """Cross-month, cross-year, UTC 'Z' -> Asia/Shanghai, cross-midnight cutoff=8, and unconfirmed legacy conservative lag=0."""
    db_path = tmp_path / "p0b_boundaries.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE prod_d (stat_date TEXT, line_code TEXT, good_racks REAL, theory_racks REAL)")
    conn.execute("CREATE TABLE ev_d (event_id TEXT PRIMARY KEY, event_ts TEXT, line_code TEXT, event_type TEXT)")

    # Span 2025-11-20 .. 2026-01-05 (covers cross-month 2025-12-01 and cross-year 2026-01-01)
    start = date(2025, 11, 20)
    for i in range(47):
        d = (start + timedelta(days=i)).isoformat()
        good = 100.0 if d in ("2025-12-01", "2026-01-01") else 144.0
        conn.execute("INSERT INTO prod_d VALUES (?,?,?,?)", (d, "L01", good, 180.0))

    # Cross-month event on 2025-11-30 (UTC 2025-11-30T14:00:00Z = 2025-11-30 22:00 CST)
    conn.execute("INSERT INTO ev_d VALUES ('EV-CM', '2025-11-30T14:00:00Z', 'L01', 'CROSS_MONTH_STOP')")
    # Cross-year event on 2025-12-31 (UTC 2025-12-31T15:30:00Z = 2025-12-31 23:30 CST)
    conn.execute("INSERT INTO ev_d VALUES ('EV-CY', '2025-12-31T15:30:00Z', 'L01', 'CROSS_YEAR_STOP')")
    # UTC timestamp that crosses date boundary into 2026-01-01 in Asia/Shanghai: 2025-12-31T20:30:00Z = 2026-01-01 04:30 CST
    conn.execute("INSERT INTO ev_d VALUES ('EV-TZ', '2025-12-31T20:30:00Z', 'L01', 'UTC_EARLY_MORNING_ALARM')")
    conn.commit()
    conn.close()

    ds = await _register_with_schema(db_session, name="p0b_bounds_ds", db_path=db_path)
    await create_entity(
        db_session,
        {
            "key": "m58_line_b",
            "label": "产线",
            "bindings": [{"source_id": ds.id, "source_name": ds.name, "table_name": "prod_d", "column_name": "line_code", "status": "confirmed"}],
            "event_bindings": [
                {
                    "source_id": ds.id,
                    "source_name": ds.name,
                    "table_name": "ev_d",
                    "entity_column": "line_code",
                    "timestamp_column": "event_ts",
                    "event_type_column": "event_type",
                    "record_id_column": "event_id",
                    # Unconfirmed legacy binding (lag=None, rule_source="")!
                    "status": "confirmed",
                }
            ],
        },
    )
    await create_metric(
        db_session,
        {
            "key": "m58_teep_b",
            "name": "产线 TEEP",
            "source_id": ds.id,
            "status": "enabled",
            "unit": "%",
            "calc_mode": "expression",
            "aggregation": "ratio",
            "table_name": "prod_d",
            "date_column": "stat_date",
            "sql_expression": "ROUND(SUM(good_racks) * 100.0 / NULLIF(SUM(theory_racks), 0), 2)",
            "numerator_expr": "SUM(good_racks) * 100.0",
            "denominator_expr": "SUM(theory_racks)",
            "default_time_grain": "day",
            "dimensions": [{"key": "line_code", "label": "产线", "column": "line_code", "entity_key": "m58_line_b"}],
        },
    )
    await db_session.commit()

    # 1. Unconfirmed legacy binding on 2026-01-01 (Asia/Shanghai, lag=0):
    #    - Captures UTC_EARLY_MORNING_ALARM (2025-12-31T20:30:00Z -> 2026-01-01 04:30 CST!)
    #    - Excludes CROSS_YEAR_STOP (2025-12-31 23:30 CST) because conservative lag=0!
    #    - Emits `event_window_rule_unconfirmed` warning!
    rep_unconf = await execute_metric_diagnosis(
        db_session,
        DiagnosisRequest(
            metric_key="m58_teep_b",
            base_period="2025-12-25",
            target_period="2026-01-01",
            scope={"line_code": "L01"},
            timezone="Asia/Shanghai",
            force_drill=True,
        ),
    )
    assert [e["event_type"] for e in rep_unconf["conclusions"]["evidenced_associations"]] == ["UTC_EARLY_MORNING_ALARM"]
    assert rep_unconf["conclusions"]["evidenced_associations"][0]["business_period"] == "2026-01-01"
    assert any(p.get("code") == "event_window_rule_unconfirmed" for p in rep_unconf["conclusions"]["pending_verification"])

    # 2. Cross-month (2025-12-01) with frozen lag=1 captures 2025-11-30 CROSS_MONTH_STOP!
    policy_lag1 = {
        "m58_line_b::ev_d": {
            "entity_key": "m58_line_b",
            "table_name": "ev_d",
            "event_window_lag_periods": 1,
            "rule_source": "business_confirmed",
            "rule_version": "frozen:lag1",
            "timezone": "Asia/Shanghai",
            "business_day_cutoff_hour": 0,
        }
    }
    rep_cm = await execute_metric_diagnosis(
        db_session,
        DiagnosisRequest(
            metric_key="m58_teep_b",
            base_period="2025-11-24",
            target_period="2025-12-01",
            scope={"line_code": "L01"},
            timezone="Asia/Shanghai",
            frozen_event_policy=policy_lag1,
            force_drill=True,
        ),
    )
    assert [e["event_type"] for e in rep_cm["conclusions"]["evidenced_associations"]] == ["CROSS_MONTH_STOP"]

    # 3. Cross-year (2026-01-01) with frozen lag=1 captures BOTH CROSS_YEAR_STOP (2025-12-31) & UTC_EARLY_MORNING_ALARM (2026-01-01)
    rep_cy = await execute_metric_diagnosis(
        db_session,
        DiagnosisRequest(
            metric_key="m58_teep_b",
            base_period="2025-12-25",
            target_period="2026-01-01",
            scope={"line_code": "L01"},
            timezone="Asia/Shanghai",
            frozen_event_policy=policy_lag1,
            force_drill=True,
        ),
    )
    assert {"CROSS_YEAR_STOP", "UTC_EARLY_MORNING_ALARM"} == {
        e["event_type"] for e in rep_cy["conclusions"]["evidenced_associations"]
    }

    # 4. Cross-midnight shift cutoff_hour=8 on 2026-01-01 with lag=0:
    #    2026-01-01 04:30 CST falls BEFORE 08:00 cutoff -> belongs to 2025-12-31, so 2026-01-01 lag=0 MUST exclude it!
    policy_cutoff8 = {
        "m58_line_b::ev_d": {
            "entity_key": "m58_line_b",
            "table_name": "ev_d",
            "event_window_lag_periods": 0,
            "rule_source": "business_confirmed",
            "rule_version": "frozen:cutoff8",
            "timezone": "Asia/Shanghai",
            "business_day_cutoff_hour": 8,
        }
    }
    rep_cut = await execute_metric_diagnosis(
        db_session,
        DiagnosisRequest(
            metric_key="m58_teep_b",
            base_period="2025-12-25",
            target_period="2026-01-01",
            scope={"line_code": "L01"},
            timezone="Asia/Shanghai",
            frozen_event_policy=policy_cutoff8,
            force_drill=True,
        ),
    )
    assert rep_cut["conclusions"]["evidenced_associations"] == []


# ---------------------------------------------------------------------------
# 3. P1 · Factor Verification Coverage Aligned With Published Scope
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_modeling_factor_restricted_scope_partial_reverify_primary_decouple_and_runtime(
    db_session: AsyncSession, tmp_path: Path
):
    """Cases AE & AF + runtime enforcement:
    - L01 has planned_racks=0 on middle date 2026-11-18 -> factor_link MUST be `verified_restricted` (NEVER full `verified`),
      separating single_object / sub_grain / rollup evidence.
    - Partial re-verify on L02 preserves L01 exclusion.
    - Primary metric can publish independently without failed/restricted factor links.
    - Publishing restricted factor enforces `applicable_scope` at runtime: L01 stops with `factor_scope_restricted`
      while L02 still computes full closed-form LMDI factor decomposition!
    """
    db_path = _build_double_factory_db(
        tmp_path,
        name="factor_scope_ae_af.db",
        l01_zero_planned_dates={"2026-11-18"},
    )
    # Keep single factory F01 for crisp per-line factor matrix (L01..L04)
    with sqlite3.connect(db_path) as conn:
        conn.execute("DELETE FROM line_shift_daily WHERE factory_code = 'F02'")
        conn.execute("DELETE FROM scrap_daily WHERE factory_code = 'F02'")
        # Give L02 a clean drop on 2026-11-30 too so we can test L02 runtime LMDI decomposition!
        conn.execute(
            "UPDATE line_shift_daily SET good_racks = 54.0, planned_racks = 68.0 "
            "WHERE line_code = 'L02' AND stat_date = '2026-11-30' AND shift_code = 'NIGHT'"
        )
        conn.commit()

    ds = await _register_with_schema(db_session, name="factor_scope_ds", db_path=db_path)
    ws = await create_workspace(db_session, name="P1 因子范围建模", source_ids=[ds.id], owner="builder")
    await add_source_document(
        db_session,
        workspace_id=ws["id"],
        title="TEEP 与乘积因子规范",
        doc_role="business_spec",
        raw_text=(
            "产线 TEEP = (SUM(good_racks) - SUM(scrap_racks)) / (SUM(day_theory_racks) / COUNT(DISTINCT shift_code)) * 100%。\n"
            "TEEP = 计划负荷率 * 计划执行良率（其中计划负荷率 = planned_racks / day_theory_racks，计划执行良率 = net_good / planned_racks）。"
        ),
        actor="builder",
    )
    await add_source_document(
        db_session,
        workspace_id=ws["id"],
        title="独立日报",
        doc_role="reference_answer",
        structured_tables=[
            {
                "sheet": "daily",
                "columns": ["stat_date", "factory_code", "line_code", "value"],
                "rows": [
                    {"stat_date": "2026-11-18", "factory_code": "F01", "line_code": "L01", "value": 72.22},
                    {"stat_date": "2026-11-23", "factory_code": "F01", "line_code": "L01", "value": 72.22},
                    {"stat_date": "2026-11-30", "factory_code": "F01", "line_code": "L01", "value": 62.22},
                    {"stat_date": "2026-11-18", "factory_code": "F01", "line_code": "L02", "value": 72.22},
                    {"stat_date": "2026-11-23", "factory_code": "F01", "line_code": "L02", "value": 72.22},
                    {"stat_date": "2026-11-30", "factory_code": "F01", "line_code": "L02", "value": 65.0},
                ],
            }
        ],
        actor="builder",
    )
    await run_workspace_analysis(db_session, ws["id"], actor="builder")
    det = await get_workspace_detail(db_session, ws["id"])
    for q in det["questions"]:
        if q["status"] == "open":
            opt = q.get("recommended_option") or (q["options"][0]["key"] if q.get("options") else None)
            await resolve_modeling_question(
                db_session,
                workspace_id=ws["id"],
                question_id=q["id"],
                expected_revision=q["revision"],
                action="answer",
                selected_option=opt,
                actor="biz_owner",
            )

    await verify_workspace_candidates(db_session, ws["id"])
    det = await get_workspace_detail(db_session, ws["id"])
    primary_c = next(c for c in det["candidates"] if c["kind"] == "metric" and not c["payload"].get("is_factor_child"))
    factor_links = [c for c in det["candidates"] if c["kind"] == "factor_link"]
    assert primary_c["verification_status"] == "verified"
    assert factor_links, "Expected auto-discovered multiplicative factor link"

    fl = factor_links[0]
    assert fl["verification_status"] == "verified_restricted"
    app_scope = fl["applicable_scope"]
    excl_labels = [e.get("scope", {}).get("line_code") for e in app_scope["excluded_scopes"]]
    ver_labels = [v.get("scope", {}).get("line_code") for v in app_scope["verified_scopes"]]
    assert "L01" in excl_labels
    assert {"L02", "L03", "L04"}.issubset(set(ver_labels))
    assert app_scope["sub_grain_failures"], "L01 DAY/NIGHT zero-denominator sub-grain failures must be recorded separately"
    assert fl["verification_report"]["single_object_evidence"]
    assert fl["verification_report"]["sub_grain_evidence"]
    assert fl["verification_report"]["rollup_evidence"]

    # Partial re-verify on ONLY L02 MUST preserve L01 exclusion!
    await verify_workspace_candidates(db_session, ws["id"], scope={"line_code": "L02"})
    det_after_partial = await get_workspace_detail(db_session, ws["id"])
    fl_after = next(c for c in det_after_partial["candidates"] if c["kind"] == "factor_link")
    assert fl_after["verification_status"] == "verified_restricted"
    assert any(e.get("scope", {}).get("line_code") == "L01" for e in fl_after["applicable_scope"]["excluded_scopes"])

    # Primary-only publish works cleanly even if factor link is NOT selected!
    prev_primary_only = await preview_publish_impact(
        db_session, workspace_id=ws["id"], selected_candidate_keys=[primary_c["candidate_key"]]
    )
    assert prev_primary_only["can_publish"] is True

    # Publish primary + verified_restricted factors & link -> persists `applicable_scope` on SemanticMetric.links
    all_pub_keys = [
        c["candidate_key"]
        for c in det_after_partial["candidates"]
        if c["status"] != "rejected"
        and (not c["blocks_formal_alert"] or c["verification_status"] == "verified_restricted")
    ]
    pub = await publish_workspace_candidates(
        db_session,
        workspace_id=ws["id"],
        expected_revision=det_after_partial["revision"],
        selected_candidate_keys=all_pub_keys,
        request_id="pub_factor_restricted",
        actor="builder",
    )
    det_after_pub = await get_workspace_detail(db_session, ws["id"])
    primary_after = next(c for c in det_after_pub["candidates"] if c["candidate_key"] == primary_c["candidate_key"])
    primary_key = primary_after["target_ref"] or (pub["applied_summary"].get("metrics_published") or [None])[0]
    m_live = await get_metric(db_session, primary_key)
    live_fls = [l for l in (m_live.links or []) if l.get("kind") == "factor"]
    assert live_fls and live_fls[0].get("applicable_scope", {}).get("scope_mode") == "restricted"

    # Runtime check A: L01 is in excluded_scopes -> stops cleanly with `factor_scope_restricted` (NO fake numbers!)
    rep_l01 = await execute_metric_diagnosis(
        db_session,
        DiagnosisRequest(
            metric_key=primary_key,
            base_period="2026-11-23",
            target_period="2026-11-30",
            scope={"factory_code": "F01", "line_code": "L01"},
            force_drill=True,
        ),
    )
    assert rep_l01["factor_decomposition"]["performed"] is False
    assert rep_l01["factor_decomposition"]["status"] == "factor_scope_restricted"
    assert any(p.get("kind") == "factor_not_computable" for p in rep_l01["conclusions"]["pending_verification"])

    # Runtime check B: L02 is in verified_scopes -> runs full closed-form LMDI decomposition!
    rep_l02 = await execute_metric_diagnosis(
        db_session,
        DiagnosisRequest(
            metric_key=primary_key,
            base_period="2026-11-23",
            target_period="2026-11-30",
            scope={"factory_code": "F01", "line_code": "L02"},
            force_drill=True,
        ),
    )
    assert rep_l02["factor_decomposition"]["performed"] is True
    assert rep_l02["factor_decomposition"]["closure_verified"] is True
    assert len(rep_l02["factor_decomposition"]["factors"]) >= 2


# ---------------------------------------------------------------------------
# 4. §6 · Real `monitoring_scheduler_tick` E2E, Single-Source Consistency & Old-Report Re-Evaluation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_real_scheduler_tick_e2e_single_source_and_controlled_reevaluation(
    db_session: AsyncSession, tmp_path: Path
):
    """Real scheduler tick -> persisted warning/breach/incident/diagnosis_report -> single-source Follow-Up & Weekly Report -> controlled re-evaluation."""
    db_path = _build_double_factory_db(
        tmp_path,
        name="sched_e2e.db",
        extra_events=[
            ("EV-F01-30", "2026-11-30 22:10:00", "F01", "L01", "MOULD_HEATER_FAULT", 48.0, "F01 L01 夜班温控停机 48 分钟"),
            ("EV-F02-30", "2026-11-30 22:10:00", "F02", "L01", "OTHER_PLANT_STOP", 60.0, "F02 L01 停机（禁止混入 F01）"),
        ],
    )
    ds = await _register_with_schema(db_session, name="sched_e2e_ds", db_path=db_path)
    await _register_teep_metric_and_entity(
        db_session,
        ds=ds,
        metric_key="m58_teep_sched",
        entity_key="m58_line_sched",
        event_binding={
            "source_id": ds.id,
            "source_name": ds.name,
            "table_name": "equip_events",
            "entity_column": "line_code",
            "scope_columns": {"factory_code": "factory_code"},
            "parent_scope_columns": {"factory_code": "factory_code"},
            "timestamp_column": "event_ts",
            "event_type_column": "event_type",
            "record_id_column": "event_id",
            "detail_columns": ["duration_min", "summary"],
            "event_window_lag_periods": 0,
            "rule_source": "business_confirmed",
            "rule_version": "ws:sched:v1",
            "status": "confirmed",
        },
    )

    w = await create_watch(
        db_session,
        owner="builder",
        name="调度端到端监控",
        metric_key="m58_teep_sched",
        draft_config={
            "scope": {"factory_code": "F01", "line_code": "L01"},
            "grain": "day",
            "timezone": "Asia/Shanghai",
            "baseline": {"kind": "same_weekday_prev_week"},
            "rule": {"direction": "down", "drop_pp": 3.0, "change_unit": "pp", "consecutive": 2, "recover_pp": 1.0, "recover_periods": 2},
            "budget": {"max_queries": 12, "max_depth": 2, "max_hops": 1, "max_llm_calls": 0},
            "schedule": {"cron": "0 8 * * *"},
        },
    )
    ver = await create_watch_version(db_session, watch_id=w["id"], expected_revision=w["revision"], config=None, actor="builder")
    await transition_watch_state(
        db_session, watch_id=w["id"], expected_revision=ver["watch_revision"], target_state="shadow"
    )
    # Set next_check_at due for 2026-11-30 08:00 Asia/Shanghai (checks settled 2026-11-29!)
    w_row = await db_session.get(MetricWatch, w["id"])
    t_day1 = datetime(2026, 11, 30, 0, 5, tzinfo=timezone.utc)  # 08:05 CST
    w_row.next_check_at = t_day1 - timedelta(minutes=1)
    await db_session.commit()

    # Tick 1 (2026-11-30 08:05 CST -> checks settled 2026-11-29 -> consecutive=1 warning)
    r1 = await monitoring_scheduler_tick(now=t_day1)
    assert len(r1) == 1

    # Tick 2 (2026-12-01 08:05 CST -> checks settled 2026-11-30 -> consecutive=2 BREACHED + auto-diagnosis!)
    t_day2 = datetime(2026, 12, 1, 0, 5, tzinfo=timezone.utc)
    r2 = await monitoring_scheduler_tick(now=t_day2)
    assert any(x.startswith("watch:") for x in r2)
    assert any(x.startswith("obs:") for x in r2)

    # Tick 3 (repeat at 2026-12-01 08:06 CST -> idempotent 0 duplicate executions!)
    r3 = await monitoring_scheduler_tick(now=t_day2 + timedelta(minutes=1))
    assert len(r3) == 0

    obs_rows = list(
        (
            await db_session.execute(
                select(MetricObservation).where(MetricObservation.watch_id == w["id"]).order_by(MetricObservation.period_end)
            )
        ).scalars().all()
    )
    assert [(o.period_end, o.gate_status) for o in obs_rows] == [
        ("2026-11-29", "warning"),
        ("2026-11-30", "breached"),
    ]
    diag_run_id = obs_rows[-1].diagnosis_run_id
    assert diag_run_id
    art = (
        await db_session.execute(select(Artifact).where(Artifact.run_id == diag_run_id, Artifact.kind == "diagnosis_report").limit(1))
    ).scalars().first()
    rep = load_artifact(art.id)
    assert [e["event_type"] for e in rep["conclusions"]["evidenced_associations"]] == ["MOULD_HEATER_FAULT"]
    assert "OTHER_PLANT_STOP" not in rep["summary_markdown"]

    # Single-source consistency: Follow-Up Q&A & Weekly Report must cite MOULD_HEATER_FAULT and NEVER OTHER_PLANT_STOP!
    qa = await answer_diagnosis_followup(
        db_session,
        report=rep,
        question="本次下降有哪些关联事件线索和原始记录来源？",
        allow_live_exploration=False,
    )
    assert "MOULD_HEATER_FAULT" in qa["answer_markdown"]
    assert "EV-F01-30" in qa["answer_markdown"]
    assert "OTHER_PLANT_STOP" not in qa["answer_markdown"]

    weekly = await build_weekly_report(db_session, days=14, metric_key="m58_teep_sched")
    assert weekly["core_anomalies"]
    assert any("MOULD_HEATER_FAULT" in s for s in weekly["core_anomalies"][0]["event_clues_summary"])
    assert "OTHER_PLANT_STOP" not in weekly["markdown"]

    # Controlled identification & re-evaluation of a legacy-shaped sealed report (preserving original artifact!)
    legacy_run_id = "legacyrun000000000000000000000001"
    db_session.add(
        Run(
            id=legacy_run_id,
            workflow_name="legacy_diagnosis",
            status="succeeded",
            input={"metric_key": "m58_teep_sched"},
            output={},
            started_by="builder",
        )
    )
    await db_session.commit()
    legacy_payload = {
        "ok": True,
        "status": "completed",
        "verdict": "attributed",
        "diagnosis_run_id": legacy_run_id,
        "manifest_hash": "legacy_hash_1234",
        "metric_key": "m58_teep_sched",
        "metric_name": "产线 TEEP",
        "scope": {"factory_code": "F01", "line_code": "L01"},
        "scope_label": "工厂=F01 · 产线=L01",
        "base_period": "2026-11-23",
        "target_period": "2026-11-30",
        "delta": rep["delta"],
        "time_grain": "day",
        "timezone": "Asia/Shanghai",
        "conclusions": {
            "evidenced_associations": [
                {
                    "kind": "enriched_event",
                    "event_type": "OTHER_PLANT_STOP",
                    "ctrl_cohort_size": 0,
                    "lift": 100.0,
                    "claim": "旧版错误混入他厂停机",
                }
            ],
            "verified_facts": [],
            "quantified_contributions": [],
            "pending_verification": [],
        },
        "factor_decomposition": {"performed": False, "status": "no_confirmed_factors"},
    }
    legacy_art_id = await put_json(
        legacy_payload,
        kind="diagnosis_report",
        run_id=legacy_run_id,
        node_id="agent1",
        meta={"metric_key": "m58_teep_sched", "status": "completed"},
    )
    await db_session.commit()

    audit_res = await audit_potentially_affected_reports(db_session, metric_key="m58_teep_sched")
    assert any(it["run_id"] == legacy_run_id for it in audit_res["items"])
    assert not any(it["run_id"] == diag_run_id for it in audit_res["items"])

    reeval = await reevaluate_diagnosis_report(
        db_session,
        original_run_id=legacy_run_id,
        actor="auditor",
        reason="复核旧报告跨厂事件隔离",
    )
    assert reeval["diagnosis_run_id"] != legacy_run_id
    assert reeval["reevaluation_audit"]["original_run_id"] == legacy_run_id
    assert reeval["reevaluation_audit"]["original_preserved"] is True
    assert reeval["reevaluation_audit"]["diff_summary"]["old_event_types"] == ["OTHER_PLANT_STOP"]
    assert reeval["reevaluation_audit"]["diff_summary"]["new_event_types"] == ["MOULD_HEATER_FAULT"]
    # Verify original artifact is 100% untouched!
    orig_still = load_artifact(legacy_art_id)
    assert orig_still["conclusions"]["evidenced_associations"][0]["event_type"] == "OTHER_PLANT_STOP"
