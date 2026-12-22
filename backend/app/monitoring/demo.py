"""Isolated, Repeatable Synthetic Monitoring Demo Environment (`demo.py`).

Creates and resets a strictly isolated synthetic demonstration environment for BOTH:
- Scenario A: Manufacturing TEEP (60-day synthetic dataset: 72% -> 63% drop, U_plan LMDI, shift drilldown,
  missing day, incomplete shift day, escalation, recovery, SCHEDULE_REDUCTION enriched & ROUTINE_CALIBRATION pruned)
- Scenario B: Logistics Order On-Time Fulfillment SLA (70-day synthetic dataset: 94% -> 80.5% drop,
  transit rate factor, CARRIER_B drilldown, CARRIER_OUTAGE event)

Strict Isolation Guarantees:
- SQLite files live ONLY under `settings.data_dir / "demo_monitoring/"`.
- Every datasource, metric, entity, and watch is prefixed with `demo_mon_` / `[合成演示]`.
- NEVER touches, modifies, or deletes `iot_teep` or any real customer metrics/datasources/schedules.
- Watches stay in `shadow` (silent observation) mode with ZERO outbound notifications!
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.data.engine import engines
from app.data.entities import create_entity
from app.data.introspect import introspect
from app.data.semantic_metrics import create_metric
from app.db.base import new_id
from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.db.models_monitoring import MetricWatch
from app.db.models_ontology import CanonicalEntity
from app.monitoring.store import create_watch, create_watch_version, transition_watch_state
from app.monitoring.worker import execute_watch_check

DEMO_PREFIX = "[合成演示]"
DEMO_TEEP_SOURCE_NAME = "demo_mon_teep_synth"
DEMO_SLA_SOURCE_NAME = "demo_mon_sla_synth"
DEMO_METRIC_KEYS = (
    "demo_mon_teep",
    "demo_mon_u_plan",
    "demo_mon_oee",
    "demo_mon_order_sla",
    "demo_mon_dispatch_rate",
    "demo_mon_transit_rate",
)
DEMO_ENTITY_KEYS = ("demo_mon_prod_line", "demo_mon_warehouse")

_TEEP_SQL = """
WITH lc AS (
    SELECT factory_code, line_code, AVG(std_slots) AS std_slots
    FROM synth_line_master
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
        AVG(CASE WHEN p.cycle_sec > 0 THEN p.cycle_sec END) AS cycle_sec,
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
    ROUND(SUM(s.good_carriers) * 100.0 / NULLIF(SUM(s.full_cap_carriers), 0), 2) AS teep
FROM joined s
WHERE 1=1 {{and_where}}
{{group_by}}
{{order_by}}
""".strip()

_U_PLAN_SQL = """
WITH lc AS (
    SELECT factory_code, line_code, AVG(std_slots) AS std_slots
    FROM synth_line_master
    GROUP BY factory_code, line_code
),
prod_shift AS (
    SELECT
        p.factory_code,
        p.line_code,
        p.stat_date,
        p.shift_code,
        SUM(CASE
            WHEN p.plan_open_sec IS NOT NULL AND p.plan_stop_sec IS NOT NULL
            THEN (CASE WHEN (p.plan_open_sec - p.plan_stop_sec) > 0 THEN (p.plan_open_sec - p.plan_stop_sec) ELSE 0 END)
        END) AS plan_run_sec,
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

_OEE_SQL = """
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
        SUM(CASE
            WHEN p.plan_open_sec IS NOT NULL AND p.plan_stop_sec IS NOT NULL
            THEN (CASE WHEN (p.plan_open_sec - p.plan_stop_sec) > 0 THEN (p.plan_open_sec - p.plan_stop_sec) ELSE 0 END)
        END) AS plan_run_sec,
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


def _demo_dir() -> Path:
    d = Path(settings.data_dir) / "demo_monitoring"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _build_demo_teep_sqlite(db_path: Path) -> None:
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE synth_line_master (
                factory_code TEXT NOT NULL, line_code TEXT NOT NULL, line_name TEXT NOT NULL,
                line_type TEXT NOT NULL DEFAULT 'molding', std_slots REAL NOT NULL,
                line_state TEXT NOT NULL DEFAULT 'active', PRIMARY KEY (factory_code, line_code)
            );
            CREATE TABLE synth_carrier_factors (part_code TEXT PRIMARY KEY, conv_factor REAL NOT NULL);
            CREATE TABLE synth_line_production (
                id INTEGER PRIMARY KEY AUTOINCREMENT, factory_code TEXT NOT NULL, line_code TEXT NOT NULL,
                stat_date TEXT NOT NULL, shift_code TEXT NOT NULL DEFAULT 'day', shift_start_ts TEXT,
                shift_end_ts TEXT, plan_open_sec REAL, plan_stop_sec REAL, actual_open_sec REAL,
                actual_run_sec REAL, cycle_sec REAL, plan_carriers REAL, trial_carriers REAL DEFAULT 0,
                actual_output REAL, total_cycles REAL DEFAULT 100, is_valid INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE synth_scrap_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, factory_code TEXT NOT NULL, line_code TEXT NOT NULL,
                stat_date TEXT, shift_code TEXT DEFAULT 'day', part_code TEXT NOT NULL, scrap_parts REAL NOT NULL
            );
            CREATE TABLE synth_line_events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT, factory_code TEXT NOT NULL, line_code TEXT NOT NULL,
                shift_code TEXT, event_time TEXT NOT NULL, end_time TEXT, event_type TEXT NOT NULL,
                severity TEXT NOT NULL DEFAULT 'WARN', work_order_id TEXT, revision INTEGER NOT NULL DEFAULT 1,
                summary TEXT NOT NULL DEFAULT '', operator_phone TEXT NOT NULL DEFAULT '13800000000'
            );
            """
        )
        control_lines = ("L02", "L03", "L04")
        conn.executemany(
            "INSERT INTO synth_line_master VALUES (?, ?, ?, 'molding', 1.0, 'active')",
            [
                ("F01", "L01", "发泡线 L01（合成演示）"),
                ("F01", "L02", "发泡线 L02（对照）"),
                ("F01", "L03", "发泡线 L03（对照）"),
                ("F01", "L04", "发泡线 L04（对照）"),
            ],
        )
        conn.execute("INSERT INTO synth_carrier_factors VALUES ('P01', 1.0)")

        warmup_start = date(2026, 10, 6)
        eval_end = date(2026, 12, 19)
        missing_d = date(2026, 11, 14)
        incomplete_d = date(2026, 11, 19)
        drop_ds = (date(2026, 11, 29), date(2026, 11, 30), date(2026, 12, 1))
        esc_d = date(2026, 12, 2)
        recov_ds = (date(2026, 12, 3), date(2026, 12, 4), date(2026, 12, 5))
        recur_ds = (date(2026, 12, 11), date(2026, 12, 12))
        jitter_seq = [0.0, 0.3, -0.2, 0.4, -0.3, 0.2, -0.1, 0.0, -0.2, 0.3]

        for idx in range((eval_end - warmup_start).days + 1):
            d = warmup_start + timedelta(days=idx)
            ds = d.isoformat()
            nxt = (d + timedelta(days=1)).isoformat()
            if d == missing_d:
                specs = []
            elif d == incomplete_d:
                specs = [("day", f"{ds} 08:00:00", f"{ds} 20:00:00", 34560.0, 0.0, 538.4, 20.0)]
            elif d in drop_ds:
                specs = [
                    ("day", f"{ds} 08:00:00", f"{ds} 20:00:00", 34560.0, 2880.0, 495.2, 20.0),
                    ("night", f"{ds} 20:00:00", f"{nxt} 08:00:00", 34560.0, 5760.0, 452.0, 20.0),
                ]
            elif d == esc_d:
                specs = [
                    ("day", f"{ds} 08:00:00", f"{ds} 20:00:00", 34560.0, 4800.0, 466.4, 20.0),
                    ("night", f"{ds} 20:00:00", f"{nxt} 08:00:00", 34560.0, 8640.0, 408.8, 20.0),
                ]
            elif d in recur_ds:
                specs = [
                    ("day", f"{ds} 08:00:00", f"{ds} 20:00:00", 34560.0, 1920.0, 509.6, 20.0),
                    ("night", f"{ds} 20:00:00", f"{nxt} 08:00:00", 34560.0, 4800.0, 466.4, 20.0),
                ]
            elif d in recov_ds or d in (date(2026, 11, 22), date(2026, 11, 23), date(2026, 11, 24)):
                specs = [
                    ("day", f"{ds} 08:00:00", f"{ds} 20:00:00", 34560.0, 0.0, 538.4, 20.0),
                    ("night", f"{ds} 20:00:00", f"{nxt} 08:00:00", 34560.0, 0.0, 538.4, 20.0),
                ]
            else:
                j_min = jitter_seq[idx % len(jitter_seq)] * 3.0
                p_open = (576.0 + j_min) * 60.0
                good = (p_open / 60.0) * 0.90
                specs = [
                    ("day", f"{ds} 08:00:00", f"{ds} 20:00:00", p_open, 0.0, good + 20.0, 20.0),
                    ("night", f"{ds} 20:00:00", f"{nxt} 08:00:00", p_open, 0.0, good + 20.0, 20.0),
                ]
            for sh, st_ts, en_ts, p_open, p_stop, actual_out, scrap_c in specs:
                p_run = max(p_open - p_stop, 0.0)
                conn.execute(
                    "INSERT INTO synth_line_production "
                    "(factory_code, line_code, stat_date, shift_code, shift_start_ts, shift_end_ts, "
                    " plan_open_sec, plan_stop_sec, actual_open_sec, actual_run_sec, cycle_sec, "
                    " plan_carriers, trial_carriers, actual_output, total_cycles, is_valid) "
                    "VALUES ('F01', 'L01', ?, ?, ?, ?, ?, ?, ?, ?, 60.0, 1.0, 0.0, ?, 100.0, 1)",
                    (ds, sh, st_ts, en_ts, p_open, p_stop, p_open, p_run * 0.9, actual_out),
                )
                conn.execute(
                    "INSERT INTO synth_scrap_events (factory_code, line_code, stat_date, shift_code, part_code, scrap_parts) "
                    "VALUES ('F01', 'L01', ?, ?, 'P01', ?)",
                    (ds, sh, scrap_c),
                )
            for c_idx, lc in enumerate(control_lines):
                p_run_s = (608.0 + jitter_seq[(idx + c_idx) % len(jitter_seq)] * 2.0) * 60.0
                good_c = (p_run_s / 60.0) * 0.90
                for sh, st_ts, en_ts in (("day", f"{ds} 08:00:00", f"{ds} 20:00:00"), ("night", f"{ds} 20:00:00", f"{nxt} 08:00:00")):
                    conn.execute(
                        "INSERT INTO synth_line_production "
                        "(factory_code, line_code, stat_date, shift_code, shift_start_ts, shift_end_ts, "
                        " plan_open_sec, plan_stop_sec, actual_open_sec, actual_run_sec, cycle_sec, "
                        " plan_carriers, trial_carriers, actual_output, total_cycles, is_valid) "
                        "VALUES ('F01', ?, ?, ?, ?, ?, ?, 0.0, ?, ?, 60.0, 1.0, 0.0, ?, 100.0, 1)",
                        (lc, ds, sh, st_ts, en_ts, p_run_s, p_run_s, p_run_s * 0.9, good_c + 10.0),
                    )
                    conn.execute(
                        "INSERT INTO synth_scrap_events (factory_code, line_code, stat_date, shift_code, part_code, scrap_parts) "
                        "VALUES ('F01', ?, ?, ?, 'P01', 10.0)",
                        (lc, ds, sh),
                    )
            for lc in ("L01", *control_lines):
                conn.execute(
                    "INSERT INTO synth_line_events (factory_code, line_code, shift_code, event_time, end_time, event_type, severity, work_order_id, revision, summary) "
                    "VALUES ('F01', ?, 'day', ?, ?, 'ROUTINE_CALIBRATION', 'INFO', ?, 1, '例行开机点检校准')",
                    (lc, f"{ds} 08:05:00", f"{ds} 08:15:00", f"WO-CAL-{lc}-{ds}"),
                )
            if d in drop_ds or d == esc_d:
                conn.execute(
                    "INSERT INTO synth_line_events (factory_code, line_code, shift_code, event_time, end_time, event_type, severity, work_order_id, revision, summary) "
                    "VALUES ('F01', 'L01', 'night', ?, ?, 'SCHEDULE_REDUCTION', 'WARN', ?, 1, '夜班计划排产缩减 96 分钟')",
                    (f"{ds} 20:00:00", f"{ds} 21:36:00", f"WO-SCH-L01-{ds}"),
                )
            if d == esc_d:
                conn.execute(
                    "INSERT INTO synth_line_events (factory_code, line_code, shift_code, event_time, end_time, event_type, severity, work_order_id, revision, summary) "
                    "VALUES ('F01', 'L01', 'night', ?, ?, 'EQUIPMENT_STOP', 'HIGH', ?, 1, '夜班合模机构计划外停机 84 分钟')",
                    (f"{ds} 21:00:00", f"{ds} 22:24:00", f"WO-EQ-L01-{ds}"),
                )
        conn.commit()
    finally:
        conn.close()


def _build_demo_sla_sqlite(db_path: Path) -> None:
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE synth_orders_daily (
                id INTEGER PRIMARY KEY AUTOINCREMENT, region_code TEXT NOT NULL, warehouse_code TEXT NOT NULL,
                carrier_code TEXT NOT NULL, order_date TEXT NOT NULL, total_orders REAL NOT NULL,
                dispatched_on_time REAL NOT NULL, delivered_on_time REAL NOT NULL, is_valid INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE synth_logistics_events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT, region_code TEXT NOT NULL, warehouse_code TEXT NOT NULL,
                carrier_code TEXT, event_time TEXT NOT NULL, end_time TEXT, event_type TEXT NOT NULL,
                severity TEXT NOT NULL DEFAULT 'WARN', summary TEXT NOT NULL DEFAULT ''
            );
            """
        )
        start_d = date(2026, 10, 11)
        end_d = date(2026, 12, 19)
        drop_ds = (date(2026, 12, 10), date(2026, 12, 11), date(2026, 12, 12))
        recov_ds = (date(2026, 12, 13), date(2026, 12, 14), date(2026, 12, 15))
        for idx in range((end_d - start_d).days + 1):
            d = start_d + timedelta(days=idx)
            ds = d.isoformat()
            for wh in ("WH01", "WH02", "WH03"):
                for car in ("CARRIER_A", "CARRIER_B"):
                    total = 100.0
                    disp = 95.0
                    if wh == "WH01" and car == "CARRIER_B" and d in drop_ds:
                        deliv = 62.7  # WH01 drops from 94.05% -> 80.55% (-13.5 pp), all in CARRIER_B!
                    else:
                        deliv = 89.775 if wh == "WH01" else 91.2
                    conn.execute(
                        "INSERT INTO synth_orders_daily (region_code, warehouse_code, carrier_code, order_date, total_orders, dispatched_on_time, delivered_on_time, is_valid) "
                        "VALUES ('EAST', ?, ?, ?, ?, ?, ?, 1)",
                        (wh, car, ds, total, disp, deliv),
                    )
                conn.execute(
                    "INSERT INTO synth_logistics_events (region_code, warehouse_code, carrier_code, event_time, end_time, event_type, severity, summary) "
                    "VALUES ('EAST', ?, 'CARRIER_A', ?, ?, 'DAILY_SORT_CHECK', 'INFO', '日常分拣巡检')",
                    (wh, f"{ds} 07:00:00", f"{ds} 07:15:00"),
                )
            if d in drop_ds:
                conn.execute(
                    "INSERT INTO synth_logistics_events (region_code, warehouse_code, carrier_code, event_time, end_time, event_type, severity, summary) "
                    "VALUES ('EAST', 'WH01', 'CARRIER_B', ?, ?, 'CARRIER_OUTAGE', 'HIGH', '干线承运商 CARRIER_B 华东枢纽运力中断')",
                    (f"{ds} 09:30:00", f"{ds} 16:00:00"),
                )
        conn.commit()
    finally:
        conn.close()


async def reset_isolated_demo_env(session: AsyncSession) -> dict[str, Any]:
    """Safely remove ONLY `[合成演示]` / `demo_mon_` objects, leaving all real data untouched."""
    watches = list(
        (await session.execute(select(MetricWatch).where(MetricWatch.name.like(f"{DEMO_PREFIX}%")))).scalars().all()
    )
    for w in watches:
        await session.delete(w)
    old_sources = list(
        (
            await session.execute(
                select(DataSource.id).where(DataSource.name.in_([DEMO_TEEP_SOURCE_NAME, DEMO_SLA_SOURCE_NAME]))
            )
        ).scalars().all()
    )
    await session.execute(delete(SemanticMetric).where(SemanticMetric.key.in_(DEMO_METRIC_KEYS)))
    await session.execute(delete(CanonicalEntity).where(CanonicalEntity.key.in_(DEMO_ENTITY_KEYS)))
    await session.execute(
        delete(DataSource).where(DataSource.name.in_([DEMO_TEEP_SOURCE_NAME, DEMO_SLA_SOURCE_NAME]))
    )
    await session.commit()
    for sid in old_sources:
        await engines.invalidate(sid)

    d = _demo_dir()
    for fname in ("demo_teep_60d.db", "demo_fulfillment_70d.db"):
        p = d / fname
        if p.exists():
            p.unlink()
    return {"ok": True, "removed_watches": len(watches), "message": "已安全清理全部隔离合成演示环境数据，未影响任何真实数据源或业务指标。"}


async def init_isolated_demo_env(session: AsyncSession, *, actor: str = "demo_admin") -> dict[str, Any]:
    """Initialize (or cleanly reset & re-seed) the isolated 2-industry synthetic demo workbench."""
    await reset_isolated_demo_env(session)
    d = _demo_dir()
    teep_db = d / "demo_teep_60d.db"
    sla_db = d / "demo_fulfillment_70d.db"
    _build_demo_teep_sqlite(teep_db)
    _build_demo_sla_sqlite(sla_db)

    teep_ds = DataSource(
        id=new_id(),
        name=DEMO_TEEP_SOURCE_NAME,
        kind="sqlite",
        database=str(teep_db),
        readonly=True,
        enabled=True,
    )
    sla_ds = DataSource(
        id=new_id(),
        name=DEMO_SLA_SOURCE_NAME,
        kind="sqlite",
        database=str(sla_db),
        readonly=True,
        enabled=True,
    )
    session.add_all([teep_ds, sla_ds])
    await session.flush()
    teep_ds.schema_cache = await introspect(teep_ds)
    sla_ds.schema_cache = await introspect(sla_ds)
    await session.commit()
    await engines.invalidate(teep_ds.id)
    await engines.invalidate(sla_ds.id)

    # Entities + confirmed event bindings (isolated to demo sources!)
    await create_entity(
        session,
        {
            "key": "demo_mon_prod_line",
            "label": "产线（合成演示）",
            "bindings": [
                {
                    "id": "demo_b_line",
                    "source_id": teep_ds.id,
                    "source_name": teep_ds.name,
                    "table_name": "synth_line_production",
                    "column_name": "line_code",
                    "status": "confirmed",
                    "source": "human",
                }
            ],
            "relations": [],
            "event_bindings": [
                {
                    "id": "demo_eb_line",
                    "name": "产线排产与停机事件（合成）",
                    "source_id": teep_ds.id,
                    "source_name": teep_ds.name,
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
    await create_entity(
        session,
        {
            "key": "demo_mon_warehouse",
            "label": "仓库（合成演示）",
            "bindings": [
                {
                    "id": "demo_b_wh",
                    "source_id": sla_ds.id,
                    "source_name": sla_ds.name,
                    "table_name": "synth_orders_daily",
                    "column_name": "warehouse_code",
                    "status": "confirmed",
                    "source": "human",
                }
            ],
            "relations": [],
            "event_bindings": [
                {
                    "id": "demo_eb_wh",
                    "name": "仓配物流异常事件（合成）",
                    "source_id": sla_ds.id,
                    "source_name": sla_ds.name,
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

    teep_dims = [
        {"key": "factory_code", "label": "工厂", "column": "s.factory_code"},
        {"key": "object_id", "label": "产线", "column": "s.line_code", "entity_key": "demo_mon_prod_line"},
        {"key": "shift", "label": "班次", "column": "s.shift_code"},
    ]
    await create_metric(session, {"key": "demo_mon_u_plan", "name": "设备计划利用率（合成）", "unit": "%", "source_id": teep_ds.id, "table_name": "synth_line_production", "calc_mode": "sql_template", "sql_expression": "[合成演示] u_plan", "sql_template": _U_PLAN_SQL, "date_column": "s.stat_date", "dimensions": teep_dims})
    await create_metric(session, {"key": "demo_mon_oee", "name": "有效 OEE（合成）", "unit": "%", "source_id": teep_ds.id, "table_name": "synth_line_production", "calc_mode": "sql_template", "sql_expression": "[合成演示] oee", "sql_template": _OEE_SQL, "date_column": "s.stat_date", "dimensions": teep_dims})
    await create_metric(
        session,
        {
            "key": "demo_mon_teep",
            "name": "产线 TEEP（合成演示）",
            "unit": "%",
            "source_id": teep_ds.id,
            "table_name": "synth_line_production",
            "calc_mode": "sql_template",
            "sql_expression": "[合成演示] teep",
            "sql_template": _TEEP_SQL,
            "date_column": "s.stat_date",
            "dimensions": teep_dims,
            "links": [
                {"kind": "factor", "target_metric_key": "demo_mon_u_plan", "role": "multiplier", "status": "confirmed"},
                {"kind": "factor", "target_metric_key": "demo_mon_oee", "role": "multiplier", "status": "confirmed"},
            ],
        },
    )

    sla_dims = [
        {"key": "region_code", "label": "区域", "column": "region_code"},
        {"key": "warehouse_code", "label": "仓库", "column": "warehouse_code", "entity_key": "demo_mon_warehouse"},
        {"key": "carrier_code", "label": "承运商", "column": "carrier_code"},
    ]
    await create_metric(session, {"key": "demo_mon_dispatch_rate", "name": "准时出库率（合成）", "unit": "%", "source_id": sla_ds.id, "table_name": "synth_orders_daily", "sql_expression": "ROUND(SUM(dispatched_on_time) * 100.0 / NULLIF(SUM(total_orders), 0), 2)", "date_column": "order_date", "dimensions": sla_dims})
    await create_metric(session, {"key": "demo_mon_transit_rate", "name": "干线准时送达率（合成）", "unit": "%", "source_id": sla_ds.id, "table_name": "synth_orders_daily", "sql_expression": "ROUND(SUM(delivered_on_time) * 100.0 / NULLIF(SUM(dispatched_on_time), 0), 2)", "date_column": "order_date", "dimensions": sla_dims})
    await create_metric(
        session,
        {
            "key": "demo_mon_order_sla",
            "name": "订单准时履约率（合成演示）",
            "unit": "%",
            "source_id": sla_ds.id,
            "table_name": "synth_orders_daily",
            "sql_expression": "ROUND(SUM(delivered_on_time) * 100.0 / NULLIF(SUM(total_orders), 0), 2)",
            "date_column": "order_date",
            "dimensions": sla_dims,
            "links": [
                {"kind": "factor", "target_metric_key": "demo_mon_dispatch_rate", "role": "multiplier", "status": "confirmed"},
                {"kind": "factor", "target_metric_key": "demo_mon_transit_rate", "role": "multiplier", "status": "confirmed"},
            ],
        },
    )
    await session.commit()

    teep_spec = {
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

    # Watch 1: Scenario A — Manufacturing TEEP (shadow mode, zero outbound notifications!)
    w_teep = await create_watch(
        session,
        name=f"{DEMO_PREFIX} L01 发泡线 TEEP 日度监控",
        metric_key="demo_mon_teep",
        owner=actor,
        description="隔离合成演示：连续两天低于上周同日 3 个百分点自动归因（含数据质量阻断、升级与恢复）。",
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
            "budget": {"max_queries": 15, "max_depth": 2, "max_hops": 1, "max_seconds": 60, "max_llm_calls": 3, "investigation_mode": "ai_assisted"},
            "reconcile_spec": teep_spec,
            "schedule": {"cron": "0 8 * * *", "on_data_update": False},
            "require_verified_trust": True,
        },
    )
    await create_watch_version(session, watch_id=w_teep["id"], expected_revision=1, config=None, actor=actor, note="60天合成演示初始版")
    await transition_watch_state(session, watch_id=w_teep["id"], expected_revision=2, target_state="shadow", version=1)

    # Watch 2: Scenario B — Logistics Order Fulfillment SLA (shadow mode)
    w_sla = await create_watch(
        session,
        name=f"{DEMO_PREFIX} 华东仓 WH01 订单准时履约率监控",
        metric_key="demo_mon_order_sla",
        owner=actor,
        description="跨行业通用性验证（物流履约）：同星期中位数下降 5 个百分点连续 2 天触发自动归因。",
        draft_config={
            "scope": {"region_code": "EAST", "warehouse_code": "WH01"},
            "grain": "day",
            "timezone": "Asia/Shanghai",
            "baseline": {"kind": "same_weekday_median", "lookback_weeks": 6, "min_points": 4},
            "rule": {"direction": "down", "change_unit": "pp", "drop_pp": 5.0, "consecutive": 2, "recover_pp": 1.0, "recover_periods": 2},
            "budget": {"max_queries": 15, "max_depth": 2, "max_hops": 1, "max_seconds": 60, "max_llm_calls": 3, "investigation_mode": "ai_assisted"},
            "reconcile_spec": sla_spec,
            "schedule": {"cron": "0 9 * * *", "on_data_update": False},
            "require_verified_trust": True,
        },
    )
    await create_watch_version(session, watch_id=w_sla["id"], expected_revision=1, config=None, actor=actor, note="70天物流履约演示版")
    await transition_watch_state(session, watch_id=w_sla["id"], expected_revision=2, target_state="shadow", version=1)

    # Run representative real checks on TEEP (normal, missing, incomplete, drop1, drop2->diagnose, escalation, recovery1..2, recurrence)
    teep_incidents: list[str] = []
    for p, inline in [
        ("2026-11-14", False),  # missing_data
        ("2026-11-19", False),  # data_quality_blocked (missing night shift)
        ("2026-11-28", False),  # normal
        ("2026-11-29", False),  # warning (1/2)
        ("2026-11-30", True),   # breached (2/2) -> full reconciliation + L1/L2/L3 diagnosis!
        ("2026-12-01", False),  # ongoing
        ("2026-12-02", False),  # escalated (58%)
        ("2026-12-03", False),  # recovery 1/2
        ("2026-12-04", False),  # recovered (2/2) -> metric_recovered=True, resolution_state=unverified!
        ("2026-12-11", False),  # recurrence warning 1/2
        ("2026-12-12", True),   # recurrence breached 2/2 -> active open incident!
    ]:
        sim_dt = datetime.fromisoformat(f"{p}T09:00:00+08:00").astimezone(timezone.utc) + timedelta(days=1)
        out = await execute_watch_check(session, watch_id=w_teep["id"], target_period=p, as_of_dt=sim_dt, run_diagnosis_inline=inline)
        if out.get("incident_id") and out["incident_id"] not in teep_incidents:
            teep_incidents.append(out["incident_id"])

    # Run representative real checks on Fulfillment SLA
    sla_incidents: list[str] = []
    for p, inline in [
        ("2026-12-09", False),
        ("2026-12-10", False),  # warning 1/2
        ("2026-12-11", True),   # breached 2/2 -> full diagnosis (CARRIER_B + CARRIER_OUTAGE)!
        ("2026-12-12", False),
    ]:
        sim_dt = datetime.fromisoformat(f"{p}T09:00:00+08:00").astimezone(timezone.utc) + timedelta(days=1)
        out = await execute_watch_check(session, watch_id=w_sla["id"], target_period=p, as_of_dt=sim_dt, run_diagnosis_inline=inline)
        if out.get("incident_id") and out["incident_id"] not in sla_incidents:
            sla_incidents.append(out["incident_id"])

    return {
        "ok": True,
        "synthetic_banner": "当前数据为完全隔离的合成演示环境（[合成演示]），与真实生产/开发业务数据彻底隔离，且已关闭外部通知。",
        "teep_watch_id": w_teep["id"],
        "sla_watch_id": w_sla["id"],
        "teep_incident_ids": teep_incidents,
        "sla_incident_ids": sla_incidents,
        "replay_hint": {
            "teep": {"start_period": "2026-10-21", "end_period": "2026-12-19"},
            "sla": {"start_period": "2026-11-10", "end_period": "2026-12-19"},
        },
    }
