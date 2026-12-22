"""Scenario B (Cross-Industry Reuse Proof): 70-Day Order On-Time Fulfillment SLA Fixture.

Demonstrates that AgentLab's monitoring kernel (`MetricWatch`, `policy.py`, `replay.py`,
`reconcile.py`, `diagnose.py`, `investigator.py`, `episodes.py`, `worker.py`, `notifications.py`)
runs identically on a completely non-manufacturing domain with ZERO platform core modifications.

Exact multiplicative identity:
    fulfillment_sla (%) = dispatch_on_time_rate (%) * transit_on_time_rate (%) / 100
    - Normal baseline: 90.00% * 95.00% = 85.50%
    - Anomaly drop:    90.00% * 80.00% = 72.00% (-13.50 pp)
      * Factor contribs: transit_on_time_rate = -13.50 pp, dispatch_on_time_rate = 0.00 pp
      * Carrier drilldown (equal 500/500 order weights):
        - CARRIER_A: 85.50% -> 85.50% (0.00 pp)
        - CARRIER_B: 85.50% -> 58.50% (-13.50 pp)
      * Associated event: CARRIER_OUTAGE only on WH01/CARRIER_B during anomaly days
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
import sqlite3

_FULFILLMENT_SCHEMA = """
CREATE TABLE synth_orders_daily (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    region_code TEXT NOT NULL,
    warehouse_code TEXT NOT NULL,
    carrier_code TEXT NOT NULL,
    order_date TEXT NOT NULL,
    total_orders REAL NOT NULL,
    dispatched_on_time REAL NOT NULL,
    delivered_on_time REAL NOT NULL,
    is_valid INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE synth_logistics_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    region_code TEXT NOT NULL,
    warehouse_code TEXT NOT NULL,
    carrier_code TEXT,
    event_time TEXT NOT NULL,
    end_time TEXT,
    event_type TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'WARN',
    summary TEXT NOT NULL DEFAULT ''
);
"""


@dataclass(frozen=True)
class FulfillmentSlaScenario:
    db_path: Path
    region_code: str
    target_warehouse: str
    control_warehouses: tuple[str, ...]
    warmup_start: str
    eval_start: str
    eval_end: str
    drop_days: tuple[str, ...]
    recovery_days: tuple[str, ...]


def build_70day_fulfillment_sla_db(db_path: Path) -> FulfillmentSlaScenario:
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(str(db_path))
    warmup_start = date(2026, 10, 11)
    eval_start = date(2026, 10, 26)
    eval_end = date(2026, 12, 19)  # 70 total days (15 warmup + 55 eval)
    drop_ds = (date(2026, 12, 2), date(2026, 12, 3), date(2026, 12, 4))
    recov_ds = (date(2026, 12, 5), date(2026, 12, 6), date(2026, 12, 7))
    control_whs = ("WH02", "WH03")

    try:
        conn.executescript(_FULFILLMENT_SCHEMA)
        total_days = (eval_end - warmup_start).days + 1
        for idx in range(total_days):
            d = warmup_start + timedelta(days=idx)
            ds = d.isoformat()

            # --- Target Warehouse WH01 (2 carriers: CARRIER_A, CARRIER_B, 500 orders each) ---
            if d in drop_ds:
                # CARRIER_A stays 85.5% (450 dispatched, 427.5 delivered)
                # CARRIER_B drops to 58.5% (450 dispatched, 292.5 delivered) -> WH01 total: 900/1000 * 720/900 = 72.00%
                carrier_specs = [
                    ("CARRIER_A", 500.0, 450.0, 427.5),
                    ("CARRIER_B", 500.0, 450.0, 292.5),
                ]
            else:
                # Baseline / recovery: 90.0% dispatch * 95.0% transit = 85.50%
                carrier_specs = [
                    ("CARRIER_A", 500.0, 450.0, 427.5),
                    ("CARRIER_B", 500.0, 450.0, 427.5),
                ]

            for car, tot, disp, deliv in carrier_specs:
                conn.execute(
                    "INSERT INTO synth_orders_daily "
                    "(region_code, warehouse_code, carrier_code, order_date, total_orders, dispatched_on_time, delivered_on_time, is_valid) "
                    "VALUES ('EAST', 'WH01', ?, ?, ?, ?, ?, 1)",
                    (car, ds, tot, disp, deliv),
                )

            # --- Control Warehouses WH02, WH03 (stable at 88.0%) ---
            for wh in control_whs:
                for car in ("CARRIER_A", "CARRIER_B"):
                    conn.execute(
                        "INSERT INTO synth_orders_daily "
                        "(region_code, warehouse_code, carrier_code, order_date, total_orders, dispatched_on_time, delivered_on_time, is_valid) "
                        "VALUES ('EAST', ?, ?, ?, 500.0, 460.0, 440.0, 1)",
                        (wh, car, ds),
                    )

            # --- Events ---
            for wh in ("WH01", *control_whs):
                conn.execute(
                    "INSERT INTO synth_logistics_events "
                    "(region_code, warehouse_code, carrier_code, event_time, end_time, event_type, severity, summary) "
                    "VALUES ('EAST', ?, 'CARRIER_A', ?, ?, 'DAILY_SORT_SYNC', 'INFO', 'Routine warehouse sync')",
                    (wh, f"{ds} 06:00:00", f"{ds} 06:15:00"),
                )
            if d in drop_ds:
                conn.execute(
                    "INSERT INTO synth_logistics_events "
                    "(region_code, warehouse_code, carrier_code, event_time, end_time, event_type, severity, summary) "
                    "VALUES ('EAST', 'WH01', 'CARRIER_B', ?, ?, 'CARRIER_OUTAGE', 'HIGH', 'Carrier B regional hub congestion')",
                    (f"{ds} 10:00:00", f"{ds} 16:00:00"),
                )
        conn.commit()
    finally:
        conn.close()

    return FulfillmentSlaScenario(
        db_path=db_path,
        region_code="EAST",
        target_warehouse="WH01",
        control_warehouses=control_whs,
        warmup_start=warmup_start.isoformat(),
        eval_start=eval_start.isoformat(),
        eval_end=eval_end.isoformat(),
        drop_days=tuple(d.isoformat() for d in drop_ds),
        recovery_days=tuple(d.isoformat() for d in recov_ds),
    )
