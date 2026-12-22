"""Permanent Regression & Controlled-Clock Real Scheduler Lifecycle Suite.

Exercises the REAL `monitoring_scheduler_tick(now=...)` under a controlled clock across
isolated SQLite databases with ZERO external LLM calls, ZERO external notifications, and
ZERO reliance on manual checks in place of scheduler execution.

Verifies BOTH industries (Manufacturing TEEP & Renamed Logistics SLA) covering ALL 12 states:
1. Check-sheet -> Watch draft (`GET /checks/{run_id}/watch-draft`) & affected-object preview
   (`POST /watches/preview-draft`) + read-only historical replay
2. Normal (0 incidents, 0 LLM calls)
3. Warning (streak=1, 0 incidents)
4. Breached (streak=2 -> 1 incident opened -> scheduler claims & runs diagnosis -> sealed artifact)
5. Duplicate claim (`asyncio.gather` concurrent scheduler ticks -> strictly 1 observation & 0 duplicates)
6. Sustained / ongoing anomaly + onsite confirmation BEFORE recovery (stays deduplicated on SAME incident!)
7. Metric recovery decoupled from onsite cause confirmation (`metric_recovered=True` AND `resolution_state="confirmed"`)
8. Pause & resume (paused watch executes 0 checks; resumed shadow watch continues cleanly)
9. Crash / restart recovery (expired `running` lease reclaimed on next tick with 0 duplicate incidents)
10. Missing data & late-arrival backfill (`missing_data` NEVER becomes business drop; `TriggerEvent` backfills & supersedes)
11. Network / datasource disconnect (`source_unavailable` NEVER becomes business drop; reconnect supersedes cleanly)
12. Permission revocation (`permission_revoked` blocks without RBAC bypass) & historical version switch / rollback
13. Fresh-session sealed artifact verification & cross-industry renamed Logistics SLA E2E.
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import select

from app.api import deps
from app.auth.passwords import hash_password
from app.data import introspect as introspect_mod
from app.data.entities import create_entity
from app.data.semantic_metrics import create_metric
from app.db.base import SessionLocal, new_id
from app.db.models import App, AppGrant, Artifact, DataSource, Run
from app.db.models_identity import User
from app.db.models_monitoring import (
    MetricIncident,
    MetricIncidentEvent,
    MetricObservation,
    MetricWatch,
    MetricWatchVersion,
)
from app.db.models_triggers import TriggerEvent
from app.main import app as fastapi_app
from app.core.artifact_store import load as load_artifact
from app.monitoring.store import (
    create_watch,
    create_watch_version,
    get_watch_health,
    rollback_watch_version,
    transition_watch_state,
)
from app.monitoring.worker import monitoring_scheduler_tick
from tests.appdb import isolated_sqlite_app_db


SH_TZ = ZoneInfo("Asia/Shanghai")


def _sh_utc(day_iso: str, hour: int = 8, minute: int = 5) -> datetime:
    """Return a UTC datetime corresponding to `day_iso hour:minute` in Asia/Shanghai."""
    d = date.fromisoformat(day_iso)
    return datetime(d.year, d.month, d.day, hour, minute, 0, tzinfo=SH_TZ).astimezone(timezone.utc)


def _create_mfg_60d_db(db_path: Path) -> None:
    """Build an isolated synthetic 60-day Manufacturing TEEP SQLite DB with controlled anomalies & recovery."""
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.executescript(
        """
        CREATE TABLE mfg_shift_prod (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            stat_date TEXT NOT NULL,
            factory_code TEXT NOT NULL,
            line_code TEXT NOT NULL,
            shift_code TEXT NOT NULL,
            theory_racks_day REAL NOT NULL,
            planned_racks REAL NOT NULL,
            good_racks REAL NOT NULL
        );
        CREATE TABLE mfg_scrap_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            stat_date TEXT NOT NULL,
            record_date TEXT NOT NULL,
            factory_code TEXT NOT NULL,
            line_code TEXT NOT NULL,
            shift_code TEXT NOT NULL,
            scrap_racks REAL NOT NULL
        );
        CREATE TABLE mfg_line_events (
            event_id TEXT PRIMARY KEY,
            event_ts TEXT NOT NULL,
            factory_code TEXT NOT NULL,
            line_code TEXT NOT NULL,
            event_type TEXT NOT NULL,
            duration_min REAL NOT NULL,
            note TEXT
        );
        """
    )

    start = date(2026, 10, 25)
    # Days up to 2026-12-06; intentionally omit 2026-12-07 initially to test missing_data -> late backfill!
    # Anomalies on F01/L01:
    #   2026-11-29 (drop -6.67pp -> warning)
    #   2026-11-30 (drop -10.00pp -> breached, NIGHT -8.89pp, DAY -1.11pp, with EQUIPMENT_STOP)
    #   2026-12-01 (drop -11.11pp -> sustained/ongoing)
    #   2026-12-02 (drop -8.89pp -> sustained after user confirms!)
    #   2026-12-03 & 2026-12-04 (back to 72.22% -> 2-period recovery!)
    #   2026-12-05 & 2026-12-06 (normal 72.22%)
    #   2026-12-08 (normal 72.22%, tested after disconnect/reconnect)
    drop_good_night = {
        "2026-11-29": (66.0, 56.0, 74.0, 62.0),  # (day_good, night_good, day_plan, night_plan) -> (122-4)/180 = 65.56% (-6.66pp)
        "2026-11-30": (66.0, 50.0, 76.0, 64.0),  # (116-4)/180 = 62.22% (-10.00pp; DAY -1.11, NIGHT -8.89)
        "2026-12-01": (66.0, 48.0, 76.0, 62.0),  # (114-4)/180 = 61.11% (-11.11pp)
        "2026-12-02": (66.0, 52.0, 76.0, 66.0),  # (118-4)/180 = 63.33% (-8.89pp)
    }

    for i in range(46):
        d = start + timedelta(days=i)
        ds = d.isoformat()
        if ds == "2026-12-07":
            # Intentionally missing initially (late arrival backfill test!)
            continue
        for line in ("L01", "L02"):
            if line == "L01" and ds in drop_good_night:
                dg, ng, dp, np_ = drop_good_night[ds]
            else:
                dg, ng, dp, np_ = (68.0, 66.0, 78.0, 76.0)  # (134-4)/180 = 72.22%
            # Split DAY into 2 rows to verify anti-fanout deduplication holds in watches too!
            cur.execute(
                "INSERT INTO mfg_shift_prod (stat_date, factory_code, line_code, shift_code, theory_racks_day, planned_racks, good_racks) VALUES (?,?,?,?,?,?,?)",
                (ds, "F01", line, "DAY", 180.0, dp / 2.0, dg / 2.0),
            )
            cur.execute(
                "INSERT INTO mfg_shift_prod (stat_date, factory_code, line_code, shift_code, theory_racks_day, planned_racks, good_racks) VALUES (?,?,?,?,?,?,?)",
                (ds, "F01", line, "DAY", 180.0, dp / 2.0, dg / 2.0),
            )
            cur.execute(
                "INSERT INTO mfg_shift_prod (stat_date, factory_code, line_code, shift_code, theory_racks_day, planned_racks, good_racks) VALUES (?,?,?,?,?,?,?)",
                (ds, "F01", line, "NIGHT", 180.0, np_, ng),
            )
            cur.execute(
                "INSERT INTO mfg_scrap_log (stat_date, record_date, factory_code, line_code, shift_code, scrap_racks) VALUES (?,?,?,?,?,?)",
                (ds, (d + timedelta(days=1)).isoformat(), "F01", line, "DAY", 2.0),
            )
            cur.execute(
                "INSERT INTO mfg_scrap_log (stat_date, record_date, factory_code, line_code, shift_code, scrap_racks) VALUES (?,?,?,?,?,?)",
                (ds, (d + timedelta(days=1)).isoformat(), "F01", line, "NIGHT", 2.0),
            )

    # Events on F01/L01 during drop window
    cur.execute(
        "INSERT INTO mfg_line_events VALUES (?,?,?,?,?,?,?)",
        ("EV-STOP-01", "2026-11-30 22:15:00", "F01", "L01", "EQUIPMENT_STOP", 48.0, "主轴伺服过载停机"),
    )
    cur.execute(
        "INSERT INTO mfg_line_events VALUES (?,?,?,?,?,?,?)",
        ("EV-STOP-02", "2026-12-01 21:40:00", "F01", "L01", "EQUIPMENT_STOP", 52.0, "主轴伺服复发报警"),
    )
    conn.commit()
    conn.close()


def _insert_late_mfg_day(db_path: Path, day_iso: str, *, line_l01_good: tuple[float, float] = (68.0, 66.0)) -> None:
    """Insert late-arriving rows for `day_iso` to simulate backfill (`补传`)."""
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    d = date.fromisoformat(day_iso)
    for line in ("L01", "L02"):
        dg, ng = line_l01_good if line == "L01" else (68.0, 66.0)
        cur.execute(
            "INSERT INTO mfg_shift_prod (stat_date, factory_code, line_code, shift_code, theory_racks_day, planned_racks, good_racks) VALUES (?,?,?,?,?,?,?)",
            (day_iso, "F01", line, "DAY", 180.0, 78.0, dg),
        )
        cur.execute(
            "INSERT INTO mfg_shift_prod (stat_date, factory_code, line_code, shift_code, theory_racks_day, planned_racks, good_racks) VALUES (?,?,?,?,?,?,?)",
            (day_iso, "F01", line, "NIGHT", 180.0, 76.0, ng),
        )
        cur.execute(
            "INSERT INTO mfg_scrap_log (stat_date, record_date, factory_code, line_code, shift_code, scrap_racks) VALUES (?,?,?,?,?,?)",
            (day_iso, (d + timedelta(days=1)).isoformat(), "F01", line, "DAY", 2.0),
        )
        cur.execute(
            "INSERT INTO mfg_scrap_log (stat_date, record_date, factory_code, line_code, shift_code, scrap_racks) VALUES (?,?,?,?,?,?)",
            (day_iso, (d + timedelta(days=1)).isoformat(), "F01", line, "NIGHT", 2.0),
        )
    conn.commit()
    conn.close()


def _mfg_reconcile_spec() -> dict[str, Any]:
    return {
        "fact_table": "mfg_shift_prod",
        "period_column": "stat_date",
        "numerator_sql": "SUM(f.good_racks)",
        "denominator_sql": "SUM(f.theory_racks_day)",
        "denominator_dedup_column": "theory_racks_day",
        "denominator_dedup_grain": ["factory_code", "line_code", "stat_date"],
        "scale_factor": 100,
        "scope_columns": {
            "factory_code": "factory_code",
            "line_code": "line_code",
            "shift_code": "shift_code",
        },
        "deduction_table": "mfg_scrap_log",
        "deduction_period_column": "stat_date",
        "deduction_amount_sql": "SUM(b.scrap_racks)",
        "deduction_scope_columns": {"factory_code": "factory_code", "line_code": "line_code", "shift_code": "shift_code"},
        "sub_grain_column": "shift_code",
        "expected_sub_grains": ["DAY", "NIGHT"],
    }


def _create_renamed_logistics_db(db_path: Path) -> None:
    """Build a 100% renamed Logistics SLA synthetic SQLite DB (zero manufacturing column names)."""
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.executescript(
        """
        CREATE TABLE ops_daily_fact (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            biz_dt TEXT NOT NULL,
            hub_zone TEXT NOT NULL,
            depot_id TEXT NOT NULL,
            vendor_id TEXT NOT NULL,
            pkg_total REAL NOT NULL,
            pkg_shipped_ok REAL NOT NULL,
            pkg_delivered_ok REAL NOT NULL
        );
        CREATE TABLE ops_incident_log (
            inc_id TEXT PRIMARY KEY,
            log_ts TEXT NOT NULL,
            hub_zone TEXT NOT NULL,
            depot_id TEXT NOT NULL,
            issue_cat TEXT NOT NULL,
            delay_min REAL NOT NULL,
            remark TEXT
        );
        """
    )
    start = date(2026, 11, 10)
    # WH01 drops on 2026-12-10 (-7pp -> warning), 2026-12-11 (-10pp -> breached),
    # 2026-12-12 (-10pp -> ongoing), then recovers on 2026-12-13 & 2026-12-14 (90.00%).
    # WH02 remains normal (90.00%) throughout!
    wh01_drop = {
        "2026-12-10": (83.0, 91.0, 90.0, 95.0),  # (jd_del, jd_ship, sf_del, sf_ship) -> (83+90)/200 = 86.50%? Make larger:
        "2026-12-11": (70.0, 82.0, 90.0, 95.0),  # (70+90)/200 = 80.00% (-10.00pp, JD -10pp, SF 0pp)
        "2026-12-12": (68.0, 80.0, 90.0, 95.0),  # (68+90)/200 = 79.00% (-11.00pp)
    }
    wh01_drop["2026-12-10"] = (76.0, 86.0, 90.0, 95.0)  # (76+90)/200 = 83.00% (-7.00pp)

    for i in range(38):
        d = start + timedelta(days=i)
        ds = d.isoformat()
        for depot in ("WH01", "WH02"):
            if depot == "WH01" and ds in wh01_drop:
                jd_d, jd_s, sf_d, sf_s = wh01_drop[ds]
            else:
                jd_d, jd_s, sf_d, sf_s = (90.0, 95.0, 90.0, 95.0)  # 180/200 = 90.00%
            cur.execute(
                "INSERT INTO ops_daily_fact (biz_dt, hub_zone, depot_id, vendor_id, pkg_total, pkg_shipped_ok, pkg_delivered_ok) VALUES (?,?,?,?,?,?,?)",
                (ds, "EAST", depot, "JD", 100.0, jd_s, jd_d),
            )
            cur.execute(
                "INSERT INTO ops_daily_fact (biz_dt, hub_zone, depot_id, vendor_id, pkg_total, pkg_shipped_ok, pkg_delivered_ok) VALUES (?,?,?,?,?,?,?)",
                (ds, "EAST", depot, "SF", 100.0, sf_s, sf_d),
            )

    cur.execute(
        "INSERT INTO ops_incident_log VALUES (?,?,?,?,?,?,?)",
        ("EV-LOG-01", "2026-12-11 14:20:00", "EAST", "WH01", "LINEHAUL_OUTAGE", 95.0, "干线中转车次延误"),
    )
    conn.commit()
    conn.close()


@pytest.mark.asyncio
async def test_continuous_check_sheet_to_watch_preview_replay_and_real_scheduler_full_lifecycle_mfg(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Drive the REAL monitoring_scheduler_tick under a controlled clock across all 12 states."""
    monkeypatch.setenv("AGENTLAB_AUTH_MODE", "off")
    async with isolated_sqlite_app_db(tmp_path) as app_db:
        mfg_db = tmp_path / "mfg_cont.sqlite"
        _create_mfg_60d_db(mfg_db)
        ds_id = new_id()
        spec = _mfg_reconcile_spec()

        # 1. Seed datasource, metric, entity + event binding (NO pre-seeded watches/incidents/results!)
        async with SessionLocal() as s:
            ds = DataSource(
                id=ds_id,
                name="cont_mfg_src",
                kind="sqlite",
                database=str(mfg_db),
                readonly=True,
                enabled=True,
            )
            s.add(ds)
            await s.flush()
            ds.schema_cache = await introspect_mod.introspect(ds)
            await s.commit()

            await create_entity(
                s,
                {
                    "key": "ent_cont_line",
                    "label": "产线",
                    "members": [{"value": "L01", "label": "产线 L01"}, {"value": "L02", "label": "产线 L02"}],
                    "bindings": [{"id": "b1", "source_id": ds_id, "source_name": "cont_mfg_src", "table_name": "mfg_shift_prod", "column_name": "line_code", "status": "confirmed"}],
                    "event_bindings": [
                        {
                            "id": "eb_cont_stop",
                            "key": "mfg_line_events",
                            "name": "产线停机事件",
                            "source_id": ds_id,
                            "source_name": "cont_mfg_src",
                            "table_name": "mfg_line_events",
                            "entity_column": "line_code",
                            "timestamp_column": "event_ts",
                            "timestamp_kind": "naive_local",
                            "timezone": "Asia/Shanghai",
                            "event_type_column": "event_type",
                            "record_id_column": "event_id",
                            "detail_columns": ["duration_min", "note"],
                            "parent_scope_columns": {"factory_code": "factory_code"},
                            "event_window_lag_periods": 0,
                            "status": "confirmed",
                            "rule_version": "cont-mfg-v1",
                        }
                    ],
                },
            )
            await create_metric(
                s,
                {
                    "key": "cont_mfg_teep",
                    "name": "产线 TEEP",
                    "unit": "%",
                    "source_id": ds_id,
                    "calc_mode": "sql_template",
                    "table_name": "mfg_shift_prod",
                    "date_column": "stat_date",
                    "default_time_grain": "day",
                    "sql_template": (
                        "WITH _daily AS ("
                        "  SELECT stat_date, factory_code, line_code, shift_code, "
                        "    SUM(good_racks) AS good_sum, MAX(theory_racks_day) AS cap_qty "
                        "  FROM mfg_shift_prod WHERE {{where}} "
                        "  GROUP BY stat_date, factory_code, line_code, shift_code"
                        "), _cap AS ("
                        "  SELECT stat_date, factory_code, line_code, MAX(cap_qty) AS day_cap, COUNT(*) AS shift_cnt "
                        "  FROM _daily GROUP BY stat_date, factory_code, line_code"
                        "), _scrap AS ("
                        "  SELECT stat_date AS s_date, factory_code AS s_factory, line_code AS s_line, shift_code AS s_shift, SUM(scrap_racks) AS scrap_sum "
                        "  FROM mfg_scrap_log WHERE {{where}} "
                        "  GROUP BY stat_date, factory_code, line_code, shift_code"
                        "), _joined AS ("
                        "  SELECT d.stat_date, d.factory_code, d.line_code, d.shift_code, d.good_sum, "
                        "    COALESCE(sc.scrap_sum, 0) AS scrap_sum, "
                        "    CAST(c.day_cap AS REAL) / NULLIF(c.shift_cnt, 0) AS day_cap_alloc "
                        "  FROM _daily d "
                        "  JOIN _cap c ON c.stat_date = d.stat_date AND c.factory_code = d.factory_code AND c.line_code = d.line_code "
                        "  LEFT JOIN _scrap sc ON sc.s_date = d.stat_date AND sc.s_factory = d.factory_code AND sc.s_line = d.line_code AND sc.s_shift = d.shift_code"
                        ") "
                        "SELECT {{select_dims}} "
                        "  CASE WHEN SUM(day_cap_alloc) > 0 THEN ROUND((SUM(good_sum) - SUM(scrap_sum)) * 100.0 / SUM(day_cap_alloc), 4) ELSE NULL END AS value "
                        "FROM _joined {{group_by}}"
                    ),
                    "dimensions": [
                        {"key": "factory_code", "label": "工厂", "column": "factory_code"},
                        {"key": "line_code", "label": "产线", "column": "line_code", "entity_key": "ent_cont_line"},
                        {"key": "shift_code", "label": "班次", "column": "shift_code"},
                    ],
                    "status": "enabled",
                },
            )
            await s.commit()

        # 2. check -> GET /checks/{run_id}/watch-draft -> POST /watches/preview-draft -> create watch
        transport = httpx.ASGITransport(app=fastapi_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            chk_res = await client.post(
                "/api/monitoring/checks?background=false",
                json={
                    "metric_key": "cont_mfg_teep",
                    "scope": {"factory_code": "F01", "line_code": "L01"},
                    "base_period": "2026-11-23",
                    "target_period": "2026-11-30",
                    "mode": "diagnose",
                    "force_drill": True,
                    "reconcile_spec": spec,
                    "expected_values": {"2026-11-23": 72.22, "2026-11-30": 62.22},
                },
            )
            assert chk_res.status_code == 200, chk_res.text
            chk_data = chk_res.json()
            check_run_id = chk_data["diagnosis_run_id"]
            assert chk_data["check_sheet"]["status"] == "verified", chk_data["check_sheet"]

            # Derive editable watch draft directly from the check sheet
            draft_res = await client.get(f"/api/monitoring/checks/{check_run_id}/watch-draft")
            assert draft_res.status_code == 200, draft_res.text
            wd = draft_res.json()
            assert wd["from_check_run_id"] == check_run_id
            assert wd["metric_key"] == "cont_mfg_teep"
            assert wd["draft_config"]["scope"] == {"factory_code": "F01", "line_code": "L01"}
            assert wd["draft_config"]["baseline"]["kind"] == "same_weekday_prev_week"
            assert wd["draft_config"]["rule"]["event_window_lag_periods"] == 0
            assert wd["draft_config"]["reconcile_spec"]["fact_table"] == "mfg_shift_prod"
            assert wd["auto_activated"] is False
            assert wd["notifications_enabled"] is False
            assert wd["target_preview"]["object_count"] == 1

            # Preview affected objects when expanding to per_object across F01
            prev_cfg = dict(wd["draft_config"])
            prev_cfg["scope"] = {"factory_code": "F01"}
            prev_cfg["monitoring_target"] = {"mode": "per_object", "split_by": ["line_code"], "include_parent_dims": True}
            prev_res = await client.post("/api/monitoring/watches/preview-draft", json={"config": prev_cfg})
            assert prev_res.status_code == 200, prev_res.text
            prev_data = prev_res.json()
            assert prev_data["valid"] is True
            assert prev_data["target_preview"]["object_count"] == 2
            assert prev_data["next_check_at_preview"] is not None

            # Create watch from check run (scoped to F01/L01, deterministic budget=0 LLM, silent shadow)
            watch_cfg = dict(wd["draft_config"])
            watch_cfg["budget"] = {
                "max_queries": 12,
                "max_depth": 2,
                "max_hops": 1,
                "max_seconds": 60,
                "max_llm_calls": 0,
                "investigation_mode": "deterministic",
            }
            watch_cfg["schedule"] = {"cron": "0 8 * * *", "on_data_update": True}
            watch_cfg["notifications"] = []
            create_res = await client.post(
                "/api/monitoring/watches",
                json={
                    "name": "制造 TEEP 持续追踪 (F01·L01)",
                    "metric_key": "cont_mfg_teep",
                    "description": wd["description"],
                    "draft_config": watch_cfg,
                    "from_check_run_id": check_run_id,
                },
            )
            assert create_res.status_code == 201, create_res.text
            watch = create_res.json()
            wid = watch["id"]
            assert watch["state"] == "draft"

            # Save immutable v1
            v1_res = await client.post(
                f"/api/monitoring/watches/{wid}/versions",
                json={"expected_revision": watch["revision"], "config": watch_cfg, "note": "v1 初始配置"},
            )
            assert v1_res.status_code == 201, v1_res.text
            v1 = v1_res.json()
            assert v1["version"] == 1
            assert v1["reconcile_spec"]["fact_table"] == "mfg_shift_prod"

            # Historical replay (read-only, zero side effects on live observations/incidents!)
            rep_res = await client.post(
                f"/api/monitoring/watches/{wid}/replay",
                json={"version": 1, "start_period": "2026-11-23", "end_period": "2026-12-06", "run_reconciliation": True},
            )
            assert rep_res.status_code == 200, rep_res.text
            rep_data = rep_res.json()
            assert "2026-11-30" in rep_data["triggered_dates"]
            assert rep_data["recovery_count"] >= 1

        # Verify replay produced ZERO live observations/incidents
        async with SessionLocal() as s:
            assert (await s.execute(select(MetricObservation).where(MetricObservation.watch_id == wid))).scalars().all() == []
            assert (await s.execute(select(MetricIncident).where(MetricIncident.watch_id == wid))).scalars().all() == []
            # Enter shadow at controlled clock 2026-11-28 07:00+08:00 -> next_check_at = 2026-11-28 08:00+08:00
            w_row = await s.get(MetricWatch, wid)
            assert w_row is not None
            await transition_watch_state(
                s,
                watch_id=wid,
                expected_revision=w_row.revision,
                target_state="shadow",
                version=1,
                reason="进入受控时钟静默观察",
                now=_sh_utc("2026-11-28", 7, 0),
            )

        # 3. REAL SCHEDULER TICKS under controlled clock!
        # (a) Normal: 2026-11-28 08:05+08:00 settles 2026-11-27 (normal 72.22%)
        h_norm = await monitoring_scheduler_tick(now=_sh_utc("2026-11-28", 8, 5))
        assert f"watch:{wid}" in h_norm
        # Also tick 2026-11-29 08:05+08:00 settling 2026-11-28 (normal)
        await monitoring_scheduler_tick(now=_sh_utc("2026-11-29", 8, 5))

        # (b) Warning: 2026-11-30 08:05+08:00 settles 2026-11-29 (drop -6.66pp -> streak 1 = warning)
        await monitoring_scheduler_tick(now=_sh_utc("2026-11-30", 8, 5))

        async with SessionLocal() as s:
            obs_1129 = (
                await s.execute(
                    select(MetricObservation).where(
                        MetricObservation.watch_id == wid,
                        MetricObservation.period_end == "2026-11-29",
                        MetricObservation.is_superseded.is_(False),
                    )
                )
            ).scalar_one()
            assert obs_1129.gate_status == "warning"
            assert obs_1129.consecutive_breach_count == 1
            assert obs_1129.diagnosis_status == "not_needed"
            assert (await s.execute(select(MetricIncident).where(MetricIncident.watch_id == wid))).scalars().all() == []

        # (c) Breached: 2026-12-01 08:05+08:00 settles 2026-11-30 (drop -10.00pp -> streak 2 = breached + diagnosed!)
        h_breach = await monitoring_scheduler_tick(now=_sh_utc("2026-12-01", 8, 5))
        assert f"watch:{wid}" in h_breach
        assert any(x.startswith("obs:") for x in h_breach), h_breach

        async with SessionLocal() as s:
            obs_1130 = (
                await s.execute(
                    select(MetricObservation).where(
                        MetricObservation.watch_id == wid,
                        MetricObservation.period_end == "2026-11-30",
                        MetricObservation.is_superseded.is_(False),
                    )
                )
            ).scalar_one()
            assert obs_1130.gate_status == "breached"
            assert obs_1130.consecutive_breach_count == 2
            assert obs_1130.diagnosis_status == "completed"
            assert obs_1130.diagnosis_run_id
            incs = (await s.execute(select(MetricIncident).where(MetricIncident.watch_id == wid))).scalars().all()
            assert len(incs) == 1
            inc_id = incs[0].id
            assert incs[0].state == "pending_review"
            assert incs[0].resolution_state == "unverified"
            assert incs[0].metric_recovered is False
            diag_run_1130 = obs_1130.diagnosis_run_id

        # (d) Duplicate claim concurrency test: TWO simultaneous scheduler ticks on 2026-12-02 08:05+08:00 (settles 2026-12-01, ongoing drop!)
        res_dup_a, res_dup_b = await asyncio.gather(
            monitoring_scheduler_tick(now=_sh_utc("2026-12-02", 8, 5)),
            monitoring_scheduler_tick(now=_sh_utc("2026-12-02", 8, 5)),
        )
        watch_claims = [x for x in (*res_dup_a, *res_dup_b) if x == f"watch:{wid}"]
        assert len(watch_claims) == 1, f"Duplicate claim occurred: {res_dup_a} vs {res_dup_b}"

        async with SessionLocal() as s:
            obs_1201 = (
                await s.execute(
                    select(MetricObservation).where(
                        MetricObservation.watch_id == wid,
                        MetricObservation.period_end == "2026-12-01",
                        MetricObservation.is_superseded.is_(False),
                    )
                )
            ).scalars().all()
            assert len(obs_1201) == 1
            assert obs_1201[0].gate_status == "breached"
            incs_after_ongoing = (await s.execute(select(MetricIncident).where(MetricIncident.watch_id == wid))).scalars().all()
            assert len(incs_after_ongoing) == 1
            assert incs_after_ongoing[0].id == inc_id
            assert incs_after_ongoing[0].occurrence_count == 2
            assert incs_after_ongoing[0].consecutive_periods == 3

        # (e) Onsite Cause Confirmation BEFORE Metric Recovery + Sustained Anomaly Deduplication!
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            inc_cur = (await client.get(f"/api/monitoring/incidents/{inc_id}")).json()
            conf_res = await client.post(
                f"/api/monitoring/incidents/{inc_id}/actions",
                json={
                    "expected_revision": inc_cur["revision"],
                    "action": "confirm",
                    "reason": "现场已核对设备维修工单，确认夜班主轴伺服过载停机",
                    "root_cause_note": "主轴伺服驱动器散热异常触发过载停机 48 分钟",
                    "improvement_action": "更换伺服风扇并纳入班前点检",
                    "evidence_refs": [f"run:{diag_run_1130}", "WO-20261130-01"],
                },
            )
            assert conf_res.status_code == 200, conf_res.text
            inc_conf = conf_res.json()
            assert inc_conf["state"] == "confirmed"
            assert inc_conf["resolution_state"] == "confirmed"
            assert inc_conf["metric_recovered"] is False

        # Tick 2026-12-03 08:05+08:00 settling 2026-12-02 (4th sustained drop day AFTER onsite confirmation!)
        await monitoring_scheduler_tick(now=_sh_utc("2026-12-03", 8, 5))
        async with SessionLocal() as s:
            incs_after_conf_cont = (await s.execute(select(MetricIncident).where(MetricIncident.watch_id == wid))).scalars().all()
            assert len(incs_after_conf_cont) == 1, "Sustained drop after onsite confirmation MUST NOT open duplicate incident!"
            assert incs_after_conf_cont[0].id == inc_id
            assert incs_after_conf_cont[0].occurrence_count == 3
            assert incs_after_conf_cont[0].resolution_state == "confirmed"
            assert incs_after_conf_cont[0].metric_recovered is False

        # (f) Metric Recovery (2 consecutive normal days: 2026-12-03 & 2026-12-04) — preserves resolution_state="confirmed"!
        await monitoring_scheduler_tick(now=_sh_utc("2026-12-04", 8, 5))  # settles 2026-12-03 (recover 1)
        await monitoring_scheduler_tick(now=_sh_utc("2026-12-05", 8, 5))  # settles 2026-12-04 (recover 2 -> recovered!)
        async with SessionLocal() as s:
            inc_rec = await s.get(MetricIncident, inc_id)
            assert inc_rec is not None
            assert inc_rec.metric_recovered is True
            assert inc_rec.state == "recovered"
            assert inc_rec.resolution_state == "confirmed", "Recovery MUST preserve independent onsite confirmation!"

        # (g) Pause & Resume: pause before 2026-12-06 08:00 -> tick does NOTHING; resume shadow -> ticks again!
        async with SessionLocal() as s:
            w_row = await s.get(MetricWatch, wid)
            assert w_row is not None
            await transition_watch_state(
                s,
                watch_id=wid,
                expected_revision=w_row.revision,
                target_state="paused",
                reason="演练暂停",
                now=_sh_utc("2026-12-05", 12, 0),
            )
        h_paused = await monitoring_scheduler_tick(now=_sh_utc("2026-12-06", 8, 5))
        assert f"watch:{wid}" not in h_paused
        async with SessionLocal() as s:
            obs_1205 = (
                await s.execute(
                    select(MetricObservation).where(MetricObservation.watch_id == wid, MetricObservation.period_end == "2026-12-05")
                )
            ).scalars().all()
            assert obs_1205 == []
            w_row = await s.get(MetricWatch, wid)
            assert w_row is not None
            await transition_watch_state(
                s,
                watch_id=wid,
                expected_revision=w_row.revision,
                target_state="shadow",
                version=1,
                reason="演练恢复静默观察",
                now=_sh_utc("2026-12-06", 12, 0),
            )
        h_resumed = await monitoring_scheduler_tick(now=_sh_utc("2026-12-07", 8, 5))  # settles 2026-12-06 (normal)
        assert f"watch:{wid}" in h_resumed

        # (h) Crash / Restart Recovery: simulate an observation left in `running` with expired lease!
        crash_obs_id = new_id()
        crash_time = _sh_utc("2026-12-07", 9, 0)
        async with SessionLocal() as s:
            # Clone 2026-11-30's metadata as a crashed running observation on 2026-11-26 (unique digest)
            s.add(
                MetricObservation(
                    id=crash_obs_id,
                    watch_id=wid,
                    version=1,
                    scope_hash=obs_1130.scope_hash,
                    scope_payload={"factory_code": "F01", "line_code": "L01"},
                    period_start="2026-11-26",
                    period_end="2026-11-26",
                    base_period="2026-11-19",
                    input_digest=f"crash_sim_{crash_obs_id[:16]}",
                    data_version_ref="def:crash",
                    trigger_kind="scheduled",
                    metric_value=72.22,
                    base_value=72.22,
                    expected_value=72.22,
                    actual_base_value=72.22,
                    unit="%",
                    quality_status="passed",
                    trust_level="verified_trusted",
                    gate_status="breached",
                    breached=True,
                    consecutive_breach_count=2,
                    consecutive_recover_count=0,
                    diagnosis_status="running",
                    claim_owner="crashed-worker-pid999",
                    lease_until=crash_time - timedelta(seconds=60),
                    attempts=1,
                    max_attempts=3,
                    is_superseded=False,
                    is_replay=False,
                    rule_eval={"direction": "down"},
                    quality_summary={},
                    observed_at=crash_time - timedelta(minutes=5),
                )
            )
            await s.commit()
        h_recover_crash = await monitoring_scheduler_tick(now=crash_time)
        assert f"obs:{crash_obs_id}" in h_recover_crash
        async with SessionLocal() as s:
            recovered_obs = await s.get(MetricObservation, crash_obs_id)
            assert recovered_obs is not None
            assert recovered_obs.diagnosis_status == "completed"
            assert recovered_obs.attempts == 2
            assert recovered_obs.diagnosis_run_id

        # (i) Missing Data & Late-Arrival Backfill (`缺数` -> NEVER drop -> `补传` via TriggerEvent!)
        h_miss = await monitoring_scheduler_tick(now=_sh_utc("2026-12-08", 8, 5))  # settles 2026-12-07 (missing!)
        assert f"watch:{wid}" in h_miss
        async with SessionLocal() as s:
            obs_miss = (
                await s.execute(
                    select(MetricObservation).where(
                        MetricObservation.watch_id == wid,
                        MetricObservation.period_end == "2026-12-07",
                        MetricObservation.is_superseded.is_(False),
                    )
                )
            ).scalar_one()
            assert obs_miss.gate_status == "missing_data"
            assert obs_miss.breached is False
            assert obs_miss.diagnosis_status == "skipped_quality"
            # Still strictly 1 incident (missing data NEVER creates a business drop incident!)
            assert len((await s.execute(select(MetricIncident).where(MetricIncident.watch_id == wid))).scalars().all()) == 1

        # Now backfill 2026-12-07 rows and emit TriggerEvent (`table.version`)
        _insert_late_mfg_day(mfg_db, "2026-12-07")
        backfill_now = _sh_utc("2026-12-08", 10, 30)
        async with SessionLocal() as s:
            s.add(
                TriggerEvent(
                    id=new_id(),
                    event="table.version",
                    subject_id=ds_id,
                    payload={"period_end": "2026-12-07"},
                    occurred_at=backfill_now - timedelta(minutes=1),
                )
            )
            await s.commit()
        h_bf = await monitoring_scheduler_tick(now=backfill_now)
        assert any(x.startswith(f"event:{wid}:") for x in h_bf), h_bf
        async with SessionLocal() as s:
            obs_1207_all = (
                await s.execute(
                    select(MetricObservation)
                    .where(MetricObservation.watch_id == wid, MetricObservation.period_end == "2026-12-07")
                    .order_by(MetricObservation.observed_at.asc())
                )
            ).scalars().all()
            assert len(obs_1207_all) == 2
            assert obs_1207_all[0].gate_status == "missing_data" and obs_1207_all[0].is_superseded is True
            assert obs_1207_all[1].gate_status == "normal" and obs_1207_all[1].is_superseded is False
            assert obs_1207_all[1].supersedes_id == obs_1207_all[0].id
            assert round(float(obs_1207_all[1].metric_value or 0), 2) == 72.22

        # (j) Network / Source Disconnect (`断连`): disable datasource -> tick -> source_unavailable (NEVER drop!) -> reconnect!
        async with SessionLocal() as s:
            ds_row = await s.get(DataSource, ds_id)
            assert ds_row is not None
            ds_row.enabled = False
            await s.commit()
        await monitoring_scheduler_tick(now=_sh_utc("2026-12-09", 8, 5))  # settles 2026-12-08 while disconnected
        async with SessionLocal() as s:
            obs_disc = (
                await s.execute(
                    select(MetricObservation).where(
                        MetricObservation.watch_id == wid,
                        MetricObservation.period_end == "2026-12-08",
                        MetricObservation.is_superseded.is_(False),
                    )
                )
            ).scalar_one()
            assert obs_disc.gate_status == "source_unavailable"
            assert obs_disc.breached is False
            assert obs_disc.diagnosis_status == "skipped_quality"
            h_down = await get_watch_health(s, wid)
            assert h_down["healthy"] is False
            assert h_down["by_gate_status"].get("source_unavailable", 0) == 1
            assert len((await s.execute(select(MetricIncident).where(MetricIncident.watch_id == wid))).scalars().all()) == 1

            # Restore datasource + trigger recheck for 2026-12-08 -> cleanly supersedes `source_unavailable`!
            ds_row = await s.get(DataSource, ds_id)
            assert ds_row is not None
            ds_row.enabled = True
            s.add(
                TriggerEvent(
                    id=new_id(),
                    event="source.changed",
                    subject_id=ds_id,
                    payload={"period_end": "2026-12-08"},
                    occurred_at=_sh_utc("2026-12-09", 9, 0),
                )
            )
            await s.commit()
        await monitoring_scheduler_tick(now=_sh_utc("2026-12-09", 9, 5))
        async with SessionLocal() as s:
            obs_1208_active = (
                await s.execute(
                    select(MetricObservation).where(
                        MetricObservation.watch_id == wid,
                        MetricObservation.period_end == "2026-12-08",
                        MetricObservation.is_superseded.is_(False),
                    )
                )
            ).scalar_one()
            assert obs_1208_active.gate_status == "normal"
            h_up = await get_watch_health(s, wid)
            assert h_up["healthy"] is True

        # Also verify actual mid-query DB/network disconnect (broken path while source.enabled=True) -> source_unavailable, NEVER drop!
        from app.data.engine import engines as data_engines

        async with SessionLocal() as s:
            ds_row = await s.get(DataSource, ds_id)
            assert ds_row is not None
            orig_db_path = ds_row.database
            ds_row.database = str(tmp_path / "nonexistent_disconnected_network_host" / "offline.sqlite")
            await s.commit()
        await data_engines.invalidate(ds_id)
        try:
            async with SessionLocal() as s:
                from app.monitoring.worker import execute_watch_check

                net_out = await execute_watch_check(
                    s,
                    watch_id=wid,
                    target_period="2026-12-10",
                    trigger_kind="manual",
                    as_of_dt=_sh_utc("2026-12-11", 8, 5),
                    run_diagnosis_inline=False,
                )
                assert net_out["status"] == "source_unavailable", net_out
                assert net_out["ok"] is False
                assert net_out["notifications_sent"] == 0
                assert net_out["observation"]["gate_status"] == "source_unavailable"
                assert net_out["observation"]["breached"] is False
        finally:
            async with SessionLocal() as s:
                ds_row = await s.get(DataSource, ds_id)
                if ds_row is not None:
                    ds_row.database = orig_db_path
                    await s.commit()
            await data_engines.invalidate(ds_id)

        # (k) Historical Version Switch & Rollback (`v1 -> v2 -> rollback to v1 (v3)`)
        async with SessionLocal() as s:
            w_row = await s.get(MetricWatch, wid)
            assert w_row is not None
            v2_cfg = dict(watch_cfg)
            v2_cfg["rule"] = {**watch_cfg["rule"], "drop_pp": 15.0, "event_window_lag_periods": 1}
            v2_out = await create_watch_version(
                s,
                watch_id=wid,
                expected_revision=w_row.revision,
                config=v2_cfg,
                actor="cont_admin",
                note="v2 放宽阈值至 15pp 且时间窗 1 期",
            )
            assert v2_out["version"] == 2
            assert v2_out["rule"]["drop_pp"] == 15.0
            assert list(v2_out["event_policy"].values())[0]["event_window_lag_periods"] == 1

            w_row = await s.get(MetricWatch, wid)
            assert w_row is not None
            await transition_watch_state(
                s,
                watch_id=wid,
                expected_revision=w_row.revision,
                target_state="shadow",
                version=2,
                reason="切换生效 v2",
                now=_sh_utc("2026-12-09", 11, 0),
            )

            # Roll back to v1 -> mints immutable v3 preserving v1's drop_pp=3.0 & event_window_lag_periods=0!
            w_row = await s.get(MetricWatch, wid)
            assert w_row is not None
            v3_out = await rollback_watch_version(
                s,
                watch_id=wid,
                expected_revision=w_row.revision,
                target_version=1,
                actor="cont_admin",
                reason="回退至 v1 规则",
            )
            assert v3_out["version"] == 3
            assert v3_out["rolled_back_from_version"] == 1
            assert v3_out["rule"]["drop_pp"] == 3.0
            assert list(v3_out["event_policy"].values())[0]["event_window_lag_periods"] == 0

            w_row = await s.get(MetricWatch, wid)
            assert w_row is not None
            await transition_watch_state(
                s,
                watch_id=wid,
                expected_revision=w_row.revision,
                target_state="shadow",
                version=3,
                reason="切换生效回退版 v3",
                now=_sh_utc("2026-12-09", 12, 0),
            )

        # (l) Permission Revocation (`权限失效`) under local auth mode!
        async with SessionLocal() as s:
            u_alice = User(
                id=new_id(),
                username="cont_alice",
                display_name="Alice",
                role="user",
                password_hash=hash_password("Pass1234!"),
                disabled=False,
            )
            s.add(u_alice)
            # Update active v3 execution_principal_ref to cont_alice (who has NO AppGrant to ds_id!)
            ver3 = (
                await s.execute(
                    select(MetricWatchVersion).where(MetricWatchVersion.watch_id == wid, MetricWatchVersion.version == 3)
                )
            ).scalar_one()
            ver3.execution_principal_ref = "cont_alice"
            await s.commit()

        monkeypatch.setenv("AGENTLAB_AUTH_MODE", "local")
        await monitoring_scheduler_tick(now=_sh_utc("2026-12-10", 8, 5))  # settles 2026-12-09 without grant!
        monkeypatch.setenv("AGENTLAB_AUTH_MODE", "off")

        # 4. FRESH-SESSION SEALED AUDIT VERIFICATION (read back everything independently from disk!)
        async with SessionLocal() as fresh:
            obs_perm = (
                await fresh.execute(
                    select(MetricObservation).where(
                        MetricObservation.watch_id == wid,
                        MetricObservation.period_end == "2026-12-09",
                        MetricObservation.is_superseded.is_(False),
                    )
                )
            ).scalar_one()
            assert obs_perm.gate_status == "permission_revoked"
            assert obs_perm.breached is False
            assert obs_perm.diagnosis_status == "skipped_quality"

            # Verify sealed incident & timeline from fresh session
            inc_fresh = await fresh.get(MetricIncident, inc_id)
            assert inc_fresh is not None
            assert inc_fresh.state == "recovered"
            assert inc_fresh.resolution_state == "confirmed"
            assert inc_fresh.metric_recovered is True
            assert inc_fresh.occurrence_count == 3
            assert inc_fresh.latest_diagnosis_run_id

            ev_rows = (
                await fresh.execute(
                    select(MetricIncidentEvent)
                    .where(MetricIncidentEvent.incident_id == inc_id)
                    .order_by(MetricIncidentEvent.created_at.asc())
                )
            ).scalars().all()
            ev_actions = [e.action for e in ev_rows]
            assert "opened" in ev_actions
            assert "diagnosed" in ev_actions
            assert "continued" in ev_actions
            assert "confirm" in ev_actions
            assert "recovered" in ev_actions
            assert "notified" not in ev_actions, "Shadow mode MUST NOT send external notifications!"

            # Verify sealed diagnosis artifact from scheduler run matches ground truth
            art = (
                await fresh.execute(
                    select(Artifact).where(
                        Artifact.run_id == diag_run_1130,
                        Artifact.kind == "diagnosis_report",
                    )
                )
            ).scalar_one()
            sealed = load_artifact(art.id)
            assert isinstance(sealed, dict)
            assert round(sealed["base_value"], 2) == 72.22
            assert round(sealed["target_value"], 2) == 62.22
            assert round(sealed["delta"], 2) == -10.00
            shift_bd = next(b for b in sealed["dimension_breakdowns"] if b["dimension_key"] == "shift_code")
            night_it = next(x for x in shift_bd["top_items"] if x["slice"] == "NIGHT")
            assert round(night_it["contribution_display"], 2) == -8.89
            assert any(e.get("event_type") == "EQUIPMENT_STOP" for e in sealed["conclusions"]["evidenced_associations"])

            # Verify Weekly Report reflects the scheduler-generated incident cleanly
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                wr = await client.get("/api/monitoring/reports/weekly?start_period=2026-11-23&end_period=2026-12-10")
                assert wr.status_code == 200, wr.text
                wdata = wr.json()
                assert any(i.get("incident_id") == inc_id for i in wdata["recovered_incidents"]), wdata["recovered_incidents"]
            rec_item = next(i for i in wdata["recovered_incidents"] if i.get("incident_id") == inc_id)
            assert rec_item["metric_recovered"] is True
            assert rec_item["resolution_state"] == "confirmed"
            assert rec_item["occurrence_count"] == 3


@pytest.mark.asyncio
async def test_continuous_renamed_logistics_sla_continuous_scheduler_e2e(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Cross-industry E2E on 100% renamed Logistics SLA tables/columns via REAL scheduler ticks."""
    monkeypatch.setenv("AGENTLAB_AUTH_MODE", "off")
    async with isolated_sqlite_app_db(tmp_path):
        log_db = tmp_path / "log_cont.sqlite"
        _create_renamed_logistics_db(log_db)
        ds_id = new_id()
        reconcile_spec = {
            "fact_table": "ops_daily_fact",
            "period_column": "biz_dt",
            "numerator_sql": "SUM(f.pkg_delivered_ok)",
            "denominator_sql": "SUM(f.pkg_total)",
            "scale_factor": 100,
            "scope_columns": {"hub_zone": "hub_zone", "depot_id": "depot_id", "vendor_id": "vendor_id"},
            "sub_grain_column": "vendor_id",
            "expected_sub_grains": ["JD", "SF"],
        }

        async with SessionLocal() as s:
            ds_log = DataSource(
                id=ds_id,
                name="cont_log_src",
                kind="sqlite",
                database=str(log_db),
                readonly=True,
                enabled=True,
            )
            s.add(ds_log)
            await s.flush()
            ds_log.schema_cache = await introspect_mod.introspect(ds_log)
            await s.commit()

            await create_entity(
                s,
                {
                    "key": "ent_cont_depot",
                    "label": "仓储站点",
                    "members": [{"value": "WH01", "label": "站点 WH01"}, {"value": "WH02", "label": "站点 WH02"}],
                    "bindings": [{"id": "bl1", "source_id": ds_id, "source_name": "cont_log_src", "table_name": "ops_daily_fact", "column_name": "depot_id", "status": "confirmed"}],
                    "event_bindings": [
                        {
                            "id": "eb_cont_log",
                            "key": "ops_incident_log",
                            "name": "站点异常事件流",
                            "source_id": ds_id,
                            "source_name": "cont_log_src",
                            "table_name": "ops_incident_log",
                            "entity_column": "depot_id",
                            "timestamp_column": "log_ts",
                            "timestamp_kind": "naive_local",
                            "timezone": "Asia/Shanghai",
                            "event_type_column": "issue_cat",
                            "record_id_column": "inc_id",
                            "detail_columns": ["delay_min", "remark"],
                            "parent_scope_columns": {"hub_zone": "hub_zone"},
                            "event_window_lag_periods": 0,
                            "status": "confirmed",
                            "rule_version": "cont-log-v1",
                        }
                    ],
                },
            )
            await create_metric(
                s,
                {
                    "key": "cont_ops_sla",
                    "name": "订单准时履约率",
                    "unit": "%",
                    "source_id": ds_id,
                    "calc_mode": "expression",
                    "table_name": "ops_daily_fact",
                    "date_column": "biz_dt",
                    "default_time_grain": "day",
                    "sql_expression": "ROUND(SUM(pkg_delivered_ok) * 100.0 / NULLIF(SUM(pkg_total), 0), 4)",
                    "dimensions": [
                        {"key": "hub_zone", "label": "大区", "column": "hub_zone"},
                        {"key": "depot_id", "label": "站点", "column": "depot_id", "entity_key": "ent_cont_depot"},
                        {"key": "vendor_id", "label": "承运商", "column": "vendor_id"},
                    ],
                    "status": "enabled",
                },
            )
            await s.commit()

        transport = httpx.ASGITransport(app=fastapi_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. check -> watch-draft -> per_object watch covering WH01 & WH02 independently!
            chk_log_res = await client.post(
                "/api/monitoring/checks?background=false",
                json={
                    "metric_key": "cont_ops_sla",
                    "scope": {"hub_zone": "EAST", "depot_id": "WH01"},
                    "base_period": "2026-12-04",
                    "target_period": "2026-12-11",
                    "mode": "diagnose",
                    "force_drill": True,
                    "reconcile_spec": reconcile_spec,
                },
            )
            assert chk_log_res.status_code == 200, chk_log_res.text
            chk = chk_log_res.json()
            assert chk["check_sheet"]["status"] == "verified", chk["check_sheet"]

            wd = (await client.get(f"/api/monitoring/checks/{chk['diagnosis_run_id']}/watch-draft")).json()
            cfg = dict(wd["draft_config"])
            cfg["scope"] = {"hub_zone": "EAST"}
            cfg["monitoring_target"] = {"mode": "per_object", "split_by": ["depot_id"], "include_parent_dims": True}
            cfg["budget"] = {"max_queries": 12, "max_depth": 2, "max_hops": 1, "max_seconds": 60, "max_llm_calls": 0, "investigation_mode": "deterministic"}
            cfg["schedule"] = {"cron": "0 8 * * *", "on_data_update": True}
            cfg["notifications"] = []

            prev = (await client.post("/api/monitoring/watches/preview-draft", json={"config": cfg})).json()
            assert prev["valid"] is True and prev["target_preview"]["object_count"] == 2

            w = (
                await client.post(
                    "/api/monitoring/watches",
                    json={"name": "物流履约逐站追踪", "metric_key": "cont_ops_sla", "draft_config": cfg, "from_check_run_id": chk["diagnosis_run_id"]},
                )
            ).json()
            wid = w["id"]
            v1 = (await client.post(f"/api/monitoring/watches/{wid}/versions", json={"expected_revision": w["revision"], "config": cfg, "note": "v1"})).json()
            assert v1["version"] == 1

        # Enter shadow at controlled clock 2026-12-10 07:00+08:00
        async with SessionLocal() as s:
            w_row = await s.get(MetricWatch, wid)
            assert w_row is not None
            await transition_watch_state(
                s,
                watch_id=wid,
                expected_revision=w_row.revision,
                target_state="shadow",
                version=1,
                now=_sh_utc("2026-12-10", 7, 0),
            )

        # Drive REAL scheduler across: 12-09 (normal) -> 12-10 (WH01 warning) -> 12-11 (WH01 breached + diagnosed, WH02 normal!) -> 12-12 (ongoing) -> 12-13 & 12-14 (recovered!)
        for tick_day in ("2026-12-10", "2026-12-11", "2026-12-12", "2026-12-13", "2026-12-14", "2026-12-15"):
            await monitoring_scheduler_tick(now=_sh_utc(tick_day, 8, 5))

        # Verify from fresh session: ONLY WH01 triggered 1 incident (WH02 stayed 100% normal), diagnosed JD -10pp + LINEHAUL_OUTAGE, AND recovered!
        async with SessionLocal() as fresh:
            incs = (await fresh.execute(select(MetricIncident).where(MetricIncident.watch_id == wid))).scalars().all()
            assert len(incs) == 1
            inc = incs[0]
            assert "WH01" in inc.scope_label
            assert inc.metric_recovered is True
            assert inc.state == "recovered"
            assert inc.resolution_state == "unverified"
            assert inc.occurrence_count == 2  # 2026-12-11 & 2026-12-12 deduplicated!
            assert inc.latest_diagnosis_run_id

            art = (
                await fresh.execute(
                    select(Artifact).where(Artifact.run_id == inc.latest_diagnosis_run_id, Artifact.kind == "diagnosis_report")
                )
            ).scalar_one()
            rep = load_artifact(art.id)
            assert round(rep["base_value"], 2) == 90.00
            assert round(rep["target_value"], 2) in (79.00, 80.00)
            v_bd = next(b for b in rep["dimension_breakdowns"] if b["dimension_key"] == "vendor_id")
            assert v_bd["top_items"][0]["slice"] == "JD"

        # Confirm onsite cause AFTER metric already recovered -> preserves metric_recovered=True AND sets resolution_state="confirmed"!
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            inc_d = (await client.get(f"/api/monitoring/incidents/{inc.id}")).json()
            c_res = await client.post(
                f"/api/monitoring/incidents/{inc.id}/actions",
                json={
                    "expected_revision": inc_d["revision"],
                    "action": "confirm",
                    "reason": "现场确认干线中转延误",
                    "evidence_refs": [f"run:{inc.latest_diagnosis_run_id}", "EV-LOG-01"],
                },
            )
            assert c_res.status_code == 200, c_res.text
            c_data = c_res.json()
            assert c_data["metric_recovered"] is True
            assert c_data["resolution_state"] == "confirmed"
            assert c_data["state"] == "recovered"
